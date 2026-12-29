"""Synthetic property reports through the real catalog, session and event gates."""

import asyncio
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from core.loader import SkillRegistry
from core.permissions import OwnerBinding, OwnerMessage, Permissions
from core.scheduler import ActionRequest, Scheduler
from core.storage import Store
from evolution.planner import Catalog
from evolution.publisher import Evolution
from evolution.runtime import WorkflowRuntime
from tools.contact import ContactService, DailyWindow
from tools.miot_contact import MiotContact


def owner(key, text):
    return OwnerMessage(key, "fixture", "test", "p2p", text)


class ContactTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1_800_000_000
        self.store = self.enterContext(Store(":memory:", clock=lambda: self.now))
        self.permissions = Permissions(self.store, OwnerBinding("fixture", "test"))
        self.scheduler = Scheduler(self.store, SkillRegistry(self.store))
        self.bind()

    def bind(self, window=None):
        self.contact = ContactService(self.scheduler, "bench", max_age=60, event_window=window)
        self.catalog = Catalog(
            [self.contact.tool], handlers={self.contact.tool.name: self.contact.handle},
            events={"manual": None, **self.contact.events},
        )
        self.scope = {self.contact.capability}
        self.count = 0

    def start_session(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        client = Mock()
        client.complete_json.return_value = {
            "name": "fixture_probe", "level": 2, "description": "Return a synthetic reading.",
            "workflow": {
                "events": [self.contact.opened, self.contact.closed],
                "steps": [{"op": "tool", "name": self.contact.tool.name, "args": {}, "save": "sample"}],
                "result": {"$ref": ["vars", "sample", "value", "state"]},
            },
            "tests": [{
                "input": {"kind": self.contact.opened}, "expected": "open",
                "calls": [{"name": self.contact.tool.name, "args": {}, "reply": {
                    "status": "completed", "value": {"state": "open"}, "reason": None,
                }}],
            }],
        }
        engine = Evolution(
            self.store, self.permissions, self.catalog, client, model="MiniCPM-TestFixture",
            runtime_root=root / "active", quarantine_root=root / "quarantine",
        )
        proposal = engine.generate(owner("1", "Read the test sensor"), capabilities=self.scope)
        self.assertEqual(proposal.status, "validated")
        engine.approve(owner("2", proposal.approval_text), proposal.candidate_id)
        release = engine.publish(proposal.candidate_id)
        self.permissions.authorize(owner("3", "Run the test"), "task", skill=release.name,
                                   capabilities=self.scope, expires_at=self.now + 600)
        self.runtime = WorkflowRuntime(engine, self.scheduler)
        self.session = self.runtime.open_session("task")

    def read(self, args=None, contact=None):
        target = contact or self.contact
        self.count += 1
        s = self.session
        request = ActionRequest(s.session_id, s.task_version, s.skill_version, f"test:{self.count}",
                                target.capability, self.now + 1, {} if args is None else args)
        return self.scheduler.execute(request, target.handle)

    def report(self, state, **kwargs):
        self.now += 1
        return self.contact.observe(state, observed_at=self.now, **kwargs)

    def test_session_scope_transition_replay_and_revocation(self):
        self.start_session()
        sid = self.session.session_id
        self.assertEqual(self.catalog.inventory(set()), {"tools": [], "events": {"manual": None}})
        self.assertEqual(self.read(contact=ContactService(self.scheduler, "other")).reason,
                         "capability_denied")
        self.assertEqual(self.read({"did": "different"}).reason, "invalid_contact_arguments")
        self.assertEqual(self.read().value["state"], "unknown")
        self.assertEqual(self.report("closed", snapshot=True), 0)
        self.assertEqual(self.report("closed"), 0)
        self.assertEqual(self.report("open"), 1)
        self.assertEqual(self.contact.observe("closed", observed_at=self.now - 1), 0)
        self.assertEqual(self.contact.observe("closed", observed_at=self.now + 1), 0)
        self.assertEqual(self.contact.observe("open", observed_at=self.now), 0)
        event = self.scheduler.poll(sid)
        self.assertEqual(event.name, self.contact.opened)
        self.assertEqual(event.payload["state"], "open")
        self.assertEqual(set(event.payload), {"kind", "event_id", "sensor", "state",
                                             "observed_at", "valid_until", "reason"})
        args = sid, event.payload["event_id"], event.payload
        self.assertEqual(self.runtime.run(*args)["result"], "open")
        self.assertEqual(self.runtime.run(*args)["status"], "duplicate")
        self.assertIsNone(self.scheduler.poll(sid))
        self.assertEqual(self.report("closed"), 1)
        self.assertTrue(self.permissions.revoke(owner("4", "Revoke"), "task"))
        self.assertIsNone(self.scheduler.poll(sid))
        self.assertEqual(self.read().reason, "revoked_task")
        self.assertEqual(self.report("open"), 0)

    def test_no_transition_on_snapshot_expiry_or_reconnect(self):
        self.start_session()
        self.assertEqual(self.report("closed"), 0)
        self.assertEqual(self.report("open", snapshot=True), 0)
        self.assertEqual(self.read().value["state"], "open")
        self.now += 60
        self.assertEqual(self.read().value["reason"], "stale")
        self.assertEqual(self.read().value["state"], "unknown")
        self.assertEqual(self.report("closed"), 0)
        self.contact.disconnect()
        self.assertEqual(self.read().value["reason"], "unavailable")
        self.assertEqual(self.report("open"), 0)
        self.assertIsNone(self.scheduler.poll(self.session.session_id))

    def test_local_window_filters_events_but_keeps_state(self):
        window = DailyWindow("09:30", "10:30", "Asia/Shanghai")
        self.bind(window)
        start = datetime.fromisoformat("2027-02-03T09:30:00+08:00").timestamp()
        self.now = start - 3
        self.start_session()
        sid = self.session.session_id
        self.report("closed", snapshot=True)
        self.assertEqual(self.report("open"), 0)  # 09:29:59
        self.assertEqual(self.read().value["state"], "open")
        self.assertEqual(self.report("open"), 0)  # Already open at 09:30.
        self.assertIsNone(self.scheduler.poll(sid))
        self.assertEqual(self.report("closed"), 1)
        self.assertEqual(self.scheduler.poll(sid).name, self.contact.closed)
        self.assertEqual(self.report("open"), 1)
        self.assertEqual(self.scheduler.poll(sid).name, self.contact.opened)
        self.assertEqual(window.deadline(start), start + 3600)
        self.assertIsNone(window.deadline(start + 3600))
        self.assertEqual(window.deadline(start + 86400), start + 90000)

    def test_end_of_window_clips_pending_event_and_drops_late_reports(self):
        self.bind(DailyWindow("09:30", "10:30", "Asia/Shanghai"))
        end = datetime.fromisoformat("2027-02-03T10:30:00+08:00").timestamp()
        self.now = end - 3
        self.start_session()
        sid = self.session.session_id
        self.report("closed", snapshot=True)
        self.assertEqual(self.report("open"), 1)
        self.assertEqual(self.scheduler.poll(sid).payload["valid_until"], end)
        self.now = end
        self.assertEqual(self.contact.observe("closed", observed_at=end - 0.5), 0)
        self.assertEqual(self.contact.observe("open", observed_at=end), 0)
        self.assertIsNone(self.scheduler.poll(sid))
        self.assertEqual(self.read().value["state"], "open")

    async def test_property_filter_read_race_and_cleanup(self):
        self.start_session()
        source = MiotContact(self.contact, did="fixture-id", siid=3, piid=7,
                             open_value=False, closed_value=True)
        ready, stop = asyncio.Event(), asyncio.Event()
        callbacks = []

        async def subscribe(device, callback):
            self.assertEqual(device, "fixture-id")
            callbacks.append(callback)

        def push(value, device="fixture-id", prop=7):
            self.now += 1
            callbacks[0](device, 3, prop, value, self.now)

        async def read(device, service, prop):
            self.assertEqual((device, service, prop), ("fixture-id", 3, 7))
            push(True)
            push(False)
            ready.set()
            return True  # Late snapshot from before the pushes.

        unsub = AsyncMock()
        watcher = asyncio.create_task(source.watch(read, subscribe, unsub, stop, refresh=30))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            await asyncio.sleep(0)
            push(True, device="unrelated")
            push(True, prop=6)
            self.assertEqual(self.read().value["state"], "open")
            self.assertEqual(self.scheduler.poll(self.session.session_id).name, self.contact.opened)
            push(1)  # A numeric value must not impersonate a boolean.
            self.assertEqual(self.read().value["state"], "unknown")
            push(False)
            push(True)
            self.assertEqual(self.scheduler.poll(self.session.session_id).name, self.contact.closed)
        finally:
            stop.set()
            await asyncio.wait_for(watcher, 2)
        unsub.assert_awaited_once_with("fixture-id")
        push(False)
        self.assertEqual(self.read().value["state"], "unknown")
        self.assertIsNone(self.scheduler.poll(self.session.session_id))
        self.assertNotIn("fixture-id", str(self.catalog.inventory()))

    async def test_hub_snapshot_push_failure_and_new_subscription(self):
        self.start_session()
        sensor = MiotContact(self.contact, did="fixture-id", siid=2, piid=1,
                             open_value=1, closed_value=0)
        hub = Mock()
        hub.can_push.return_value = True
        hub.sub_device_props_async = AsyncMock()
        hub.get_prop_async = AsyncMock(return_value={"code": 0, "value": 0})
        stop = asyncio.Event()

        async def wait_for_state(state):
            while self.read().value["state"] != state:
                await asyncio.sleep(0.005)

        def push(callback, code):
            self.now += 1
            callback(SimpleNamespace(
                did="fixture-id", timestamp_ms=self.now * 1000,
                changes=[SimpleNamespace(siid=2, piid=1, value=code)],
            ))

        first = asyncio.create_task(sensor.watch_hub(hub, stop, refresh=30))
        try:
            await asyncio.wait_for(wait_for_state("closed"), 2)
            hub.get_prop_async.assert_awaited_once_with("fixture-id", 2, 1)
            self.assertEqual(hub.sub_device_props_async.call_args.args[0], "fixture-id")
            old_callback = hub.sub_device_props_async.call_args.args[1]
            # A misrouted message must be discarded before looking up changes or values.
            old_callback(SimpleNamespace(did="unrelated"))
            old_callback(SimpleNamespace(did="fixture-id", changes=[SimpleNamespace(siid=2, piid=5)]))
            self.assertEqual(self.read().value["state"], "closed")
            push(old_callback, 1)
            self.assertEqual(self.scheduler.poll(self.session.session_id).name, self.contact.opened)
            with self.assertRaises(RuntimeError):
                await sensor.watch_hub(hub, stop, refresh=30)
            hub.can_push.return_value = False
            push(old_callback, 0)
            self.assertEqual(self.read().value["state"], "unknown")
        finally:
            stop.set()
            await asyncio.wait_for(first, 2)
        hub.unsub_device_props.assert_called_once_with("fixture-id")
        self.now += 1
        stop.clear()
        hub.can_push.return_value = True
        hub.get_prop_async.return_value = {"code": -1, "value": 1}
        second = asyncio.create_task(sensor.watch_hub(hub, stop, refresh=30))
        try:
            async def wait_for_new_read():
                while self.read().value["observed_at"] != self.now:
                    await asyncio.sleep(0.005)

            await asyncio.wait_for(wait_for_new_read(), 2)
            self.assertEqual(self.read().value["state"], "unknown")
            push(old_callback, 1)
            self.assertEqual(self.read().value["state"], "unknown")
            push(hub.sub_device_props_async.call_args.args[1], 0)
            self.assertEqual(self.read().value["state"], "closed")
            self.assertIsNone(self.scheduler.poll(self.session.session_id))
        finally:
            second.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await second
        self.assertEqual(hub.unsub_device_props.call_count, 2)
        self.assertEqual(self.read().value["state"], "unknown")
