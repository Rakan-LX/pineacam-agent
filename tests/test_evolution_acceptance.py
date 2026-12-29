"""Independent generation, validation, publication and execution acceptance."""

from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from core.loader import SkillRegistry
from core.models import MAPError
from core.outbox import SendResult
from core.permissions import OwnerBinding, OwnerMessage, Permissions
from core.scheduler import Scheduler
from core.storage import Store
from evolution.planner import Catalog, Tool
from evolution.publisher import Evolution
from evolution.runtime import WorkflowRuntime
from evolution.workflow import EvolutionError
from tests.probe_evolution import _missing_fields, _response_details, _validation_reason, probe


_MODEL = "MiniCPM5-TestFixture"
_SCOPE = {"convert", "bench_event"}
_TASK = "收到测量事件时，把读数乘固定系数，保留本次输入并返回换算结果。"


def _ref(*path):
    return {"$ref": list(path)}


def _workflow(name="measure_scale", factor=3):
    return {
        "name": name, "level": 2, "description": "Scale synthetic readings.",
        "workflow": {
            "events": ["measurement"],
            "steps": [
                {"op": "set", "key": "latest", "value": _ref("input", "reading")},
                {"op": "tool", "name": "multiply", "args": {
                    "value": _ref("input", "reading"), "factor": factor,
                }, "save": "answer"},
            ],
            "result": _ref("vars", "answer", "value"),
        },
        "tests": [{
            "input": {"kind": "measurement", "reading": 4},
            "expected": 4 * factor,
            "next_state": {"latest": 4},
            "calls": [{
                "name": "multiply", "args": {"value": 4, "factor": factor},
                "reply": {"status": "completed", "value": 4 * factor, "reason": None},
            }],
        }],
    }


def _compute():
    return {
        "name": "change_total", "level": 3, "description": "Sum positive changes.",
        "gap": {"capability": "positive_change_sum", "reason": "No list aggregation tool."},
        "source": (
            'def transform(data):\n    result = 0\n    for item in data["values"]:\n'
            '        if item > 0:\n            result = result + item\n    return result\n'
        ),
        "transform_tests": [
            {"input": {"values": [2, -3, 1]}, "expected": 3},
            {"input": {"values": []}, "expected": 0},
        ],
        "workflow": {
            "events": [],
            "steps": [{"op": "transform", "args": {"values": _ref("input", "values")}, "save": "answer"}],
            "result": _ref("vars", "answer"),
        },
        "tests": [{"input": {"values": [2, 4, -3]}, "expected": 6}],
    }


class _Model:
    def __init__(self):
        self.calls = []
        self.replies = iter(())

    def script(self, *replies):
        self.replies = iter(replies)

    def complete_json(self, system_prompt, data, *, model):
        self.calls.append((system_prompt, deepcopy(data), model))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return deepcopy(reply)


class EvolutionAcceptanceTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.now = 1_800_000_000
        self.model = _Model()
        self.actions = []
        self.catalog = Catalog([
            Tool("multiply", "convert", "Multiply a reading by an integer.", {
                "args": {"value": "integer", "factor": "integer"}, "result": "integer",
            }),
            Tool("announce", "notify", "Send a private notification.", {"args": {"text": "string"}}),
        ], handlers={
            "multiply": self.multiply,
            "announce": self.unexpected_notification_handler,
        }, events={"manual": None, "measurement": "bench_event", "internal": "internal_events"})
        self.open()
        self.addCleanup(lambda: self.store.close())
        self.message_count = 0

    def open(self, client=True, independent_check=None):
        self.store = Store(self.workspace / "acceptance.sqlite", clock=lambda: self.now)
        self.permissions = Permissions(self.store, OwnerBinding("owner", "private"))
        self.registry = SkillRegistry(self.store)
        self.scheduler = Scheduler(self.store, self.registry)
        self.evolution = Evolution(
            self.store, self.permissions, self.catalog, self.model if client else None,
            model=_MODEL, runtime_root=self.workspace / "active",
            quarantine_root=self.workspace / "quarantine", approval_ttl=60,
            independent_check=independent_check,
        )
        self.runtime = WorkflowRuntime(self.evolution, self.scheduler)

    def message(self, text=_TASK, *, sender="owner", chat="private", kind="p2p"):
        self.message_count += 1
        return OwnerMessage(f"message-{self.message_count}", sender, chat, kind, text)

    def multiply(self, request):
        self.actions.append(request.payload)
        return request.payload["value"] * request.payload["factor"]

    def unexpected_notification_handler(self, _request):
        self.actions.append("notification handler should never run")

    def submit(self, bundle=None, *, scope=_SCOPE):
        self.model.script(bundle if bundle is not None else _workflow())
        return self.evolution.generate(self.message(), capabilities=scope)

    def approve(self, candidate):
        return self.evolution.approve(self.message(candidate.approval_text), candidate.candidate_id)

    def publish(self, candidate):
        self.approve(candidate)
        return self.evolution.publish(candidate.candidate_id)

    def session(self, skill="measure_scale", *, scope=_SCOPE):
        message = self.message("运行合成任务")
        task = self.permissions.authorize(
            message, message.message_id, skill=skill, capabilities=scope, expires_at=self.now + 120,
        )
        self.assertIsNotNone(task)
        return self.scheduler.open_session(task.task_id, events=("measurement",))

    def test_generation_does_not_install_and_requires_bound_approval(self):
        for message in (
            self.message(sender="visitor"), self.message(chat="other"),
            self.message(kind="group"),
        ):
            with self.subTest(message=message.message_id), self.assertRaises(PermissionError):
                self.evolution.generate(message, capabilities=_SCOPE)
        self.assertEqual(self.model.calls, [])
        candidate = self.submit()
        self.assertEqual(candidate.status, "validated")
        self.assertEqual(candidate.owner_text, _TASK)
        self.assertEqual(candidate.model, _MODEL)
        self.assertEqual(candidate.capabilities, _SCOPE)
        self.assertEqual(len(self.model.calls), 1)
        _, request, model_name = self.model.calls[0]
        self.assertEqual(model_name, _MODEL)
        self.assertEqual(request["owner_task"], _TASK)
        self.assertEqual({tool["name"] for tool in request["inventory"]["tools"]}, {"multiply"})
        self.assertEqual(request["inventory"]["events"], {"manual": None, "measurement": "bench_event"})
        self.assertEqual({skill["name"] for skill in request["installed"]}, {"delivery"})
        self.assertEqual(set(request), {"owner_task", "inventory", "installed"})
        self.assertTrue((self.evolution.quarantine_root / candidate.candidate_id / "bundle.json").is_file())
        self.assertEqual(list(self.evolution.runtime_root.iterdir()), [])
        self.assertIsNone(self.registry.get(candidate.name))
        self.assertEqual(self.actions, [])

        with self.assertRaises(EvolutionError):
            self.evolution.publish(candidate.candidate_id)
        for message in (
            self.message(candidate.approval_text, sender="visitor"),
            self.message(candidate.approval_text + " altered"),
        ):
            with self.subTest(message=message.message_id), self.assertRaises(PermissionError):
                self.evolution.approve(message, candidate.candidate_id)
        release = self.publish(candidate)
        self.assertEqual((release.version, release.digest), (candidate.version, candidate.digest))
        files = self.evolution.runtime_root / release.name / release.version / release.digest
        self.assertEqual({path.name for path in files.iterdir()}, {"bundle.json", "workflow.json", "SKILL.md"})

    def test_bad_reply_is_repaired_once_with_original_task_and_retained_evidence(self):
        self.model.script(MAPError("response_format"), _workflow())
        message = self.message()
        candidate = self.evolution.generate(message, capabilities=_SCOPE)
        self.assertEqual(candidate.status, "validated")
        self.assertEqual(len(self.model.calls), 2)
        first, second = (entry[1] for entry in self.model.calls)
        self.assertEqual(first, {key: value for key, value in second.items() if key != "correction"})
        self.assertIn("error", second["correction"])
        self.assertEqual([entry["attempt"] for entry in candidate.evidence], [1, 2])
        self.assertIn("error", candidate.evidence[0])
        self.assertEqual(candidate.evidence[1]["checked"], {"workflow": 1, "transform": 0})
        with self.assertRaises(PermissionError):
            self.evolution.generate(message, capabilities=_SCOPE)
        self.assertEqual(len(self.model.calls), 2)
        self.assertEqual(self.actions, [])

    def test_unauthorized_capability_and_wrong_expected_fail_after_one_repair(self):
        forbidden = _workflow()
        forbidden["workflow"]["events"].append("internal")
        wrong = _workflow()
        wrong["tests"][0]["expected"] = 400
        self.model.script(forbidden, wrong)
        candidate = self.evolution.generate(self.message(), capabilities=_SCOPE)
        self.assertEqual(candidate.status, "failed")
        self.assertEqual(len(self.model.calls), 2)
        self.assertIn("scope", candidate.evidence[0]["error"])
        self.assertIn("output differs", candidate.evidence[1]["error"])
        self.assertIsNone(candidate.approval_text)
        self.assertIsNone(self.registry.get("measure_scale"))
        self.assertEqual(self.actions, [])
        with self.assertRaises(EvolutionError):
            self.evolution.publish(candidate.candidate_id)

    def test_changed_baseline_and_expired_candidate_require_fresh_generation(self):
        expired = self.submit(_workflow("short_lived"))
        self.now = expired.expires_at
        with self.assertRaisesRegex(EvolutionError, "expired"):
            self.approve(expired)

        # New candidates are created after the clock advance with the same initial inventory.
        stale = self.submit()
        installing = self.submit(_workflow("other_scale"))
        self.publish(installing)
        with self.assertRaisesRegex(EvolutionError, "baseline changed"):
            self.approve(stale)
        self.assertIsNone(self.registry.get(stale.name))

    def test_health_failure_leaves_prior_version_active(self):
        first = self.publish(self.submit())
        candidate = self.submit(_workflow(factor=8))
        self.approve(candidate)
        staged = self.evolution.quarantine_root / candidate.candidate_id / "bundle.json"
        staged.write_text("{}", encoding="utf-8")
        with self.assertRaises(EvolutionError):
            self.evolution.publish(candidate.candidate_id)
        self.assertEqual(self.evolution.load(first.name).digest, first.digest)
        self.assertEqual(self.registry.get(first.name).version, first.version)
        self.assertEqual(self.runtime.run(
            self.session().session_id, "measurement-1", {"kind": "measurement", "reading": 11},
        )["result"], 33)

    def test_restart_retains_state_dedup_and_rollback_invalidates_old_sessions(self):
        first = self.publish(self.submit())
        initial = self.session()
        first_event = {"kind": "measurement", "reading": -5}
        self.assertEqual(
            self.runtime.run(initial.session_id, "reading-1", first_event),
            {"status": "completed", "result": -15, "state": {"latest": -5}},
        )

        self.store.close()
        self.open(client=False)
        self.assertEqual(self.evolution.load(first.name).digest, first.digest)
        self.assertEqual(self.scheduler.load_state(initial.session_id), {"latest": -5})
        self.assertEqual(self.runtime.run(initial.session_id, "reading-1", first_event)["status"], "duplicate")
        self.assertEqual(self.actions, [{"value": -5, "factor": 3}])

        self.store.close()
        self.open()
        next_release = self.publish(self.submit(_workflow(factor=5)))
        self.assertNotEqual(first.version, next_release.version)
        with self.assertRaises(PermissionError):
            self.runtime.run(initial.session_id, "late", first_event)
        replacement = self.session()
        self.assertEqual(self.runtime.run(replacement.session_id, "reading-2", first_event)["result"], -25)

        with self.assertRaises(PermissionError):
            self.evolution.rollback(self.message("回滚 measure_scale", sender="visitor"), first.name)
        good_request = self.message("回滚 measure_scale")
        restored = self.evolution.rollback(good_request, first.name)
        self.assertEqual(restored.digest, first.digest)
        with self.assertRaises(PermissionError):
            self.evolution.rollback(good_request, first.name)
        with self.assertRaises(PermissionError):
            self.runtime.run(replacement.session_id, "late", first_event)
        with self.assertRaises(PermissionError):
            self.runtime.run(initial.session_id, "still-late", first_event)
        replay = self.session()
        self.assertEqual(self.runtime.run(replay.session_id, "reading-3", first_event)["result"], -15)
        self.assertIsNone(self.evolution.rollback(self.message("回滚 measure_scale"), first.name))
        self.assertEqual({item.name for item in self.registry.active()}, {"delivery"})

    def test_runtime_rejects_unsubscribed_event_and_ungranted_or_revoked_scope(self):
        self.publish(self.submit())
        permitted = self.session()
        limited = self.session(scope={"bench_event"})
        with self.assertRaises(EvolutionError):
            self.runtime.run(permitted.session_id, "bad-kind", {"kind": "internal", "reading": 3})
        event = {"kind": "measurement", "reading": 3}
        with self.assertRaises(PermissionError):
            self.runtime.run(limited.session_id, "missing-scope", event)
        self.assertTrue(self.permissions.revoke(self.message("停用合成任务"), permitted.task_id))
        with self.assertRaises(PermissionError):
            self.runtime.run(permitted.session_id, "revoked", event)
        self.assertEqual(self.actions, [])

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux execution backend")
    def test_l3_model_self_tests_cannot_satisfy_independent_approval(self):
        candidate = self.submit(_compute(), scope=set())
        self.assertEqual(candidate.status, "validated")
        with self.assertRaisesRegex(EvolutionError, "requires independent"):
            self.approve(candidate)

        def repeats_model_case(acceptance):
            return acceptance.run_transform({"values": [2, -3, 1]}) == 3

        self.store.close()
        self.open(independent_check=repeats_model_case)
        with self.assertRaisesRegex(EvolutionError, "failed independent"):
            self.approve(candidate)
        self.assertEqual(self.evolution.get(candidate.candidate_id).status, "validated")
        self.assertIsNone(self.registry.get(candidate.name))
        self.assertEqual(list(self.evolution.runtime_root.iterdir()), [])

    @unittest.skipUnless(sys.platform == "linux", "requires the Linux execution backend")
    def test_l3_validates_and_reuses_approved_source_on_unseen_input_after_restart(self):
        decisions = []

        def independent_check(acceptance):
            self.assertEqual(acceptance.owner_text, _TASK)
            observed = acceptance.run_transform({"values": [-91, 31, 12, 0]})
            decisions.append(observed)
            return observed == 43 and len(decisions) != 2

        self.store.close()
        self.open(independent_check=independent_check)
        candidate = self.submit(_compute(), scope=set())
        self.assertEqual(candidate.status, "validated")
        self.assertEqual(candidate.evidence[0]["checked"], {"transform": 2, "workflow": 1})
        self.approve(candidate)
        with self.assertRaisesRegex(EvolutionError, "failed independent"):
            self.evolution.publish(candidate.candidate_id)
        self.assertIsNone(self.registry.get(candidate.name))
        release = self.evolution.publish(candidate.candidate_id)
        self.assertEqual(decisions, [43, 43, 43])
        artifact = self.evolution.runtime_root / release.name / release.version / release.digest
        self.assertTrue((artifact / "transform.py").is_file())
        self.store.close()
        self.open(client=False)
        session = self.session(release.name, scope=set())
        result = self.runtime.run(session.session_id, "numbers-1", {"values": [50, 1, -42, 0, 12]})
        self.assertEqual(result["result"], 63)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.actions, [])

    @unittest.skipIf(sys.platform == "linux", "Linux runs the isolated worker")
    def test_l3_fails_closed_when_sandbox_execution_is_unavailable(self):
        candidate = self.submit(_compute(), scope=set())
        self.assertEqual(candidate.status, "failed")
        self.assertIn("backend unavailable", candidate.evidence[0]["error"])
        self.assertEqual(len(self.model.calls), 1)
        self.assertIsNone(self.registry.get("change_total"))

    def test_runtime_notification_uses_owner_outbox(self):
        bundle = {
            "name": "announce_value", "level": 2, "description": "Announce a synthetic reading.",
            "workflow": {
                "events": [],
                "steps": [{
                    "op": "tool", "name": "announce",
                    "args": {"text": _ref("input", "text")}, "save": "reply",
                }],
                "result": _ref("vars", "reply", "status"),
            },
            "tests": [{
                "input": {"text": "sample"},
                "expected": "pending",
                "calls": [{
                    "name": "announce", "args": {"text": "sample"},
                    "reply": {"status": "pending", "value": None, "reason": None},
                }],
            }],
        }
        release = self.publish(self.submit(bundle, scope={"notify"}))
        session = self.session(release.name, scope={"notify"})
        result = self.runtime.run(
            session.session_id, "notice-1", {"text": "reading available", "recipient": "other"},
        )
        self.assertEqual(result["result"], "pending")
        sent = []

        def collector(delivery):
            sent.append((delivery.recipient, delivery.payload))
            return SendResult("sent")

        self.runtime.outbox.drain(collector)
        self.assertEqual(sent, [("private", {"text": "reading available"})])
        self.assertEqual(self.actions, [])

    def test_probe_keeps_hidden_input_outside_model_and_redacts_blocked_reason(self):
        sentinel = "MODEL_OUTPUT_IS_PRIVATE"
        gateways = []

        class FakeGateway:
            def __init__(self, _key_file, _model):
                self.real_requests = 0
                self.repairs = 0
                self.errors = []
                self.http_status = None
                self.last_request = None
                gateways.append(self)

            def complete_json(self, _prompt, data, *, model):
                self.real_requests += 1
                self.errors.append(None)
                self.last_request = deepcopy(data)
                return {"blocked": sentinel}

        report = probe(2, "<unused>", _MODEL, gateway_factory=FakeGateway)
        self.assertFalse(report["passed"])
        self.assertEqual(report["reason"], "model_blocked")
        self.assertEqual(report["attempt_reasons"], ["model_blocked"])
        self.assertEqual(report["real_requests"], 1)
        self.assertEqual(report["repair_attempts"], 0)
        self.assertNotIn(sentinel, json.dumps(report))
        self.assertEqual(set(gateways[0].last_request), {"owner_task", "inventory", "installed"})
        for sample in (-11, 17):
            self.assertNotIn(str(sample), gateways[0].last_request["owner_task"])


    def test_probe_response_metadata_only_reports_allowlisted_fields(self):
        sentinel = "MODEL_OUTPUT_IS_PRIVATE"
        response = json.dumps({
            "choices": [{
                "finish_reason": sentinel,
                "message": {
                    "content": "```json\n" + sentinel + "\n```",
                    "reasoning_content": sentinel,
                },
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 22, "total_tokens": sentinel},
            "request_debug": sentinel,
        }).encode("utf-8")
        metadata = _response_details(200, response)
        self.assertEqual(metadata, {
            "http_status": 200, "body_kind": "json", "choice_count": 1,
            "finish_reason": "other", "content_kind": "text", "content_chars": len(sentinel) + 12,
            "has_markdown_fence": True, "starts_like_json_object": False,
            "has_reasoning": True, "has_tool_calls": False,
            "usage": {"prompt_tokens": 10, "completion_tokens": 22},
        })
        self.assertNotIn(sentinel, json.dumps(metadata))
        self.assertEqual(
            _response_details(503, response),
            {"http_status": 503, "body_kind": "not_available"},
        )
        reason = _validation_reason("expected fields name, level, description, workflow, tests")
        self.assertEqual(reason, "candidate_envelope_shape")
        missing = _missing_fields({sentinel: sentinel, "name": sentinel, "level": 3}, reason)
        self.assertEqual(missing, ["description", "workflow", "tests"])
        self.assertNotIn(sentinel, json.dumps(missing))
        self.assertEqual(_validation_reason(sentinel), "candidate_validation")

if __name__ == "__main__":
    unittest.main()
