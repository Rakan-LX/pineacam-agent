"""Offline regressions for authorized continuous delivery duty."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from queue import Empty, Queue
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep, time
import unittest
from unittest.mock import Mock, patch

from core.delivery_session import DeliverySession
from core.permissions import OwnerBinding, Task
from native.camera.agent import AgentCamera
from native.camera.jpeg import encode
from native.video.maix_avc import AccessUnit, JpegFrame
from tests import live_delivery
from tests.live_console import IDLE_SECONDS
from tests.test_delivery_botmux_live import SyntheticSession
from tests.test_delivery_cards_live import (
    APP, CARD_MESSAGE, CHAT, MESSAGE, OWNER, RULE, START, TOKEN, buttons, callback, intent_response,
)
from tests.test_delivery_live import AVC, PROOF, SAMPLES, ScriptedSocket
from tools.delivery_card_transport import FeishuCardTransport
from tools.delivery_cards import DeliveryCards
from tools.omni import OmniSession


class ContinuousDutyTest(unittest.TestCase):
    def eventually(self, predicate):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            if predicate():
                return
            sleep(.01)
        self.fail("Synthetic delivery duty did not reach the expected state")

    def test_local_panel_is_independent_of_browser_and_cannot_restart_after_pause(self):
        source = Mock()
        source.snapshot.return_value = {"rule": None, "revision": 0, "status": "waiting"}
        starts = []
        def preview(stop, publish, **kwargs):
            starts.append(1)
            while not stop.is_set():
                now = monotonic()
                publish(AccessUnit(now, AVC, True, 1, 1, .001, now, 30, 30))
                stop.wait(.02)

        factory = Mock()
        ui = live_delivery.DeliveryConsole(
            realtime_factory=factory, rule_source=source, stream=preview,
            hardware=False, keep_inbox_open=True, until_event=True,
        )
        self.addCleanup(lambda: self.eventually(lambda: ui.maintain(shutdown=True)))
        browser = ui.last_heartbeat
        ui.act("panel_open")
        self.eventually(lambda: ui.snapshot()["camera"] == "live")
        ui.act("panel_tick")
        self.assertEqual(ui.last_heartbeat, browser)
        ui.act("panel_close")
        self.eventually(lambda: ui.snapshot()["camera"] == "paused")
        ui.act("panel_open")
        self.eventually(lambda: ui.snapshot()["camera"] == "live")
        with patch.object(live_delivery, "monotonic", return_value=monotonic() + 4):
            ui.maintain()
        self.eventually(lambda: ui.snapshot()["camera"] == "paused")
        ui.act("panel_open")
        self.eventually(lambda: ui.snapshot()["camera"] == "live")
        ui.act("pause")
        with self.assertRaises(live_delivery.Rejected):
            ui.act("panel_tick")
        self.eventually(lambda: ui.snapshot()["camera"] == "paused")
        self.assertEqual(len(starts), 3)
        factory.assert_not_called()

    def test_console_keeps_duty_and_preview_past_browser_idle_until_task_deadline(self):
        expires_at = time() + 600
        task = Task("delivery", 1, "delivery", RULE, frozenset(), expires_at, "oc_fixture")
        source = Mock()
        source.snapshot.return_value = {
            "rule": RULE, "revision": task.version, "status": "ready", "expires_at": expires_at,
        }
        session = SyntheticSession(microphone=True)
        factory = Mock(return_value=session)

        def preview(stop, publish, **_options):
            frame = 0
            while not stop.is_set():
                frame += 1
                at = monotonic()
                publish(AccessUnit(at, AVC, True, frame, frame, .001, at, 30, 30))
                stop.wait(.02)

        console = live_delivery.DeliveryConsole(
            realtime_factory=Mock(), session_factory=factory, rule_source=source, stream=preview,
            hardware=False, keep_inbox_open=True, until_event=True,
        )
        self.addCleanup(lambda: self.eventually(lambda: console.maintain(shutdown=True)))
        self.assertEqual(console.snapshot()["camera"], "paused")
        console.act("reception", task=task)
        self.eventually(lambda: console.reception_state(task) is True)
        self.eventually(lambda: console.snapshot()["camera"] == "live")
        options = factory.call_args.kwargs
        self.assertIsNone(options["duration"])
        self.assertEqual(options["expires_at"], expires_at)
        captured = console.snapshot()["frame_id"]
        console.act("panel_open")
        console.act("panel_close")
        self.assertIs(console.reception_state(task), True)
        with console.lock:
            console.last_heartbeat = monotonic() - IDLE_SECONDS - 181
        with patch.object(live_delivery, "monotonic", side_effect=lambda: monotonic() + 181):
            self.assertFalse(console.maintain())
            self.assertIs(console.reception_state(task), True)
            self.eventually(lambda: console.snapshot()["frame_id"] > captured)

        source.snapshot.return_value = {
            "rule": None, "revision": task.version, "status": "expired", "expires_at": expires_at,
        }
        self.eventually(lambda: console.snapshot()["delivery"]["state"] == "idle")
        self.assertEqual(console.snapshot()["delivery"]["end"], "time_limit")
        self.assertTrue(session.closed.is_set())

    def test_session_honors_task_expiry_beyond_three_minutes(self):
        now = [1000.]
        wall_start = datetime(2026, 12, 23, 23, 55, tzinfo=timezone(timedelta(hours=8))).timestamp()
        entered = Event()
        camera = AgentCamera(clock=lambda: now[0])
        self.addCleanup(camera.close)
        session = DeliverySession(
            camera, rule=RULE, realtime_factory=Mock(), hardware=False, duration=None,
            expires_at=wall_start + 300, clock=lambda: now[0], wall_clock=lambda: wall_start,
        )

        def wait_for_deadline(*_args):
            entered.set()
            while not session.is_set():
                sleep(.01)

        with patch.object(session, "_exchange", side_effect=wait_for_deadline), session:
            self.assertTrue(entered.wait(2))
            now[0] += 181
            self.assertFalse(session.is_set())
            now[0] += 118
            self.assertFalse(session.is_set())
            now[0] += 1
            self.eventually(lambda: session.status()["end"] == "time_limit")
        self.assertTrue(session.status()["expired"])

    def test_verified_placement_keeps_local_postroll_after_model_disconnect(self):
        now = [1000.]
        wall_start = datetime(2026, 12, 23, 12, tzinfo=timezone.utc).timestamp()
        wire = ScriptedSocket()
        camera = AgentCamera(clock=lambda: now[0])
        self.addCleanup(camera.close)
        picture = encode(bytes((80, 40, 20)) * (640 * 360), 640, 360)
        dialogue, confirmed, recorded = Queue(), Queue(), Queue()
        stop = Event()

        def expected_message(kind):
            message = wire.sent.get(timeout=3)
            self.assertEqual(message["type"], kind)
            return message

        def report(index, event, **arguments):
            wire.report(index, f"{event}-{index}", event, **arguments)
            self.assertEqual(json.loads(expected_message("input.tool_result")["content"]), {"accepted": True})

        with (
            patch("core.delivery_session._CLIP_PREROLL", 0),
            camera.subscription() as publish,
            DeliverySession(
                camera, rule=RULE, realtime_factory=OmniSession(ws_connect=wire.connect).connect,
                hardware=False, stop=stop, duration=None, expires_at=wall_start + 300,
                clock=lambda: now[0], wall_clock=lambda: wall_start, on_dialogue=dialogue.put,
                on_confirmed=confirmed.put, on_audio=lambda at, _pcm: recorded.put(at),
            ) as session,
        ):
            expected_message("session.init")
            self.eventually(lambda: session.status()["active"] and session.status()["microphone"])
            now[0] += .1
            publish(JpegFrame(now[0], 1, 640, 360, picture))
            for _ in range(2):
                observed = Event()
                wire.incoming.put(observed)
                self.assertTrue(observed.wait(3))

            def start_unit(index):
                now[0] += 1
                at = now[0]
                publish(JpegFrame(at, index, 640, 360, picture))
                for number in range(50):
                    session._microphone.publish(SAMPLES, at=at - (49 - number) * .02)
                input_id = expected_message("input.append")["input"]["input_id"]
                wire.event("response.unit.started", input_id=input_id, unit_index=index)
                return input_id, at

            def commit(index, input_id):
                wire.event("response.unit.committed", input_id=input_id, unit_index=index)
                self.eventually(lambda: session.status()["observations"] == index - 1)

            input_id, heard_at = start_unit(2)
            report(2, "arrived")
            report(2, "heard")
            commit(2, input_id)

            input_id, _ = start_unit(3)
            report(3, "placement_update", progress="at_target", **{**PROOF, "comparison_visible": False})
            self.assertTrue(confirmed.empty())
            self.assertIsNone(session.status()["placement"])
            commit(3, input_id)

            _input_id, verified_at = start_unit(4)
            report(4, "placement_update", progress="at_target", **PROOF)
            self.assertEqual(session.status()["placement"], "confirmed")
            self.assertFalse(session.status()["departed"])
            self.assertFalse(stop.is_set())
            wire.event("error", message="synthetic disconnect during tail")
            self.eventually(wire.closed.is_set)

            now[0] = verified_at + 4.99
            session._microphone.publish(SAMPLES, at=now[0])
            while recorded.get(timeout=2) < now[0]:
                pass
            self.assertTrue(session.status()["microphone"])
            self.assertFalse(stop.is_set())

            with patch.object(session, "_wait_retry", wraps=session._wait_retry) as wait:
                now[0] = verified_at + 5.15
                self.eventually(lambda: wait.called)
                wait.assert_called_once_with(3.0)
                self.assertTrue(session.status()["microphone"])
                self.assertFalse(stop.is_set())
                now[0] += 3.1
                self.eventually(stop.is_set)

        self.assertEqual(dialogue.get_nowait(), heard_at)
        self.assertEqual(confirmed.get_nowait(), verified_at)
        self.assertEqual(session.status()["placement"], "confirmed")
        self.assertFalse(session.status()["departed"])
        self.assertEqual(session.status()["end"], "completed")
        self.assertFalse(session.status()["microphone"])
        self.assertTrue(confirmed.empty())


class ContinuousDutyNotificationTest(unittest.TestCase):
    UPDATED = "今天请让快递员把快递放在门口桌上，放好后核实。"

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.binding = OwnerBinding(OWNER, CHAT)
        self.now = datetime(2026, 12, 23, 12, tzinfo=timezone.utc).timestamp()
        self.duty = Mock()
        self.duty.read_state.return_value = False
        self.duty.read_outcome.return_value = None
        self.cards = self.enterContext(DeliveryCards(
            self.binding, APP, TOKEN, duty=self.duty, store_path=self.folder / "tasks.sqlite",
            clock=lambda: self.now, intent_model=self.intent_model,
        ))

    def intent_model(self, _prompt, data):
        return intent_response("dropoff" if data["text"] in (RULE, self.UPDATED) else "unsupported")

    def offer(self, *, message_id=MESSAGE, receipt=CARD_MESSAGE, text=RULE):
        message = {
            "larkAppId": APP, "chatId": CHAT, "chatType": "p2p", "senderOpenId": OWNER,
            "senderType": "user", "msgType": "text", "messageId": message_id, "ts": self.now, "content": text,
        }
        card = self.cards.submit_message(message, trusted=True)["reply"]["card"]
        self.assertTrue(self.cards.bind_card(receipt, nonce=buttons(card)[START]["nonce"]))
        return card

    def test_completion_before_first_active_readback_updates_and_notifies_once(self):
        notifications, patches = Queue(), Queue()
        self.duty.set_state.return_value = "starting"

        def notify(message_id, run_id, text, *, authorize):
            notifications.put((message_id, run_id, text, authorize()))
            return True

        self.cards.set_card_updater(lambda *args: patches.put(args), notify=notify,
                                    interval=.01, timeout=1, settle_delay=0, monitor_interval=.01)
        card = self.offer()
        response = self.cards.handle_card(callback(card, START), authorization=f"Bearer {TOKEN}")
        self.assertEqual(response["ack"]["toast"]["type"], "info")

        self.duty.read_outcome.return_value = {
            "run_id": "duty-fixture-1", "end": "completed", "placement": "confirmed", "push_status": "unknown",
        }
        message_id, finished = patches.get(timeout=2)
        self.assertEqual(message_id, CARD_MESSAGE)
        self.assertEqual(set(buttons(finished)), {START})
        self.assertIn("值守结束", json.dumps(finished, ensure_ascii=False))
        message_id, run_id, text, authorized = notifications.get(timeout=2)
        self.assertEqual((message_id, run_id, authorized), (CARD_MESSAGE, "duty-fixture-1", True))
        self.assertIn("快递已核实放在指定位置", text)
        self.assertIn("视频是否送达尚未确认", text)
        with self.assertRaises(Empty):
            notifications.get(timeout=.1)

    def test_replaced_task_invalidates_queued_completion_authorization(self):
        entered, release = Event(), Event()
        authorization = Queue()

        def notify(_message_id, _run_id, _text, *, authorize):
            entered.set()
            if release.wait(2):
                authorization.put(authorize())
            return False

        self.cards.set_card_updater(lambda *_args: True, notify=notify,
                                    interval=.01, timeout=1, settle_delay=0, monitor_interval=.01)
        self.offer()
        revision = self.cards.snapshot()["revision"]
        self.duty.read_outcome.side_effect = lambda task: {
            "run_id": "duty-fixture-2", "end": "completed", "placement": "confirmed", "push_status": "failed",
        } if task.version == revision else None
        try:
            self.assertTrue(entered.wait(2))
            self.now += 1
            self.offer(message_id="om_owner_updated", receipt="om_card_updated",
                       text=self.UPDATED)
        finally:
            release.set()
        self.assertIs(authorization.get(timeout=2), False)

    def test_completion_message_uses_original_pairing_and_same_uuid_on_retry(self):
        profile = self.folder / ".lark-cli"
        profile.mkdir()
        (profile / "config.json").write_text(json.dumps({"apps": [{"appId": APP}]}), encoding="utf-8")

        def receipt(message_id):
            payload = {"ok": True, "data": {"message_id": message_id, "chat_id": CHAT}}
            return CompletedProcess([], 0, stdout=json.dumps(payload).encode(), stderr=b"")

        run = Mock(return_value=receipt(CARD_MESSAGE))
        transport = FeishuCardTransport(self.binding, APP, run=run, profile_home=self.folder)
        text = "值守结束，快递已核实放在指定位置。"
        self.assertFalse(transport.send_duty_end(CARD_MESSAGE, "fixture-3", text, authorize=lambda: True))
        run.assert_not_called()
        self.assertEqual(transport.send_card({"schema": "2.0"}, MESSAGE), CARD_MESSAGE)
        run.reset_mock()
        run.return_value = receipt("om_completion_fixture")
        self.assertFalse(transport.send_duty_end(CARD_MESSAGE, "fixture-3", text, authorize=lambda: False))
        self.assertFalse(transport.send_duty_end("om_other_card", "fixture-3", text, authorize=lambda: True))
        run.assert_not_called()

        for _ in range(2):
            self.assertTrue(transport.send_duty_end(CARD_MESSAGE, "fixture-3", text, authorize=lambda: True))
        first, repeat = [json.loads(item.kwargs["input"]) for item in run.call_args_list]
        self.assertEqual(first["uuid"], repeat["uuid"])
        self.assertEqual(first["receive_id"], OWNER)
        self.assertEqual(first["msg_type"], "text")
        self.assertEqual(json.loads(first["content"]), {"text": text})
