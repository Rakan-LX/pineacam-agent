"""Connect the paired Feishu card, live console, and pickup completion offline."""

from contextlib import ExitStack
import json
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

from native.video.maix_avc import AccessUnit
from tests import live_delivery
from tests.test_delivery_botmux_live import SyntheticSession
from tests.test_delivery_cards_live import (
    APP, CARD_MESSAGE, CHAT, MESSAGE, OWNER, START, STOP, TOKEN, OfflineCase, buttons, callback,
)
from tests.test_delivery_live import AVC
from tests.test_delivery_owner_intent import CONTEXT, PICKUP, PICKUP_CODE, SUFFIX, pickup_decision
from tools.delivery_cards import DeliveryCards


class PickupSessionFixture(SyntheticSession):
    def __init__(self, **options):
        super().__init__(microphone=True)
        self.options = options
        self.outcome = {}

    def status(self):
        return {**super().status(), **self.outcome}

    def resolve(self, end, placement):
        at = monotonic()
        self.options["on_dialogue"](at - 1)
        self.options["on_confirmed"](at)
        self.outcome = {"end": end, "placement": placement}
        self.options["stop"].set()


class BotmuxPickupIntegrationTest(OfflineCase):
    def wait_for(self, predicate):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            result = predicate()
            if result:
                return result
            sleep(.01)
        self.fail("The synthetic BotMux pickup did not reach the expected state")

    def preview(self, stop, publish, **_options):
        frame = 0
        while not stop.is_set():
            frame += 1
            at = monotonic()
            publish(AccessUnit(at, AVC, True, frame, frame, .001, at, 30, 30))
            stop.wait(.02)

    def test_pickup_card_starts_one_reception_and_reports_only_after_video_settles(self):
        for end, placement, expected in (
            ("completed", "taken", "已核实快递被取走"),
            ("pickup_alert", "unauthorized_take", "现场未通过手机尾号核验或未完成取件授权"),
            ("pickup_alert", "pickup_unconfirmed", "未能核实包裹是否已被取走"),
        ):
            with self.subTest(placement=placement), ExitStack() as resources:
                self.exercise_pickup(resources, end, placement, expected)

    def exercise_pickup(self, resources, end, placement, expected):
        folder = Path(resources.enter_context(TemporaryDirectory()))
        pair = folder / "pair.json"
        pair.write_text(json.dumps({"open_id": OWNER, "chat_id": CHAT, "app_id": APP}), encoding="utf-8")
        callback_token, owner_token = folder / "callback.token", folder / "owner.token"
        tokens = {callback_token: TOKEN, owner_token: "fixture-runner-token"}
        resources.enter_context(patch.multiple(
            live_delivery, CARD_BINDING=pair, CARD_STORE=folder / "delivery.sqlite",
            OWNER_TOKEN=owner_token, CALLBACK_TOKEN=callback_token,
        ))
        resources.enter_context(patch("tools.delivery_runner._read_token", side_effect=tokens.__getitem__))
        resources.enter_context(patch("tools.delivery_card_server.DeliveryCardServer"))

        notices, card_updates = Queue(), Queue()
        transport_class = resources.enter_context(patch("tools.delivery_card_transport.FeishuCardTransport"))
        transport = transport_class.return_value
        transport.update_card.side_effect = lambda message, card: card_updates.put((message, card)) or True

        def notice(message, run_id, text, *, authorize):
            notices.put((message, run_id, text, authorize()))
            return True

        transport.send_duty_end.side_effect = notice
        setup_updater = DeliveryCards.set_card_updater

        def fast_updater(cards, update, *, notify, **_options):
            return setup_updater(cards, update, notify=notify, interval=.01, timeout=2,
                                 settle_delay=0, monitor_interval=.01)

        resources.enter_context(patch.object(DeliveryCards, "set_card_updater", fast_updater))
        model = Mock(side_effect=pickup_decision)
        model_factory = resources.enter_context(patch("tools.delivery_intent.make_intent_model", return_value=model))

        video_busy, video_sent = Event(), Event()
        push_factory = resources.enter_context(patch("core.delivery_push.DeliveryPush", autospec=True))
        push = push_factory.return_value
        push.on_audio = Mock()
        push.start.return_value = True

        def mark_end(_at):
            video_busy.set()
            return True

        push.confirm.side_effect = mark_end
        push.busy.side_effect = lambda: video_busy.is_set() and not video_sent.is_set()
        def video_status():
            if video_sent.is_set():
                return "sent"
            return "sending" if video_busy.is_set() else "buffering"

        push.status.side_effect = video_status
        resources.callback(video_sent.set)
        clip = Mock()
        clip.duration_seconds.return_value = 0.0

        sessions = Queue()

        def session_factory(_camera, **options):
            session = PickupSessionFixture(**options)
            sessions.put(session)
            return session

        session_factory = Mock(side_effect=session_factory)
        local_ready = Event()
        warmup = Mock(side_effect=local_ready.set)
        realtime_factory = Mock()
        inbox = live_delivery.BotmuxInbox(key_file=folder / "synthetic-model-key")
        console = live_delivery.DeliveryConsole(
            realtime_factory=realtime_factory, session_factory=session_factory, stream=self.preview, hardware=False,
            rule_source=inbox, push_video=True, clip_factory=lambda: clip, keep_inbox_open=True,
            until_event=True, pickup_warmup=warmup,
        )
        inbox.open(resources, console)

        def shutdown():
            video_sent.set()
            self.wait_for(lambda: console.maintain(shutdown=True))

        resources.callback(shutdown)
        cards = inbox._cards
        model_factory.assert_not_called()
        owner_message = {
            "larkAppId": APP, "chatId": CHAT, "chatType": "p2p", "senderOpenId": OWNER,
            "senderType": "user", "msgType": "text", "messageId": MESSAGE,
            "ts": cards._clock(), "content": PICKUP,
        }
        response = cards.submit_message(owner_message, trusted=True)
        model_factory.assert_called_once_with(folder / "synthetic-model-key")
        model.assert_called_once()
        card = response["reply"]["card"]
        self.assertTrue(cards.bind_card(CARD_MESSAGE, nonce=buttons(card)[START]["nonce"]))
        snapshot = inbox.snapshot()
        revision = snapshot["revision"]
        grant = inbox.pickup_grant(revision)
        self.assertTrue(grant.available)
        self.assertEqual(console.snapshot()["camera"], "paused")
        self.assertEqual(console.snapshot()["delivery"]["kind"], "pickup")
        self.assertTrue(local_ready.wait(3))
        warmup.assert_called_once_with()
        realtime_factory.assert_not_called()
        clip.offer.assert_not_called()
        session_factory.assert_not_called()

        packet = callback(card, START)
        started = cards.handle_card(packet, authorization=f"Bearer {TOKEN}")
        self.assertIn(started["ack"]["toast"]["type"], {"info", "success"})
        session = sessions.get(timeout=3)
        self.assertIs(session.options["pickup_grant"], grant)
        self.assertIs(session.options["realtime_factory"], realtime_factory)
        self.assertNotIn("digit_audio", session.options)
        self.assertNotIn("prompt_audio", session.options)
        self.assertIsNone(session.options["duration"])
        self.assertEqual(session.options["expires_at"], snapshot["expires_at"])
        self.assertIn(CONTEXT, session.options["rule"])
        self.assertEqual(push_factory.call_args.args, (inbox, revision, clip))
        self.assertIs(push_factory.call_args.kwargs["pickup"], True)
        self.assertIs(session.options["on_audio"], push.on_audio)
        self.assertIs(session.options["video_preroll_ready"], clip.has_preroll)
        self.wait_for(lambda: console.snapshot()["delivery"].get("active") is True)
        startup = dict.fromkeys(("local_ready", "connect_start", "model_connected", "preroll_ready",
                                 "first_unit", "arrived", "first_prompt_submitted"), 1200)
        session.outcome = {"pickup_stage": "verified", "model_connected": True, "visits": 1,
                           "pickup_startup_ms": startup}
        self.wait_for(lambda: console.snapshot()["delivery"].get("pickup_startup_ms") == startup)
        while True:
            detailed_message, detailed_card = card_updates.get(timeout=3)
            if "尾号已核验，取件接待中" in json.dumps(detailed_card, ensure_ascii=False):
                break
        self.assertEqual(detailed_message, CARD_MESSAGE)
        self.assertEqual(buttons(detailed_card), buttons(started["ack"]["card"]))
        push.confirm.assert_not_called()
        if placement == "taken":
            self.assertEqual(grant.verify(SUFFIX), PICKUP_CODE)
        session.resolve(end, placement)
        self.wait_for(lambda: console.snapshot()["delivery"].get("end") == end)
        while True:
            sending_message, sending_card = card_updates.get(timeout=3)
            sending_text = json.dumps(sending_card, ensure_ascii=False)
            if "飞书回传 · 发送中" in sending_text:
                break
        self.assertEqual(sending_message, CARD_MESSAGE)
        self.assertEqual(buttons(sending_card), buttons(detailed_card))
        self.assertNotIn("值守结束", sending_text)
        with self.assertRaises(Empty):
            notices.get(timeout=.05)
        push.start.assert_called_once()
        push.confirm.assert_called_once()
        push.finish.assert_called_once()

        video_sent.set()
        message_id, run_id, text, authorized = notices.get(timeout=3)
        self.assertEqual(message_id, CARD_MESSAGE)
        self.assertTrue(run_id)
        self.assertTrue(authorized)
        self.assertIn(expected, text)
        self.assertIn("视频已回传", text)
        while True:
            patched_message, updated_card = card_updates.get(timeout=3)
            if STOP not in buttons(updated_card):
                break
        self.assertEqual(patched_message, CARD_MESSAGE)
        self.assertNotIn(START, buttons(updated_card))
        self.assertIsNone(inbox.pickup_grant(revision))
        self.assertFalse(grant.available)
        reused = cards.handle_card(packet, authorization=f"Bearer {TOKEN}")
        self.assertNotIn(reused["ack"]["toast"]["type"], {"success", "info"})
        replayed = cards.submit_message(owner_message, trusted=True)
        self.assertNotIn("card", replayed.get("reply", {}))
        self.assertEqual(inbox.snapshot()["revision"], revision)
        self.assertIsNone(inbox.pickup_grant(revision))
        model.assert_called_once()
        warmup.assert_called_once_with()
        with self.assertRaises(Empty):
            notices.get(timeout=.1)
        session_factory.assert_called_once()
        public = json.dumps((response, started, detailed_card, sending_card, updated_card,
                             console.snapshot(), text), ensure_ascii=False)
        for secret in (SUFFIX, PICKUP_CODE, "零一二三", OWNER, CHAT):
            self.assertNotIn(secret, public)
