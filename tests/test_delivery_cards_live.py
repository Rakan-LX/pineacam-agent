"""Offline acceptance of the notification bot's card transport and relay."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from queue import Empty, Queue
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from uuid import UUID
import unittest
from unittest.mock import Mock, patch

from core.permissions import OwnerBinding
from tools.delivery_botmux_plugin import make_plugin
from tools.delivery_card_transport import FeishuCardTransport
from tools.delivery_cards import DeliveryCards


APP = "cli_notice_fixture"
OTHER_APP = "cli_development_fixture"
CHAT = "oc_private_fixture"
OWNER = "ou_paired_fixture"
MESSAGE = "om_owner_fixture"
CARD_MESSAGE = "om_card_fixture"
TOKEN = "fixture-only-host-token"
RULE = "今天有快递送来，请让快递员放在门口的置物凳上，放置后核实位置。"
UPDATE = "今天请让快递员把快递放在门口的桌子上，放好后核实位置。"
TIMEZONE = timezone(timedelta(hours=8))
START = "delivery.start"
STANDBY = "delivery.standby"
STOP = "delivery.stop"


def intent_response(intent, *, suffix=None, code=None, context=None):
    return {
        "intent": intent, "phone_suffix_ref": suffix,
        "pickup_code_ref": code, "pickup_context": context,
    }


def card_intent_fixture(_prompt, data):
    intent = {
        RULE: "dropoff",
        UPDATE: "dropoff",
        "开启值守": "start",
    }.get(data["text"], "unsupported")
    return intent_response(intent)


def buttons(card):
    return {
        element["behaviors"][0]["value"]["action"]: element["behaviors"][0]["value"]
        for element in card["body"]["elements"]
        if element["tag"] == "button"
    }


def callback(card, choice, **fields):
    return {
        "schemaVersion": 1,
        "eventId": None,
        "larkAppId": APP,
        "operator": {"open_id": OWNER},
        "context": {"open_chat_id": CHAT, "open_message_id": CARD_MESSAGE},
        "actionName": choice,
        "action": {
            "name": None, "value": dict(buttons(card)[choice]), "option": None, "formValue": {},
        },
        "privileges": {"canTalk": True, "canOperate": True},
        **fields,
    }


class OfflineCase(unittest.TestCase):
    def setUp(self):
        for name in (
            "socket.socket.connect",
            "socket.socket.connect_ex",
            "socket.socket.bind",
            "socket.create_connection",
            "socket.getaddrinfo",
            "subprocess.Popen",
            "os.system",
        ):
            blocked = self.enterContext(patch(name, side_effect=AssertionError(name)))
            self.addCleanup(blocked.assert_not_called)


class DeliveryPluginTest(OfflineCase):
    def setUp(self):
        super().setUp()
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.python = "/opt/notification runtime/bin/python3"
        self.relay = "/opt/pineacam-door/tools/delivery_cards.py"
        self.port = 18765

    def test_plugin_installs_into_empty_directory_and_registers_only_three_actions(self):
        dest = self.folder / "empty-plugin"
        dest.mkdir()
        result = make_plugin(dest, self.python, self.relay, self.port)
        self.assertEqual(result, dest)
        package = json.loads((dest / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package["type"], "module")
        self.assertEqual(package["botmux"]["id"], "delivery-guard")
        self.assertEqual(package["botmux"]["service"]["mode"], "manual")
        actions = json.loads((dest / "dist/card-actions/index.json").read_text(encoding="utf-8"))
        self.assertEqual(actions, {
            "schemaVersion": 1,
            "endpoint": "/botmux/card-actions/v1",
            "actions": ["delivery.start", "delivery.standby", "delivery.stop"],
        })
        source = (dest / "dist/service/index.js").read_text(encoding="utf-8")
        self.assertTrue(source.startswith("export default "))
        service = json.loads(source.removeprefix("export default "))
        self.assertEqual(service["port"], self.port)
        self.assertEqual(service["pm2"]["script"], self.python)
        self.assertEqual(service["pm2"]["args"], ["-E", "-s", "-B", self.relay])
        self.assertIs(service["pm2"]["autorestart"], False)
        self.assertFalse(list(dest.rglob("*.py")))

    def test_nonempty_destination_is_not_overwritten(self):
        dest = self.folder / "existing-plugin"
        dest.mkdir()
        sentinel = dest / "package.json"
        sentinel.write_text("prior package", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            make_plugin(dest, self.python, self.relay, self.port)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "prior package")
        self.assertEqual(list(dest.iterdir()), [sentinel])

    def test_relative_executable_or_relay_path_and_invalid_port_are_rejected(self):
        dest = self.folder / "must-not-exist"
        for python, relay, port in (
            ("python3", self.relay, self.port),
            ("/opt/../bin/python3", self.relay, self.port),
            ("C:/Python3/python.exe", self.relay, self.port),
            (self.python, "tools/delivery_cards.py", self.port),
            (self.python, self.relay, 0),
            (self.python, self.relay, True),
        ):
            with self.subTest(python=python, relay=relay, port=port):
                with self.assertRaises(ValueError):
                    make_plugin(dest, python, relay, port)
                self.assertFalse(dest.exists())


class DeliveryCardsTest(OfflineCase):
    def setUp(self):
        super().setUp()
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.db_path = self.folder / "fixture.sqlite"
        self.now = datetime(2026, 12, 23, 12, tzinfo=TIMEZONE).timestamp()
        self.binding = OwnerBinding(OWNER, CHAT)
        self.active = False
        self.duty = Mock()
        self.duty.set_state.side_effect = self.change_duty
        self.duty.read_state.side_effect = lambda _task: self.active

    def change_duty(self, _task, active):
        self.active = active

    def cards(self, *, binding=None, app_id=APP):
        return DeliveryCards(
            binding or self.binding, app_id, TOKEN, clock=lambda: self.now,
            duty=self.duty, store_path=self.db_path, intent_model=card_intent_fixture,
        )

    def verified_message(self, **fields):
        return {
            "larkAppId": APP, "chatId": CHAT, "chatType": "p2p",
            "senderOpenId": OWNER, "senderType": "user", "msgType": "text",
            "messageId": MESSAGE, "ts": self.now, "content": RULE,
            **fields,
        }

    def offer(self, cards, *, bound=True, receipt=CARD_MESSAGE, **fields):
        reply = cards.submit_message(self.verified_message(**fields), trusted=True)
        self.assertEqual(reply["schemaVersion"], 1)
        card = reply["reply"]["card"]
        self.assertEqual(card["schema"], "2.0")
        if bound:
            value = next(iter(buttons(card).values()))
            self.assertTrue(cards.bind_card(receipt, nonce=value["nonce"]))
        return card

    def click(self, cards, packet, *, authorization=f"Bearer {TOKEN}"):
        reply = cards.handle_card(packet, authorization=authorization)
        self.assertEqual(reply["schemaVersion"], 1)
        self.assertNotIn("reply", reply)
        ack = reply["ack"]
        self.assertIn(ack["toast"]["type"], {"success", "info", "warning", "error"})
        self.assertTrue(ack["toast"]["content"].strip())
        return ack

    def click_after_patch(self, cards, packet):
        deadline = monotonic() + 1
        while monotonic() < deadline:
            ack = self.click(cards, packet)
            if "卡片状态正在更新" not in ack["toast"]["content"]:
                return ack
            sleep(.01)
        self.fail("card patch did not settle")

    def test_card_choices_drive_controller_after_binding_and_preserve_task(self):
        with self.cards() as cards:
            offer = self.offer(cards, bound=False)
            self.assertEqual(set(buttons(offer)), {START, STANDBY})
            self.assertEqual(cards.snapshot()["rule"], RULE)
            self.assertEqual(cards.snapshot()["status"], "ready")
            self.assertIsNone(cards.snapshot()["command"])
            self.assertEqual(cards.paired_owner(cards.snapshot()["revision"]), (self.binding, APP))
            self.assertEqual(self.click(cards, callback(offer, START))["toast"]["type"], "warning")
            self.duty.set_state.assert_not_called()
            self.assertTrue(cards.bind_card(CARD_MESSAGE, nonce=buttons(offer)[START]["nonce"]))

            standby = self.click(cards, callback(offer, STANDBY))
            self.assertIn(standby["toast"]["type"], {"success", "info"})
            self.assertFalse(self.active)
            self.duty.set_state.assert_not_called()
            self.assertEqual(self.click(cards, callback(offer, START))["toast"]["type"], "warning")

            start = callback(standby["card"], START)
            started = self.click(cards, start)
            self.assertEqual(started["toast"]["type"], "success")
            self.assertTrue(self.active)
            self.assertEqual(set(buttons(started["card"])), {STOP})
            stop = callback(started["card"], STOP)
            stopped = self.click(cards, stop)
            self.assertEqual(stopped["toast"]["type"], "success")
            self.assertFalse(self.active)
            for already_used in (start, stop):
                self.assertEqual(self.click(cards, already_used)["toast"]["type"], "warning")
            self.assertEqual(
                [(args[0].text, args[1]) for args, _ in self.duty.set_state.call_args_list],
                [(RULE, True), (RULE, False)],
            )

    def test_task_and_pairing_persist_but_old_card_does_not_survive_restart(self):
        with self.cards() as cards:
            first = self.offer(cards)
            revision = cards.snapshot()["revision"]
        with self.assertRaises(ValueError):
            self.cards(app_id=OTHER_APP)
        with self.assertRaises(ValueError):
            self.cards(binding=OwnerBinding("ou_other", CHAT))
        with self.cards() as restarted:
            self.assertEqual(restarted.snapshot()["rule"], RULE)
            self.assertEqual(restarted.snapshot()["revision"], revision)
            self.assertEqual(restarted.paired_owner(revision), (self.binding, APP))
            self.assertEqual(self.click(restarted, callback(first, START))["toast"]["type"], "warning")
            duplicated = restarted.submit_message(self.verified_message(), trusted=True)
            self.assertNotIn("card", duplicated.get("reply", {}))
            self.assertEqual(restarted.snapshot()["revision"], revision)
        self.duty.set_state.assert_not_called()

    def test_new_rule_and_midnight_invalidate_old_card_and_recipient(self):
        self.now = datetime(2026, 12, 23, 23, 59, 57, tzinfo=TIMEZONE).timestamp()
        with self.cards() as cards:
            first = self.offer(cards)
            prior = cards.snapshot()["revision"]
            self.now += 1
            second = self.offer(cards, messageId="om_update_fixture", content=UPDATE)
            self.assertEqual(cards.snapshot()["rule"], UPDATE)
            self.assertGreater(cards.snapshot()["revision"], prior)
            self.assertIsNone(cards.paired_owner(prior))
            self.assertEqual(self.click(cards, callback(first, START))["toast"]["type"], "warning")

            self.now = datetime(2026, 12, 24, tzinfo=TIMEZONE).timestamp()
            self.assertEqual(cards.snapshot()["status"], "expired")
            self.assertIsNone(cards.snapshot()["rule"])
            self.assertIsNone(cards.paired_owner(cards.snapshot()["revision"]))
            self.assertEqual(self.click(cards, callback(second, START))["toast"]["type"], "warning")
        self.duty.set_state.assert_not_called()

    def test_unsupported_or_untrusted_message_does_not_mint_card_or_task(self):
        with self.cards() as cards:
            cases = (
                (False, self.verified_message()),
                (True, self.verified_message(larkAppId=OTHER_APP)),
                (True, self.verified_message(chatId="oc_other")),
                (True, self.verified_message(senderOpenId="ou_other")),
                (True, self.verified_message(content=RULE + "再打开门。")),
                (True, self.verified_message(content="开启值守")),
            )
            for index, (trusted, message) in enumerate(cases):
                with self.subTest(case=index):
                    reply = cards.submit_message(message, trusted=trusted)
                    self.assertNotIn("card", reply.get("reply", {}))
                    self.assertIsNone(cards.snapshot()["rule"])
        self.duty.set_state.assert_not_called()

    def test_bad_callback_and_control_exception_cannot_report_success(self):
        with self.cards() as cards:
            offer = self.offer(cards)
            valid = callback(offer, START)
            for packet, auth in (
                (valid, "Bearer invalid"),
                ({**valid, "larkAppId": OTHER_APP}, f"Bearer {TOKEN}"),
                ({**valid, "operator": {"open_id": "ou_other"}}, f"Bearer {TOKEN}"),
                ({**valid, "actionName": STOP}, f"Bearer {TOKEN}"),
                ({**valid, "privileges": {"canOperate": True, "canTalk": False}}, f"Bearer {TOKEN}"),
            ):
                reply = self.click(cards, packet, authorization=auth)
                self.assertIn(reply["toast"]["type"], {"error", "warning"})
            self.duty.set_state.assert_not_called()

            self.duty.set_state.side_effect = OSError("offline control fault")
            failed = self.click(cards, valid)
            self.assertEqual(failed["toast"]["type"], "error")
            self.assertFalse(self.active)
            self.assertEqual(self.click(cards, valid)["toast"]["type"], "warning")
        self.duty.set_state.assert_called_once()

    def test_pending_start_is_info_and_confirmed_update_retains_the_visible_stop_button(self):
        ready_update = Event()
        patches = []

        def update(message_id, card):
            patches.append((message_id, card))
            ready_update.set()
            return True

        def begin(_task, _active):
            self.active = None
            return "starting"

        self.duty.set_state.side_effect = begin
        with self.cards() as cards:
            cards.set_card_updater(update, interval=.01, timeout=1, settle_delay=0, monitor_interval=.01)
            offer = self.offer(cards)
            request = callback(offer, START)
            pending = self.click(cards, request)
            self.assertEqual(pending["toast"]["type"], "info")
            self.assertIn("正在开启", json.dumps(pending["card"], ensure_ascii=False))
            self.assertEqual(set(buttons(pending["card"])), {STOP})
            self.assertEqual(self.click(cards, request)["toast"]["type"], "warning")
            self.assertFalse(ready_update.is_set())
            self.duty.set_state.assert_called_once()

            self.active = True
            self.assertTrue(ready_update.wait(1.5))
            [(recipient, confirmed)] = patches
            self.assertEqual(recipient, CARD_MESSAGE)
            self.assertIn("值守中", json.dumps(confirmed, ensure_ascii=False))
            self.assertEqual(buttons(confirmed)[STOP], buttons(pending["card"])[STOP])

            ready_update.clear()
            self.active = False
            self.assertTrue(ready_update.wait(1.5))
            self.assertEqual(len(patches), 2)
            recipient, standby = patches[-1]
            self.assertEqual(recipient, CARD_MESSAGE)
            self.assertIn("待机", json.dumps(standby, ensure_ascii=False))
            self.assertEqual(set(buttons(standby)), {START})
            self.duty.set_state.assert_called_once()

    def test_live_dropoff_updates_are_coarse_and_keep_the_previously_delivered_stop_button(self):
        patches = Queue()
        repeated_read = Event()
        details = None
        samples = 0
        private_detail = "synthetic-raw-diagnostic"

        def read_details(_task):
            nonlocal samples
            current = details
            if current is None:
                return None
            samples += 1
            if samples >= 6:
                repeated_read.set()
            return {**current, "observations": 813_005 + samples, "audio_units": 827_005 + samples,
                    "playback_frames": 859_005 + samples, "progress_age_ms": 621_005 + samples}

        self.duty.read_details.side_effect = read_details
        with self.cards() as cards:
            cards.set_card_updater(lambda *patch: patches.put(patch), settle_delay=0, monitor_interval=.01)
            offer = self.offer(cards)
            started = self.click(cards, callback(offer, START))
            self.assertEqual(started["toast"]["type"], "success")
            original = started["card"]

            details = {
                "state": "running", "progress": "elsewhere", "model_connected": True,
                "microphone": True, "visits": 1, "push_video": True, "push_status": "buffering",
                "recipient_id": OWNER, "chat_id": CHAT, "errors": {"model": private_detail},
            }
            receipt, updated = patches.get(timeout=2)
            self.assertEqual(receipt, CARD_MESSAGE)
            self.assertEqual(buttons(updated), buttons(original))
            rendered = json.dumps(updated, ensure_ascii=False)
            for phrase in ("其他位置", "MiniCPM-o 已连接", "收音中", "已提交播报", "飞书回传"):
                self.assertIn(phrase, rendered)
            for value in (OWNER, CHAT, private_detail, "81300", "82700", "85900", "62100"):
                self.assertNotIn(value, rendered)
            self.assertTrue(repeated_read.wait(1))
            with self.assertRaises(Empty):
                patches.get(timeout=.08)

            details = {**details, "progress": "at_target", "push_status": "sending"}
            receipt, sending = patches.get(timeout=2)
            self.assertEqual(receipt, CARD_MESSAGE)
            rendered = json.dumps(sending, ensure_ascii=False)
            self.assertIn("发送中", rendered)
            self.assertNotIn("值守结束", rendered)
            self.assertEqual(buttons(sending), buttons(original))
            self.assertEqual(self.click_after_patch(cards, callback(original, STOP))["toast"]["type"], "success")
            self.duty.set_state.assert_called_with(unittest.mock.ANY, False)

    def test_automatic_release_updates_confirmed_card_only_after_inactive_readback(self):
        patches = Queue()
        read_unknown = Event()

        def read_state(_task):
            active = self.active
            if active is None:
                read_unknown.set()
            return active

        self.duty.read_state.side_effect = read_state
        with self.cards() as cards:
            cards.set_card_updater(lambda *patch: patches.put(patch), settle_delay=0, monitor_interval=.01)
            offer = self.offer(cards)
            started = self.click(cards, callback(offer, START))
            self.assertEqual(started["toast"]["type"], "success")
            active_card = started["card"]
            original_task = cards.snapshot()

            self.active = None
            self.assertTrue(read_unknown.wait(1))
            with self.assertRaises(Empty):
                patches.get(timeout=.05)
            self.active = False
            recipient, standby = patches.get(timeout=1)
            self.assertEqual(recipient, CARD_MESSAGE)
            rendered = json.dumps(standby, ensure_ascii=False)
            self.assertIn("待机", rendered)
            self.assertIn(RULE, rendered)
            self.assertNotIn("值守中", rendered)
            self.assertEqual(set(buttons(standby)), {START})
            self.assertEqual(cards.snapshot(), original_task)
            self.assertEqual(cards.paired_owner(original_task["revision"]), (self.binding, APP))

            stop = callback(active_card, STOP)
            self.assertEqual(self.click_after_patch(cards, stop)["toast"]["type"], "warning")
            start = callback(standby, START)
            wrong_receipt = {**start, "context": {"open_chat_id": CHAT, "open_message_id": "om_other_card"}}
            self.assertEqual(self.click(cards, wrong_receipt)["toast"]["type"], "warning")
            self.duty.set_state.assert_called_once()
            self.assertEqual(self.click(cards, start)["toast"]["type"], "success")

    def test_failed_automatic_release_patch_leaves_delivered_stop_button_available(self):
        patches = Queue()

        def fail_patch(*patch):
            patches.put(patch)
            return False

        with self.cards() as cards:
            cards.set_card_updater(fail_patch, settle_delay=0, monitor_interval=.01)
            offer = self.offer(cards)
            active_card = self.click(cards, callback(offer, START))["card"]
            self.active = False
            recipient, standby = patches.get(timeout=1)
            self.assertEqual(recipient, CARD_MESSAGE)
            self.assertEqual(self.click(cards, callback(standby, START))["toast"]["type"], "warning")
            self.duty.set_state.assert_called_once()
            stopped = self.click_after_patch(cards, callback(active_card, STOP))
            self.assertEqual(stopped["toast"]["type"], "success")
            self.assertEqual([args[1] for args, _ in self.duty.set_state.call_args_list], [True, False])

    def test_late_release_readback_cannot_replace_a_new_running_card(self):
        hold_old_read, old_read_started, release_old_read = Event(), Event(), Event()
        patches = Queue()

        def read_state(task):
            if task.text == RULE and hold_old_read.is_set():
                old_read_started.set()
                release_old_read.wait(2)
                return False
            return self.active

        self.duty.read_state.side_effect = read_state
        with self.cards() as cards:
            cards.set_card_updater(lambda *patch: patches.put(patch), settle_delay=0, monitor_interval=.01)
            offer = self.offer(cards)
            old_card = self.click(cards, callback(offer, START))["card"]
            hold_old_read.set()
            try:
                self.assertTrue(old_read_started.wait(1))
                self.active = False
                replacement_receipt = "om_replacement_card"
                replacement = self.offer(
                    cards, receipt=replacement_receipt, messageId="om_replacement_task", content=UPDATE,
                )
                context = {"open_chat_id": CHAT, "open_message_id": replacement_receipt}
                start = self.click(cards, callback(replacement, START, context=context))
                self.assertEqual(start["toast"]["type"], "success")
            finally:
                release_old_read.set()
            self.active = False
            recipient, standby = patches.get(timeout=1)
            self.assertEqual(recipient, replacement_receipt)
            self.assertIn(UPDATE, json.dumps(standby, ensure_ascii=False))
            self.assertEqual(set(buttons(standby)), {START})
            self.assertEqual(self.click(cards, callback(old_card, STOP))["toast"]["type"], "warning")
            self.assertEqual(cards.snapshot()["rule"], UPDATE)
            self.assertEqual(
                [(args[0].text, args[1]) for args, _ in self.duty.set_state.call_args_list],
                [(RULE, True), (UPDATE, True)],
            )

    def test_late_release_readback_cannot_update_card_after_task_expiry(self):
        self.now = datetime(2026, 12, 23, 23, 59, 59, tzinfo=TIMEZONE).timestamp()
        hold_read, read_started, release_read, patched = Event(), Event(), Event(), Event()

        def read_state(_task):
            if hold_read.is_set():
                read_started.set()
                release_read.wait(2)
                return False
            return self.active

        self.duty.read_state.side_effect = read_state
        with self.cards() as cards:
            cards.set_card_updater(lambda *_: patched.set(), settle_delay=0, monitor_interval=.01)
            offer = self.offer(cards)
            active_card = self.click(cards, callback(offer, START))["card"]
            hold_read.set()
            try:
                self.assertTrue(read_started.wait(1))
                self.now += 1
                self.assertEqual(cards.snapshot()["status"], "expired")
            finally:
                release_read.set()
            self.assertFalse(patched.wait(.15))
            self.assertIsNone(cards.paired_owner(cards.snapshot()["revision"]))
            self.assertEqual(self.click(cards, callback(active_card, STOP))["toast"]["type"], "warning")
            self.duty.set_state.assert_called_once()

    def test_stop_can_interrupt_pending_start_and_confirms_only_after_release(self):
        confirmed = Event()
        updates = []

        def update(message_id, card):
            updates.append((message_id, card))
            confirmed.set()
            return True

        def request_duty(_task, active):
            self.active = None
            return "starting" if active else "stopping"

        self.duty.set_state.side_effect = request_duty
        with self.cards() as cards:
            cards.set_card_updater(update, interval=.01, timeout=1, settle_delay=0)
            offer = self.offer(cards)
            starting = self.click(cards, callback(offer, START))
            stop = callback(starting["card"], STOP)
            stopping = self.click(cards, stop)
            self.assertEqual(stopping["toast"]["type"], "info")
            self.assertIn("正在停止", json.dumps(stopping["card"], ensure_ascii=False))
            self.assertEqual(self.click(cards, stop)["toast"]["type"], "warning")
            self.assertFalse(confirmed.is_set())
            self.assertEqual([args[1] for args, _ in self.duty.set_state.call_args_list], [True, False])

            self.active = False
            self.assertTrue(confirmed.wait(1.5))
            [(recipient, final)] = updates
            self.assertEqual(recipient, CARD_MESSAGE)
            rendered = json.dumps(final, ensure_ascii=False)
            self.assertIn("待机", rendered)
            self.assertNotIn("正在停止", rendered)

    def test_same_card_can_start_stop_and_start_again(self):
        patches = Queue()

        def request_duty(_task, active):
            self.active = None
            return "starting" if active else "stopping"

        self.duty.set_state.side_effect = request_duty
        with self.cards() as cards:
            cards.set_card_updater(lambda *update: patches.put(update), interval=.01, timeout=1, settle_delay=0)
            offer = self.offer(cards)
            original_task = cards.snapshot()
            first_start = callback(offer, START)
            self.assertEqual(self.click(cards, first_start)["toast"]["type"], "info")
            self.active = True
            recipient, active = patches.get(timeout=1.5)
            self.assertEqual(recipient, CARD_MESSAGE)
            self.assertEqual(set(buttons(active)), {STOP})

            first_stop = callback(active, STOP)
            self.assertEqual(self.click_after_patch(cards, first_stop)["toast"]["type"], "info")
            self.active = False
            recipient, standby = patches.get(timeout=1.5)
            self.assertEqual(recipient, CARD_MESSAGE)
            self.assertEqual(set(buttons(standby)), {START})
            self.assertEqual(self.click_after_patch(cards, first_start)["toast"]["type"], "warning")
            self.assertEqual(self.click(cards, first_stop)["toast"]["type"], "warning")

            self.now += 301
            self.assertEqual(self.click_after_patch(cards, callback(standby, START))["toast"]["type"], "info")
            self.active = True
            recipient, active_again = patches.get(timeout=1.5)
            self.assertEqual(recipient, CARD_MESSAGE)
            self.assertIn("值守中", json.dumps(active_again, ensure_ascii=False))
            self.assertEqual(set(buttons(active_again)), {STOP})
            self.assertEqual(cards.snapshot(), original_task)
            self.assertEqual(
                [(args[0].text, args[1]) for args, _ in self.duty.set_state.call_args_list],
                [(RULE, True), (RULE, False), (RULE, True)],
            )

    def test_synchronous_stop_updates_the_same_card_with_a_restart_button(self):
        patches = Queue()
        with self.cards() as cards:
            cards.set_card_updater(lambda *update: patches.put(update), settle_delay=0, monitor_interval=.01)
            offer = self.offer(cards)
            started = self.click(cards, callback(offer, START))
            self.assertEqual(started["toast"]["type"], "success")
            stopped = self.click(cards, callback(started["card"], STOP))
            self.assertEqual(stopped["toast"]["type"], "success")
            self.assertFalse(self.active)
            recipient, standby = patches.get(timeout=1.5)
            self.assertEqual(recipient, CARD_MESSAGE)
            self.assertEqual(set(buttons(standby)), {START})
            self.assertEqual(buttons(standby), buttons(stopped["card"]))
            self.assertEqual(self.click_after_patch(cards, callback(standby, START))["toast"]["type"], "success")
            self.assertTrue(self.active)

    def test_replaced_task_suppresses_prior_pending_updates_and_buttons(self):
        stale_update = Event()

        def begin(_task, _active):
            self.active = None
            return "starting"

        self.duty.set_state.side_effect = begin
        with self.cards() as cards:
            cards.set_card_updater(lambda *_: stale_update.set(), interval=.01, timeout=.20, settle_delay=0)
            offer = self.offer(cards)
            pending = self.click(cards, callback(offer, START))
            self.assertEqual(pending["toast"]["type"], "info")

            prior_revision = cards.snapshot()["revision"]
            self.active = False
            replacement = self.offer(
                cards, receipt="om_replacement_card", messageId="om_replacement_task", content=UPDATE,
            )
            self.assertEqual(set(buttons(replacement)), {START, STANDBY})
            self.assertGreater(cards.snapshot()["revision"], prior_revision)
            self.assertEqual(cards.snapshot()["rule"], UPDATE)
            old_stop = callback(pending["card"], STOP)
            self.assertEqual(self.click(cards, old_stop)["toast"]["type"], "warning")
            self.active = True
            self.assertFalse(stale_update.wait(.35))
            self.duty.set_state.assert_called_once()

    def test_readback_timeout_leaves_session_and_last_delivered_stop_button_available(self):
        attempted_patch = Event()
        patches = []

        def failed_patch(message_id, card):
            patches.append((message_id, card))
            attempted_patch.set()
            return False

        def request_duty(_task, active):
            self.active = None
            return "starting" if active else "stopping"

        self.duty.set_state.side_effect = request_duty
        with self.cards() as cards:
            cards.set_card_updater(failed_patch, interval=.01, timeout=.08, settle_delay=0)
            offer = self.offer(cards)
            original = self.click(cards, callback(offer, START))["card"]
            self.assertTrue(attempted_patch.wait(1))
            [(message_id, timed_out)] = patches
            self.assertEqual(message_id, CARD_MESSAGE)
            self.assertIn("未确认", json.dumps(timed_out, ensure_ascii=False))
            self.assertEqual(buttons(timed_out)[STOP], buttons(original)[STOP])
            self.duty.set_state.assert_called_once()
            stopped = self.click(cards, callback(original, STOP))
            self.assertEqual(stopped["toast"]["type"], "info")
            self.assertEqual([args[1] for args, _ in self.duty.set_state.call_args_list], [True, False])


class FeishuCardTransportTest(OfflineCase):
    def setUp(self):
        super().setUp()
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.profile = self.folder / ".lark-cli" / "config.json"
        self.profile.parent.mkdir()
        self.set_apps(APP)
        self.now = datetime(2026, 12, 23, 12, tzinfo=TIMEZONE).timestamp()
        self.binding = OwnerBinding(OWNER, CHAT)
        self.reference = {
            "app_id": APP, "chat_id": CHAT, "sender_id": OWNER, "message_id": MESSAGE,
        }
        self.run_cli = Mock()
        self.transport = FeishuCardTransport(
            self.binding, APP, run=self.run_cli, clock=lambda: self.now, profile_home=self.folder,
        )
        self.card = {"schema": "2.0", "body": {"elements": [
            {"tag": "div", "text": {"tag": "plain_text", "content": RULE}},
        ]}}

    def set_apps(self, *apps):
        self.profile.write_text(json.dumps({"apps": [{"appId": app} for app in apps]}), encoding="utf-8")

    def cli_reply(self, payload, *, returncode=0):
        self.run_cli.return_value = CompletedProcess(
            [], returncode, stdout=json.dumps(payload, ensure_ascii=False).encode("utf-8"), stderr=b"",
        )

    def lookup_item(self, **fields):
        return {
            "message_id": MESSAGE, "chat_id": CHAT, "chat_type": "p2p", "msg_type": "text",
            "deleted": False, "updated": False, "create_time": str(int(self.now * 1000)),
            "sender": {"id_type": "open_id", "id": OWNER, "sender_type": "user"},
            "body": {"content": json.dumps({"text": RULE}, ensure_ascii=False)},
            **fields,
        }

    def lookup_reply(self, *items):
        self.cli_reply({"ok": True, "data": {"items": list(items)}})

    def send_reply(self, message_id=CARD_MESSAGE):
        self.cli_reply({"ok": True, "data": {"message_id": message_id}})

    def test_lookup_uses_read_only_same_app_bot_request_and_authenticates_message_fields(self):
        self.lookup_reply(self.lookup_item())
        event = self.transport.lookup(self.reference)
        self.assertEqual(event, {
            "larkAppId": APP, "chatId": CHAT, "chatType": "p2p", "msgType": "text",
            "senderOpenId": OWNER, "senderType": "user", "messageId": MESSAGE,
            "content": RULE, "ts": self.now,
        })
        self.run_cli.assert_called_once()
        args, opts = self.run_cli.call_args
        self.assertEqual(list(args[0]), [
            "/usr/local/bin/lark-cli", "api", "GET", f"/open-apis/im/v1/messages/{MESSAGE}",
            "--as", "bot",
        ])
        self.assertFalse(opts.get("shell", False))

    def test_forged_reference_and_mismatched_profile_do_not_run_the_cli(self):
        for fields in (
            {"app_id": OTHER_APP}, {"chat_id": "oc_other"}, {"sender_id": "ou_other"},
            {"message_id": "om_../other"}, {"text": "额外正文"},
        ):
            with self.subTest(fields=fields):
                self.assertIsNone(self.transport.lookup({**self.reference, **fields}))
        for apps in ((OTHER_APP,), (APP, OTHER_APP), ()):
            with self.subTest(apps=apps):
                self.set_apps(*apps)
                self.assertIsNone(self.transport.lookup(self.reference))
                self.assertIsNone(self.transport.send_card(self.card, MESSAGE))
        self.run_cli.assert_not_called()

    def test_lookup_rejects_edit_deleted_unverified_stale_and_ambiguous_results(self):
        for changes in (
            {"message_id": "om_other"},
            {"chat_id": "oc_other"},
            {"chat_type": "group"},
            {"msg_type": "interactive"},
            {"updated": True},
            {"deleted": True},
            {"create_time": str(int((self.now - 300) * 1000))},
            {"create_time": str(int((self.now + 1) * 1000))},
            {"sender": {"id_type": "open_id", "id": "ou_other", "sender_type": "user"}},
            {"sender": {"id_type": "open_id", "id": OWNER, "sender_type": "bot"}},
            {"body": {"content": "invalid JSON"}},
        ):
            with self.subTest(changes=changes):
                self.lookup_reply(self.lookup_item(**changes))
                self.assertIsNone(self.transport.lookup(self.reference))
        self.lookup_reply(self.lookup_item(), self.lookup_item())
        self.assertIsNone(self.transport.lookup(self.reference))

    def test_card_payload_is_only_on_stdin_and_uuid_is_stable_for_same_source_message(self):
        self.send_reply()
        self.assertEqual(self.transport.send_card(self.card, MESSAGE), CARD_MESSAGE)
        self.assertEqual(self.transport.send_card(self.card, MESSAGE), CARD_MESSAGE)
        self.assertEqual(self.transport.send_card(self.card, "om_different"), CARD_MESSAGE)
        payloads = []
        for args, opts in self.run_cli.call_args_list:
            argv = list(args[0])
            self.assertEqual(argv[:5], [
                "/usr/local/bin/lark-cli", "api", "POST", "/open-apis/im/v1/messages", "--params",
            ])
            self.assertEqual(json.loads(argv[5]), {"receive_id_type": "open_id"})
            self.assertEqual(argv[6:], ["--data", "-", "--as", "bot"])
            self.assertFalse(opts.get("shell", False))
            self.assertNotIn(RULE, " ".join(argv))
            payload = json.loads(opts["input"])
            self.assertEqual(payload["receive_id"], OWNER)
            self.assertEqual(payload["msg_type"], "interactive")
            self.assertEqual(json.loads(payload["content"]), self.card)
            self.assertEqual(UUID(payload["uuid"]).version, 5)
            payloads.append(payload)
        self.assertEqual(payloads[0]["uuid"], payloads[1]["uuid"])
        self.assertNotEqual(payloads[0]["uuid"], payloads[2]["uuid"])

    def test_send_without_valid_feishu_message_id_does_not_provide_a_receipt(self):
        for invalid in ("", "oc_other", "om_../other", None):
            with self.subTest(message_id=invalid):
                self.send_reply(invalid)
                self.assertIsNone(self.transport.send_card(self.card, MESSAGE))
        self.cli_reply({"ok": False, "error": "fixture-rejected"})
        self.assertIsNone(self.transport.send_card(self.card, MESSAGE))
        self.cli_reply({"ok": True, "data": {"message_id": CARD_MESSAGE}}, returncode=1)
        self.assertIsNone(self.transport.send_card(self.card, MESSAGE))

    def test_card_update_is_bound_to_a_confirmed_receipt_with_raw_json_only_in_stdin(self):
        self.assertIs(self.transport.update_card(CARD_MESSAGE, self.card), False)
        self.run_cli.assert_not_called()
        self.send_reply()
        self.assertEqual(self.transport.send_card(self.card, MESSAGE), CARD_MESSAGE)
        self.cli_reply({"ok": True, "data": {}})
        self.assertIs(self.transport.update_card(CARD_MESSAGE, self.card), True)
        (argv,), options = self.run_cli.call_args
        self.assertEqual(list(argv), [
            "/usr/local/bin/lark-cli", "api", "PATCH", f"/open-apis/im/v1/messages/{CARD_MESSAGE}",
            "--data", "-", "--as", "bot",
        ])
        self.assertNotIn(RULE, " ".join(argv))
        payload = json.loads(options["input"])
        self.assertEqual(set(payload), {"content"})
        self.assertEqual(json.loads(payload["content"]), self.card)
        self.assertFalse(options.get("shell", False))
        self.assertIs(self.transport.update_card("om_other_card", self.card), False)
        self.set_apps(OTHER_APP)
        self.assertIs(self.transport.update_card(CARD_MESSAGE, self.card), False)
        self.assertEqual(self.run_cli.call_count, 2)

    def test_verified_lookup_and_send_receipt_enable_paired_callback(self):
        duty = Mock()
        duty.read_state.side_effect = [False, True]
        with DeliveryCards(
            self.binding, APP, TOKEN, clock=lambda: self.now, duty=duty,
            store_path=self.folder / "task.sqlite", intent_model=card_intent_fixture,
        ) as cards:
            self.lookup_reply(self.lookup_item())
            event = self.transport.lookup(self.reference)
            card = cards.submit_message(event, trusted=True)["reply"]["card"]
            start = callback(card, START)
            rejected = cards.handle_card(start, authorization=f"Bearer {TOKEN}")
            self.assertEqual(rejected["ack"]["toast"]["type"], "warning")
            duty.set_state.assert_not_called()

            self.send_reply()
            receipt = self.transport.send_card(card, event["messageId"])
            self.assertEqual(receipt, CARD_MESSAGE)
            self.assertTrue(cards.bind_card(receipt, nonce=buttons(card)[START]["nonce"]))
            result = cards.handle_card(start, authorization=f"Bearer {TOKEN}")
            self.assertEqual(result["ack"]["toast"]["type"], "success")
            self.assertEqual(set(buttons(result["ack"]["card"])), {STOP})
            self.assertEqual(cards.snapshot()["rule"], RULE)
        duty.set_state.assert_called_once()
        task, active = duty.set_state.call_args.args
        self.assertEqual(task.text, RULE)
        self.assertTrue(active)
        self.assertEqual(self.run_cli.call_count, 2)


if __name__ == "__main__":
    unittest.main()
