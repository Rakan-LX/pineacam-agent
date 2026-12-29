"""Offline delivery checks with BotMux-shaped callbacks and a simulated DM ingress."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.permissions import OwnerBinding
from native.video.maix_avc import AccessUnit
from tests.live_delivery import DeliveryConsole
from tests.probe_botmux_delivery import (
    ACTION_STANDBY,
    ACTION_START,
    ACTION_STOP,
    CARD_TTL,
    TASK_ID,
    DeliveryProbe,
)
from tests.test_delivery_live import AVC


OWNER = "ou_fixture_owner"
CHAT = "oc_fixture_private"
APP = "cli_fixture_notice"
OTHER_APP = "cli_fixture_agent"
AUTHORIZATION = "Bearer fixture-only-host-token"
ORIGINAL = "今天有快递送来，请让快递员放在门口的置物凳上，放置后核实位置。"
REPLACEMENT = "今天请让快递员把快递放在门口的桌子上，放好后核实位置。"
OWNER_TZ = timezone(timedelta(hours=8))


def card_actions(card):
    """Read callback values from rendered buttons instead of inventing button data."""
    values = {}
    pending = [card]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        if isinstance(item, dict):
            if item.get("type") == "callback" and isinstance(item.get("value"), dict):
                value = item["value"]
                values[value["action"]] = value
            pending.extend(item.values())
    return values


class BotmuxDeliveryTest(unittest.TestCase):
    def setUp(self):
        blocked_operations = (
            "subprocess.Popen",
            "os.system",
            "socket.create_connection",
            "socket.getaddrinfo",
            "socket.socket.bind",
            "socket.socket.connect",
            "socket.socket.connect_ex",
            "socket.socket.sendto",
        )
        for operation in blocked_operations:
            blocker = self.enterContext(patch(operation, side_effect=AssertionError(operation)))
            self.addCleanup(blocker.assert_not_called)
        self.now = datetime(2026, 12, 23, 12, tzinfo=OWNER_TZ).timestamp()
        self.probe = DeliveryProbe(
            OwnerBinding(OWNER, CHAT), APP, AUTHORIZATION.removeprefix("Bearer "),
            clock=lambda: self.now,
        )
        self.addCleanup(self.probe.store.close)
        self.write_state = self.enterContext(patch.object(
            self.probe.duty, "set_state", wraps=self.probe.duty.set_state,
        ))

    def message(self, **fields):
        return {
            "larkAppId": APP,
            "chatId": CHAT,
            "chatType": "p2p",
            "senderOpenId": OWNER,
            "senderType": "user",
            "msgType": "text",
            "messageId": "om_fixture_task",
            "content": ORIGINAL,
            "ts": self.now,
            **fields,
        }

    def offer(self, *, card_id="om_fixture_card", **fields):
        response = self.probe.submit_message(self.message(**fields), trusted=True)
        self.assertEqual(response["schemaVersion"], 1)
        card = response["reply"]["card"]
        self.assertEqual(card["schema"], "2.0")
        nonce = card_actions(card)[ACTION_START]["nonce"]
        self.assertTrue(self.probe.bind_card(card_id, nonce=nonce))
        return card

    def callback(self, card, selector, *, card_id="om_fixture_card", event_id="evt_fixture_click"):
        # BotMux v1 plugin request shape, from src/core/plugins/card-actions/protocol.ts.
        return {
            "schemaVersion": 1,
            "eventId": event_id,
            "larkAppId": APP,
            "operator": {"open_id": OWNER},
            "context": {"open_message_id": card_id, "open_chat_id": CHAT},
            "actionName": selector,
            "action": {
                "name": None,
                "value": deepcopy(card_actions(card)[selector]),
                "option": None,
                "formValue": {},
            },
            "privileges": {"canOperate": True, "canTalk": True},
        }

    def click(self, event, *, authorization=AUTHORIZATION):
        response = self.probe.handle_card(event, authorization=authorization)
        self.assertEqual(response["schemaVersion"], 1)
        self.assertNotIn("reply", response)
        ack = response["ack"]
        toast = ack["toast"]
        self.assertIn(toast["type"], {"success", "info", "warning", "error"})
        self.assertTrue(toast["content"].strip())
        if "card" in ack:
            self.assertEqual(ack["card"]["schema"], "2.0")
            self.assertIn("elements", ack["card"]["body"])
        return ack

    def assert_rejected(self, event, *, authorization=AUTHORIZATION):
        before = self.probe.duty.active
        calls = self.write_state.call_count
        ack = self.click(event, authorization=authorization)
        self.assertIn(ack["toast"]["type"], {"error", "warning", "info"})
        self.assertEqual(self.probe.duty.active, before)
        self.assertEqual(self.write_state.call_count, calls)
        return ack

    def assert_task(self, expected_text=ORIGINAL, version=1):
        task = self.probe.permissions.get(TASK_ID)
        self.assertIsNotNone(task)
        self.assertEqual(task.text, expected_text)
        self.assertEqual(task.version, version)
        self.assertEqual(task.skill, "delivery")
        self.assertEqual(task.recipient, CHAT)
        return task

    def test_natural_language_offers_a_choice_then_starts_and_stops(self):
        offer = self.offer()
        rendered = json.dumps(offer, ensure_ascii=False)
        self.assertIn(ORIGINAL, rendered)
        self.assertIn("待机", rendered)
        self.assertIn("是否开始值守", rendered)
        self.assertIn("是，开始值守", rendered)
        self.assertIn("否，保持待机", rendered)
        self.assertEqual(set(card_actions(offer)), {ACTION_START, ACTION_STANDBY})
        self.assert_task()
        self.assertFalse(self.probe.duty.active)
        self.write_state.assert_not_called()

        start = self.callback(offer, ACTION_START)
        started = self.click(start)
        self.assertEqual(started["toast"]["type"], "success")
        self.assertTrue(self.probe.duty.active)
        self.assertIn("值守中", json.dumps(started["card"], ensure_ascii=False))
        self.assertIn(ACTION_STOP, card_actions(started["card"]))
        self.assert_task()
        self.write_state.assert_called_once()

        stop = self.callback(started["card"], ACTION_STOP, event_id="evt_fixture_stop")
        stopped = self.click(stop)
        self.assertEqual(stopped["toast"]["type"], "success")
        self.assertFalse(self.probe.duty.active)
        self.assertIn("待机", json.dumps(stopped["card"], ensure_ascii=False))
        self.assert_task()
        self.assertEqual(self.write_state.call_count, 2)

    def test_no_keeps_task_without_enabling_duty(self):
        offer = self.offer()
        declined = self.click(self.callback(offer, ACTION_STANDBY, event_id=None))
        self.assertIn(declined["toast"]["type"], {"success", "info"})
        self.assertIn("待机", json.dumps(declined["card"], ensure_ascii=False))
        self.assertFalse(self.probe.duty.active)
        self.assert_task()
        self.write_state.assert_not_called()
        self.assert_rejected(self.callback(offer, ACTION_START, event_id=None))

    def test_replayed_message_and_click_do_not_reapply_operations(self):
        offer = self.offer()
        duplicate = self.probe.submit_message(self.message(), trusted=True)
        self.assertFalse(duplicate.get("reply", {}).get("card"))
        self.assert_task()

        start = self.callback(offer, ACTION_START)
        self.assertEqual(self.click(start)["toast"]["type"], "success")
        self.click(start)
        self.click({**start, "eventId": "evt_fixture_second_click"})
        self.assertTrue(self.probe.duty.active)
        self.write_state.assert_called_once()

    def test_other_bot_chat_actor_or_untrusted_callback_cannot_control_task(self):
        offer = self.offer()
        start = self.callback(offer, ACTION_START)
        invalid_callbacks = {
            "wrong bot": {"larkAppId": OTHER_APP},
            "wrong chat": {"context": {**start["context"], "open_chat_id": "oc_other"}},
            "wrong message": {"context": {**start["context"], "open_message_id": "om_other"}},
            "wrong actor": {"operator": {"open_id": "ou_other"}},
            "no permission": {"privileges": {"canOperate": False, "canTalk": False}},
            "nonboolean privileges": {"privileges": {"canOperate": "true", "canTalk": True}},
        }
        for name, fields in invalid_callbacks.items():
            with self.subTest(case=name):
                self.assert_rejected({**start, **fields})
        without_privileges = {key: value for key, value in start.items() if key != "privileges"}
        self.assert_rejected(without_privileges)
        self.assert_rejected(start, authorization="Bearer invalid")
        self.assertEqual(self.click(start)["toast"]["type"], "success")

    def test_tampered_action_is_rejected(self):
        offer = self.offer()
        start = self.callback(offer, ACTION_START)
        altered = deepcopy(start)
        altered["actionName"] = altered["action"]["value"]["action"] = "delivery.open-door"
        self.assert_rejected(altered)
        self.assertEqual(self.click(start)["toast"]["type"], "success")

    def test_unpaired_private_message_and_unsupported_commands_are_rejected(self):
        cases = (
            (False, {}),
            (True, {"larkAppId": OTHER_APP}),
            (True, {"chatId": "oc_other"}),
            (True, {"chatType": "group"}),
            (True, {"senderOpenId": "ou_other"}),
            (True, {"senderType": "bot"}),
            (True, {"msgType": "post"}),
            (True, {"content": ORIGINAL + "再打开门。"}),
            (True, {"content": "请让快递员放在门口的置物凳上，然后把录像发给物业。"}),
            (True, {"content": "开启值守？"}),
        )
        for trusted, fields in cases:
            with self.subTest(trusted=trusted, fields=fields):
                response = self.probe.submit_message(self.message(**fields), trusted=trusted)
                self.assertFalse(response.get("reply", {}).get("card"))
                self.assertIsNone(self.probe.permissions.get(TASK_ID))
                self.assertFalse(self.probe.duty.active)
        self.write_state.assert_not_called()
        self.offer()
        self.assert_task()

    def test_task_expiration_rejects_prior_card(self):
        self.now = datetime(2026, 12, 23, 23, 59, 58, tzinfo=OWNER_TZ).timestamp()
        offer = self.offer()
        midnight = datetime(2026, 12, 24, tzinfo=OWNER_TZ).timestamp()
        self.assertEqual(self.assert_task().expires_at, midnight)
        self.now = midnight
        self.assertIsNone(self.probe.permissions.get(TASK_ID))
        self.assert_rejected(self.callback(offer, ACTION_START))

    def test_card_expires_while_task_is_still_authorized(self):
        offer = self.offer()
        self.now += CARD_TTL
        self.assert_rejected(self.callback(offer, ACTION_START))
        self.assert_task()

    def test_late_send_receipt_does_not_bind_the_replacement_card(self):
        first_reply = self.probe.submit_message(self.message(), trusted=True)
        prior = first_reply["reply"]["card"]
        new_reply = self.probe.submit_message(
            self.message(messageId="om_fixture_new_task", content=REPLACEMENT), trusted=True,
        )
        current = new_reply["reply"]["card"]
        stale_nonce = card_actions(prior)[ACTION_START]["nonce"]
        self.assertFalse(self.probe.bind_card("om_late_card", nonce=stale_nonce))
        self.assert_rejected(self.callback(current, ACTION_START, card_id="om_late_card"))
        current_nonce = card_actions(current)[ACTION_START]["nonce"]
        self.assertTrue(self.probe.bind_card("om_new_card", nonce=current_nonce))
        self.assertEqual(
            self.click(self.callback(current, ACTION_START, card_id="om_new_card"))["toast"]["type"],
            "success",
        )

    def test_superseded_task_card_cannot_start_replacement(self):
        prior = self.offer()
        current = self.offer(
            card_id="om_fixture_new_card", messageId="om_fixture_new_task", content=REPLACEMENT,
        )
        self.assert_task(REPLACEMENT, version=2)
        self.assert_rejected(self.callback(prior, ACTION_START))
        latest = self.callback(
            current, ACTION_START, card_id="om_fixture_new_card", event_id="evt_fixture_new_start",
        )
        self.assertEqual(self.click(latest)["toast"]["type"], "success")

    def test_changed_skill_version_invalidates_card(self):
        offer = self.offer()
        with self.probe.store.transaction() as db:
            db.execute("UPDATE skills SET version = ? WHERE name = ?", ("2", "delivery"))
        self.assert_rejected(self.callback(offer, ACTION_START))
        self.assert_task()

    def test_start_and_stop_failures_are_not_reported_as_success(self):
        offer = self.offer()
        start = self.callback(offer, ACTION_START)
        self.write_state.side_effect = OSError("synthetic control failure")
        failed_start = self.click(start)
        self.assertEqual(failed_start["toast"]["type"], "error")
        self.assertIn("状态未确认", json.dumps(failed_start["card"], ensure_ascii=False))
        self.assertFalse(self.probe.duty.active)
        self.assert_task()

        self.write_state.side_effect = None
        offer = self.offer(
            card_id="om_fixture_new_card", messageId="om_fixture_new_task", content=REPLACEMENT,
        )
        start = self.callback(
            offer, ACTION_START, card_id="om_fixture_new_card", event_id="evt_fixture_new_start",
        )
        started = self.click(start)
        self.assertTrue(self.probe.duty.active)
        self.write_state.side_effect = OSError("synthetic control failure")
        stop = self.callback(
            started["card"], ACTION_STOP,
            card_id="om_fixture_new_card", event_id="evt_fixture_stop",
        )
        failed_stop = self.click(stop)
        self.assertEqual(failed_stop["toast"]["type"], "error")
        self.assertIn("状态未确认", json.dumps(failed_stop["card"], ensure_ascii=False))
        self.assertTrue(self.probe.duty.active)

    def test_control_write_without_matching_readback_is_not_success(self):
        offer = self.offer()
        self.write_state.side_effect = lambda task, active: None
        failed = self.click(self.callback(offer, ACTION_START))
        self.assertEqual(failed["toast"]["type"], "error")
        self.assertFalse(self.probe.duty.active)

    def test_card_controls_delivery_console_and_stop_preserves_main_preview(self):
        streams = []
        sessions = []
        opened = Event()
        released = Event()

        def synthetic_stream(stop, publish, *, agent_camera, **_options):
            streams.append(agent_camera)
            count = 0
            while not stop.is_set():
                count += 1
                now = monotonic()
                publish(AccessUnit(now, AVC, True, count, count, .001, now, 30, 30))
                stop.wait(.01)

        @contextmanager
        def synthetic_session(camera, *, rule, hardware, **_options):
            sessions.append((camera, rule, hardware))
            opened.set()
            try:
                yield SimpleNamespace(status=lambda: {})
            finally:
                released.set()

        def model_unavailable(**_options):
            self.fail("The offline console must not call the model.")

        def rule_state():
            task = self.probe.permissions.get(TASK_ID)
            if task is None:
                return {"status": "waiting", "revision": 0, "rule": None}
            return {"status": "ready", "revision": task.version, "rule": task.text}

        console = DeliveryConsole(
            hardware=False, stream=synthetic_stream, session_factory=synthetic_session,
            realtime_factory=model_unavailable, rule_source=SimpleNamespace(snapshot=rule_state),
        )

        def wait_for(check):
            deadline = monotonic() + 2
            while monotonic() < deadline:
                if check():
                    return
                sleep(.01)
            self.fail("The delivery console did not reach the expected state.")

        class ConsoleDuty:
            def __init__(self):
                self.calls = []

            def set_state(self, task, active):
                self.calls.append((task.version, active))
                if active:
                    console.act("reception")
                    if not opened.wait(1):
                        raise RuntimeError("offline delivery session did not start")
                else:
                    console.act("stop_reception")
                    wait_for(lambda: console.snapshot()["delivery"]["state"] == "idle")

            def read_state(self, _task):
                state = console.snapshot()["delivery"]["state"]
                return {"idle": False, "running": True}.get(state)

        duty = ConsoleDuty()
        self.probe = self.enterContext(DeliveryProbe(
            OwnerBinding(OWNER, CHAT), APP, AUTHORIZATION.removeprefix("Bearer "),
            clock=lambda: self.now, duty=duty,
        ))
        self.addCleanup(lambda: wait_for(lambda: console.maintain(shutdown=True)))
        console.act("start")
        wait_for(lambda: console.snapshot()["camera"] == "live")
        offer = self.offer()
        self.assertEqual(console.snapshot()["delivery"]["state"], "idle")
        start = self.callback(offer, ACTION_START)
        started = self.click(start)
        self.assertEqual(started["toast"]["type"], "success")
        self.assertEqual(console.snapshot()["delivery"]["state"], "running")
        self.assertEqual(sessions, [(streams[0], ORIGINAL, False)])

        stop = self.callback(started["card"], ACTION_STOP, event_id="evt_fixture_stop")
        stopped = self.click(stop)
        self.assertEqual(stopped["toast"]["type"], "success")
        self.assertTrue(released.is_set())
        snapshot = console.snapshot()
        self.assertEqual(snapshot["delivery"]["state"], "idle")
        self.assertEqual(snapshot["delivery"]["end"], "stopped")
        wait_for(lambda: console.snapshot()["frame_id"] > snapshot["frame_id"])
        self.assertEqual(console.snapshot()["camera"], "live")
        self.assertEqual(len(streams), 1)

        for old_button in (start, stop):
            self.assertEqual(self.click(old_button)["toast"]["type"], "warning")
        self.assertEqual(duty.calls, [(1, True), (1, False)])
        self.assert_task()


if __name__ == "__main__":
    unittest.main()
