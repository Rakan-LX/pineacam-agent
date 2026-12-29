"""Independent platform checks with an unrelated two-file measurement skill."""

from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core.loader import SkillRegistry
from core.permissions import OwnerBinding, OwnerMessage, Permissions
from core.scheduler import Scheduler
from core.storage import Store
from evolution.packages import read_package, unpack_draft
from evolution.planner import Catalog, Tool
from evolution.publisher import Evolution
from evolution.runtime import WorkflowRuntime
from evolution.workflow import EvolutionError


class HotReloadTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.folder = self.root / "sample"
        self.folder.mkdir()
        self.now = datetime.fromisoformat("2027-01-01T09:30:00+08:00").timestamp()
        self.messages = 0
        self.calls = []
        self.scope = {"measurement", "echo"}
        self.catalog = Catalog([
            Tool("echo", "echo", "Return an input for inspection.", {}),
            Tool("restricted", "extra", "Additional capability.", {}),
        ], handlers={"echo": self.echo, "restricted": self.echo},
            events={"one": "measurement", "two": "measurement"})
        self.open()
        self.addCleanup(lambda: self.store.close())

    def open(self):
        self.store = Store(self.root / "lab.sqlite", clock=lambda: self.now)
        self.permissions = Permissions(self.store, OwnerBinding("synthetic", "private"))
        self.scheduler = Scheduler(self.store, SkillRegistry(self.store))
        self.engine = Evolution(self.store, self.permissions, self.catalog, None, model="fixture",
                                runtime_root=self.root / "releases", quarantine_root=self.root / "stage")
        self.runtime = WorkflowRuntime(self.engine, self.scheduler)

    def message(self, body):
        self.messages += 1
        return OwnerMessage(str(self.messages), "synthetic", "private", "p2p", body)

    def echo(self, request):
        self.calls.append(request.payload)
        return request.payload

    def write(self, event="one", *, tool="echo", window=None):
        workflow = {
            "events": [event],
            "steps": [{"op": "tool", "name": tool, "args": {"source": event}, "save": "r"}],
            "result": {"$ref": ["vars", "r", "value", "source"]},
        }
        if window:
            workflow["window"] = window
        (self.folder / "SKILL.md").write_text(f"# Synthetic sensor {event}", encoding="utf-8")
        (self.folder / "workflow.json").write_text(json.dumps(workflow), encoding="utf-8")

    def prepare(self, event="one", *, scope=None, **kwargs):
        self.write(event, **kwargs)
        draft = self.engine.stage_skill(self.message("review"), self.folder, capabilities=scope or self.scope)
        self.assertEqual(draft.evidence[0]["self_tests"], 0)
        self.assertFalse("tests" in draft.bundle)
        self.engine.approve(self.message(draft.approval_text), draft.candidate_id)
        return draft

    def start(self, **kwargs):
        initial = self.prepare(**kwargs)
        release = self.engine.publish(initial.candidate_id)
        files = self.root / "releases" / "sample" / release.version / release.digest
        self.assertEqual({f.name for f in files.iterdir()}, {"SKILL.md", "workflow.json"})
        self.permissions.authorize(self.message("run"), "job", skill="sample",
                                   capabilities=self.scope, expires_at=self.now + 90000)
        return self.runtime.follow("job")

    def send(self, event, key, **fields):
        self.scheduler.publish(event, dict(kind=event, event_id=key, **fields), capability="measurement")
        return self.runtime.dispatch_next("job")

    def test_switch_rollback_unload_and_recovery(self):
        first = self.start()
        self.assertEqual(self.send("one", "A")["result"], "one")
        update = self.prepare("two")
        self.assertEqual(self.runtime.follow("job"), first)
        self.engine.publish(update.candidate_id)
        self.assertNotEqual(self.runtime.current_session("job"), first)
        self.assertEqual(self.send("one", "late")["status"], "idle")
        self.assertEqual(self.send("two", "A")["status"], "duplicate")
        self.assertEqual(self.send("two", "B")["result"], "two")
        with self.assertRaises(PermissionError):
            self.runtime.run(first.session_id, "late", {"kind": "one"})
        self.engine.rollback(self.message("回滚 sample"), "sample")
        self.assertEqual(self.send("one", "C")["result"], "one")
        self.store.close()
        self.open()
        self.assertEqual(self.send("one", "C")["status"], "duplicate")
        self.assertEqual(self.send("one", "D")["result"], "one")
        self.assertEqual(self.calls, [{"source": x} for x in ("one", "two", "one", "one")])
        self.assertIsNone(self.engine.rollback(self.message("回滚 sample"), "sample"))
        self.assertEqual(self.send("one", "E")["status"], "inactive")

    def test_failed_updates_leave_the_previous_subscription_usable(self):
        first = self.start()
        update = self.prepare("two")
        with self.engine._boundary(), self.assertRaisesRegex(EvolutionError, "busy"):
            self.engine.publish(update.candidate_id)
        staged = self.root / "stage" / update.candidate_id
        (staged / "SKILL.md").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(EvolutionError, "integrity"):
            self.engine.publish(update.candidate_id)
        broader = self.prepare("two", tool="restricted", scope=self.scope | {"extra"})
        with self.assertRaises(PermissionError):
            self.engine.publish(broader.candidate_id)
        self.assertEqual(self.runtime.current_session("job"), first)
        self.assertEqual(self.send("one", "ok")["result"], "one")
        self.permissions.revoke(self.message("stop"), "job")
        self.assertEqual(self.send("one", "new")["status"], "inactive")

    def test_window_is_enforced_before_tools(self):
        self.start(window={"start": "09:30", "end": "10:30", "timezone": "Asia/Shanghai"})
        self.assertEqual(self.send("one", "early", observed_at=self.now - 1)["status"], "outside_window")
        self.assertEqual(self.send("one", "expired", valid_until=self.now)["status"], "expired_event")
        self.assertEqual(self.send("one", "start", observed_at=self.now)["result"], "one")
        self.now += 3600
        self.assertEqual(self.send("one", "edge", observed_at=self.now)["status"], "outside_window")
        self.assertEqual(self.send("one", "late", observed_at=self.now - 1)["status"], "outside_window")
        self.now += 86400 - 3600
        self.assertEqual(self.send("one", "tomorrow", observed_at=self.now)["result"], "one")
        self.assertEqual(len(self.calls), 2)

    def test_untrusted_or_incomplete_content_cannot_become_a_skill(self):
        self.write()
        draft = self.engine.stage_skill(self.message("request"), self.folder, capabilities=self.scope)
        with self.assertRaises(EvolutionError):
            self.engine.publish(draft.candidate_id)
        with self.assertRaises(PermissionError):
            self.engine.stage_skill(OwnerMessage("x", "other", "private", "p2p", "go"),
                                    self.folder, capabilities=self.scope)
        with self.assertRaises(EvolutionError):
            self.engine.stage_skill(self.message("other"), self.folder, capabilities={"measurement"})
        (self.folder / "workflow.json").write_text('{"events":[],"events":[]}', encoding="utf-8")
        with self.assertRaisesRegex(EvolutionError, "duplicate"):
            self.engine.stage_skill(self.message("request"), self.folder, capabilities=self.scope)
        self.write()
        (self.folder / "unexpected.py").write_text("raise Exception()", encoding="utf-8")
        with self.assertRaisesRegex(EvolutionError, "exactly"):
            self.engine.stage_skill(self.message("request"), self.folder, capabilities=self.scope)

    def test_draft_is_data_and_cannot_replace_another_package(self):
        self.write()
        source = read_package(self.folder)
        envelope = dict(name="another", skill=source["description"], workflow=source["workflow"])
        folder = unpack_draft(json.dumps(envelope), self.root)
        self.assertEqual(read_package(folder), dict(source, name="another"))
        with self.assertRaises(FileExistsError):
            unpack_draft(json.dumps(envelope), self.root)
        for bad in (dict(envelope, name="../escape"), dict(envelope, name="delivery"),
                    dict(envelope, tests=[]), dict(envelope, source="pass")):
            with self.assertRaises(EvolutionError):
                unpack_draft(json.dumps(bad), self.root)

    def test_mid_event_update_can_retry_without_losing_the_event(self):
        self.start()
        update = self.prepare("two")
        self.scheduler.publish("one", {"kind": "one", "event_id": "same"}, capability="measurement")
        with self.engine._boundary():
            self.assertEqual(self.runtime.dispatch_next("job")["status"], "busy")
        self.assertEqual(self.runtime.dispatch_next("job")["result"], "one")
        self.engine.publish(update.candidate_id)
        self.assertEqual(self.send("two", "same")["status"], "duplicate")
        self.assertEqual(self.send("two", "fresh")["result"], "two")

    def test_short_notation_uses_the_same_runtime_and_no_persistent_locals(self):
        script = """x = echo(source=input.kind)
if x is not None and x.source == 'one':
    message = 'first'
else:
    message = 'second'
echo(source=message)"""
        obj = dict(name="compact", skill="# Probe", workflow={"events": ["one"], "script": script})
        folder = unpack_draft(json.dumps(obj), self.root)
        self.assertNotIn("script", read_package(folder)["workflow"])
        draft = self.engine.stage_skill(self.message("load"), folder, capabilities=self.scope)
        self.engine.approve(self.message(draft.approval_text), draft.candidate_id)
        self.engine.publish(draft.candidate_id)
        self.permissions.authorize(self.message("start"), "job", skill=draft.name,
                                   capabilities=self.scope, expires_at=self.now + 60)
        self.runtime.follow("job")
        self.assertEqual(self.send("one", "example")["state"], {})
        self.assertEqual(self.calls, [{"source": "one"}, {"source": "first"}])

    def test_notation_rejects_code_and_unbound_references(self):
        for script in ("import os", "while True: pass", "input.run()", "x = [n for n in input.rows]",
                       "x = echo(**input.payload)", "x = 'a'.upper()", "x = missing.value",
                       "if input.x == 3:\n    x = 1\necho(source=x)", "x = {'$ref': ['input', 'field']}"):
            obj = dict(name="bad", skill="# Broken", workflow={"events": ["one"], "script": script})
            with self.subTest(script=script), self.assertRaises(EvolutionError):
                unpack_draft(json.dumps(obj), self.root)
        obj["workflow"]["script"] = "unregistered_tool()"
        folder = unpack_draft(json.dumps(obj), self.root)
        with self.assertRaisesRegex(EvolutionError, "unknown tool"):
            self.engine.stage_skill(self.message("attempt"), folder, capabilities=self.scope)
