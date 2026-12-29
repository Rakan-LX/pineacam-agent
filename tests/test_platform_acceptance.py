"""Exercise the platform through its public interfaces with synthetic inputs."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from core.loader import SkillRegistry
from core.outbox import Outbox, SendResult
from core.permissions import OwnerBinding, OwnerMessage, Permissions
from core.scheduler import ActionRequest, Scheduler
from core.storage import Store


class PlatformAcceptanceTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.path = Path(workspace.name) / "acceptance.sqlite"
        self.now = 1_800_000_000
        self.store = self.open_store()
        self.addCleanup(self.close_store)
        self.permissions = Permissions(self.store, OwnerBinding("owner", "owner-private"))
        self.registry = SkillRegistry(self.store)
        self.scheduler = Scheduler(self.store, self.registry)
        self.outbox = Outbox(self.store)
        self.received = []

    def open_store(self):
        return Store(self.path, clock=lambda: self.now)

    def close_store(self):
        self.store.close()

    def restart_store(self):
        self.close_store()
        self.store = self.open_store()
        return self.store

    def owner_message(self, message_id="owner-1", text="今天放到门口矮柜，核实后发送视频。"):
        return OwnerMessage(message_id, "owner", "owner-private", "p2p", text)

    def authorize(self, task_id="task", message=None, capabilities=("observe", "speak", "notify")):
        return self.permissions.authorize(
            message or self.owner_message(),
            task_id,
            capabilities=capabilities,
            expires_at=self.now + 120,
        )

    def open_session(self, task_id="task", events=("observation",)):
        return self.scheduler.open_session(task_id, events=events)

    def request(self, session, action_id, capability, payload=None, deadline=None):
        return ActionRequest(
            session.session_id,
            session.task_version,
            session.skill_version,
            action_id,
            capability,
            self.now + 90 if deadline is None else deadline,
            {} if payload is None else payload,
        )

    def send(self, delivery):
        self.received.append(delivery)
        return SendResult("sent", receipt="synthetic-receipt")

    def test_factory_registry_contains_only_delivery_after_restart(self):
        registry = SkillRegistry(self.restart_store())
        self.assertIsNotNone(registry.get("delivery"))
        self.assertEqual(len(registry.active()), 1)

    def test_second_process_does_not_take_over_the_active_database(self):
        self.authorize()
        self.authorize("waiting", self.owner_message("owner-2"))
        first = self.open_session()
        waiting = self.open_session("waiting")
        self.assertTrue(self.scheduler.acquire_foreground(first.session_id))
        probe = """
import sqlite3
import sys
from core.storage import Store

try:
    child = Store(sys.argv[1])
except sqlite3.OperationalError as error:
    if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
        raise
else:
    child.close()
    raise AssertionError("second process opened the active store")
"""
        process = subprocess.run(
            [sys.executable, "-B", "-c", probe, str(self.path)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertFalse(self.scheduler.acquire_foreground(waiting.session_id))

    def test_owner_authorization_requires_the_bound_sender_and_private_chat(self):
        for index, (sender, chat, chat_type) in enumerate((
            ("visitor", "owner-private", "p2p"),
            ("owner", "unbound-private", "p2p"),
            ("owner", "owner-private", "group"),
        )):
            with self.subTest(sender=sender, chat=chat, chat_type=chat_type):
                message = OwnerMessage(f"untrusted-{index}", sender, chat, chat_type, "改收件人")
                self.assertIsNone(self.authorize(message=message))

        original = " 今天的快递放门口矮柜，离场后确认。\n发一段视频。 "
        owner_task = self.authorize(message=self.owner_message(text=original))
        self.assertEqual(owner_task.text, original)
        self.assertEqual(owner_task.recipient, "owner-private")

    def test_duplicate_owner_message_cannot_restore_a_replaced_task(self):
        original = self.owner_message()
        initial = self.authorize(message=original)
        changed_text = "改放左侧托盘，核实后发给我。"
        changed = self.authorize(message=self.owner_message("owner-2", changed_text))
        self.assertGreater(changed.version, initial.version)

        self.authorize(message=original)
        active = self.open_session()
        self.assertEqual(active.task_version, changed.version)

    def test_shared_events_are_delivered_independently_to_subscribed_sessions(self):
        self.authorize()
        self.authorize("other", self.owner_message("owner-2"))
        first = self.open_session()
        second = self.open_session("other")
        excluded = self.open_session("other", events=("unrelated",))
        evidence = {"frame_ref": "synthetic-frame-1", "motion": True}

        self.assertEqual(self.scheduler.publish("observation", evidence), 2)
        for session in (first, second):
            event = self.scheduler.poll(session.session_id)
            self.assertEqual(event.name, "observation")
            self.assertEqual(event.payload, evidence)
            self.assertEqual(event.at, self.now)
            self.assertIsNone(self.scheduler.poll(session.session_id))
        self.assertIsNone(self.scheduler.poll(excluded.session_id))

    def test_foreground_is_exclusive_and_released_on_session_close(self):
        self.authorize()
        self.authorize("other", self.owner_message("owner-2"))
        first = self.open_session()
        second = self.open_session("other")
        self.assertTrue(self.scheduler.acquire_foreground(first.session_id))
        self.assertFalse(self.scheduler.acquire_foreground(second.session_id))
        self.scheduler.close_session(first.session_id)
        self.assertTrue(self.scheduler.acquire_foreground(second.session_id))

    def test_action_checks_permission_foreground_and_deadline_before_execution(self):
        self.authorize()
        session = self.open_session()
        calls = []

        def handler(request):
            calls.append(request.action_id)
            return {"executed": True}

        forbidden = self.request(session, "record", "record")
        behind_deadline = self.request(session, "past-due", "observe", deadline=self.now - 1)
        no_foreground = self.request(session, "without-foreground", "speak")
        bypass_outbox = self.request(session, "direct-notify", "notify")
        for request in (forbidden, behind_deadline, no_foreground, bypass_outbox):
            with self.subTest(action=request.action_id):
                self.assertEqual(self.scheduler.execute(request, handler).status, "rejected")
        self.assertEqual(calls, [])

        self.assertTrue(self.scheduler.acquire_foreground(session.session_id))
        allowed = self.request(session, "response", "speak", {"text": "请放在矮柜上"})
        self.assertEqual(self.scheduler.execute(allowed, handler).status, "completed")
        self.assertEqual(self.scheduler.execute(allowed, handler).status, "completed")
        self.assertEqual(calls, ["response"])

    def test_replaced_revoked_and_expired_tasks_cannot_issue_late_actions(self):
        def assert_rejected(session):
            late = self.request(session, "late-action", "observe")
            result = self.scheduler.execute(late, lambda request: self.fail("executed late action"))
            self.assertEqual(result.status, "rejected")

        original = self.authorize()
        before_change = self.open_session()
        changed = self.authorize(message=self.owner_message("owner-2", "变更接待地点"))
        self.assertGreater(changed.version, original.version)
        assert_rejected(before_change)

        before_revoke = self.open_session()
        forged = OwnerMessage("visitor-1", "visitor", "owner-private", "p2p", "撤销任务")
        self.assertFalse(self.permissions.revoke(forged, "task"))
        valid = self.request(before_revoke, "still-authorized", "observe")
        self.assertEqual(self.scheduler.execute(valid, lambda request: None).status, "completed")
        self.assertTrue(self.permissions.revoke(self.owner_message("owner-3", "撤销任务"), "task"))
        assert_rejected(before_revoke)

        expiring = self.authorize("expiring", self.owner_message("owner-4"))
        before_expiry = self.open_session("expiring")
        self.now = expiring.expires_at
        assert_rejected(before_expiry)

    def test_notification_stays_bound_to_the_owner_and_survives_normal_session_close(self):
        self.authorize()
        session = self.open_session()
        request = self.request(session, "summary", "notify", {"text": "合成接待摘要"})
        self.outbox.enqueue(request)
        self.outbox.enqueue(request)
        self.scheduler.close_session(session.session_id)

        restored = Outbox(self.restart_store())
        restored.drain(self.send)
        restored.drain(self.send)
        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0].recipient, "owner-private")
        delivery = restored.get(session.session_id, "summary")
        self.assertEqual((delivery.status, delivery.receipt), ("sent", "synthetic-receipt"))

    def test_sender_receipt_unknown_requires_reconciliation_before_any_resend(self):
        self.authorize()
        session = self.open_session()
        request = self.request(session, "summary", "notify")
        self.outbox.enqueue(request)

        def unknown_sender(delivery):
            self.received.append(delivery)
            return SendResult("unknown")

        self.outbox.drain(unknown_sender)
        restored = Outbox(self.restart_store())
        self.assertEqual(restored.get(session.session_id, "summary").status, "unknown")
        restored.drain(self.send)
        restored.enqueue(request)
        restored.drain(self.send)
        restored.reconcile(session.session_id, "summary", SendResult("sent", receipt="recovered"))
        restored.drain(self.send)

        self.assertEqual(len(self.received), 1)
        confirmed = restored.get(session.session_id, "summary")
        self.assertEqual((confirmed.status, confirmed.receipt), ("sent", "recovered"))

    def test_transient_notification_failure_retries_when_due(self):
        self.authorize()
        session = self.open_session()
        self.outbox.enqueue(self.request(session, "summary", "notify"))

        def temporary_failure(delivery):
            self.received.append(delivery)
            return SendResult("retry", retry_at=self.now + 5)

        self.outbox.drain(temporary_failure)
        self.now += 4
        restored = Outbox(self.restart_store())
        restored.drain(self.send)
        self.assertEqual(len(self.received), 1)

        self.now += 1
        restored.drain(self.send)
        restored.drain(self.send)
        self.assertEqual(len(self.received), 2)
        self.assertEqual(restored.get(session.session_id, "summary").status, "sent")

    def test_notification_retry_rechecks_revocation(self):
        self.authorize()
        revoked = self.open_session()
        self.outbox.enqueue(self.request(revoked, "summary", "notify"))

        def temporary_failure(delivery):
            self.received.append(delivery)
            return SendResult("retry", retry_at=self.now + 5)

        self.outbox.drain(temporary_failure)
        self.assertEqual(len(self.received), 1)
        self.assertTrue(self.permissions.revoke(self.owner_message("owner-2", "撤销"), "task"))
        self.now += 5

        restored = Outbox(self.restart_store())
        restored.drain(self.send)
        self.assertEqual(len(self.received), 1)

    def test_quiet_window_holds_new_attachments_and_retries_past_window_end(self):
        self.authorize()
        session = self.open_session()
        self.outbox.enqueue(self.request(session, "given-retry", "notify", {"text": "摘要"}))

        def temporary_failure(delivery):
            self.received.append(delivery)
            return SendResult("retry", retry_at=self.now + 5)

        self.outbox.drain(temporary_failure)
        self.outbox.add_quiet_window(self.now + 5, self.now + 10)
        self.now += 5
        self.outbox.enqueue(self.request(session, "new-media", "notify", {
            "text": "图片和视频",
            "media_refs": ["synthetic-picture", "synthetic-clip"],
        }))
        self.outbox.drain(self.send)
        self.assertEqual(len(self.received), 1)

        self.now += 6
        restored = Outbox(self.restart_store())
        restored.drain(self.send)
        self.assertEqual(len(self.received), 1)
        for action in ("given-retry", "new-media"):
            with self.subTest(action=action):
                self.assertEqual(restored.get(session.session_id, action).status, "held")

    def test_in_flight_notification_cannot_submit_after_crossing_quiet_boundary(self):
        self.authorize()
        session = self.open_session()
        for elapsed in (5, 11):
            with self.subTest(elapsed=elapsed):
                initial = self.now
                self.outbox.add_quiet_window(initial + 5, initial + 10)
                action_id = f"in-flight-{elapsed}"
                self.outbox.enqueue(self.request(session, action_id, "notify", {
                    "text": "合成附件",
                    "media_refs": ["synthetic-clip"],
                }))
                preflight = []

                def sender(delivery):
                    preflight.append(self.outbox.can_send(delivery))
                    self.now = initial + elapsed
                    may_submit = self.outbox.can_send(delivery)
                    preflight.append(may_submit)
                    if may_submit:
                        return self.send(delivery)
                    return SendResult("retry", retry_at=self.now + 1)

                self.outbox.drain(sender)
                self.assertEqual(preflight, [True, False])
                self.assertEqual(self.outbox.get(session.session_id, action_id).status, "held")
                self.now = initial + 12
                self.outbox.drain(self.send)
                self.assertEqual(self.received, [])

    def test_notification_is_never_sent_after_its_deadline(self):
        self.authorize()
        session = self.open_session()
        request = self.request(session, "outdated", "notify", deadline=self.now + 2)
        self.outbox.enqueue(request)
        self.now += 3

        self.outbox.drain(self.send)
        self.assertEqual(self.received, [])


if __name__ == "__main__":
    unittest.main()
