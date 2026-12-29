"""Exercise paired owner task routing with offline model decisions."""

from datetime import datetime
import json
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import Mock

from core.permissions import OwnerBinding
from skills.delivery.intent import PickupGrant
from tests.test_delivery_cards_live import (
    APP, CARD_MESSAGE, CHAT, MESSAGE, OWNER, RULE, START, TIMEZONE, TOKEN,
    OfflineCase, buttons, callback, intent_response,
)
from tools.delivery_cards import DeliveryCards


SUFFIX = "0123"
PICKUP_CODE = "0456"
CONTEXT = "门口鞋柜上有个纸箱"
PICKUP = f"楼下师傅晚点上来收我的退货。{CONTEXT}。手机号尾号是零一二三，取件码是{PICKUP_CODE}。"
DROPOFF = "辛苦照看一下，换货的新件送来就搁鞋柜顶，看到放稳了再告诉我，退货我改天再处理。"


def pickup_decision(_prompt, data):
    suffix, code = data["numeric_refs"]
    return intent_response("pickup", suffix=suffix, code=code, context=CONTEXT)


class OwnerIntentAcceptanceTest(OfflineCase):
    def setUp(self):
        super().setUp()
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.now = datetime(2026, 12, 23, 12, tzinfo=TIMEZONE).timestamp()
        self.binding = OwnerBinding(OWNER, CHAT)
        self.duty = Mock()
        self.duty.read_state.return_value = False
        self.duty.set_state.return_value = "starting"
        self.model = Mock(side_effect=pickup_decision)

    def cards(self, *, model=True):
        options = {"intent_model": self.model} if model else {}
        return DeliveryCards(
            self.binding, APP, TOKEN, duty=self.duty, store_path=self.folder / "tasks.sqlite",
            clock=lambda: self.now, **options,
        )

    def submit(self, cards, text, *, trusted=True, **overrides):
        return cards.submit_message({
            "larkAppId": APP, "chatId": CHAT, "chatType": "p2p", "senderOpenId": OWNER,
            "senderType": "user", "msgType": "text", "messageId": MESSAGE,
            "ts": self.now, "content": text, **overrides,
        }, trusted=trusted)

    def test_model_gets_paired_natural_language_before_any_duty_activation(self):
        self.model.side_effect = None
        self.model.return_value = intent_response("dropoff")
        with self.cards() as cards:
            self.submit(cards, DROPOFF, trusted=False)
            self.submit(cards, DROPOFF, senderOpenId="ou_visitor_fixture")
            self.submit(cards, DROPOFF, chatType="group")
            self.model.assert_not_called()

            result = self.submit(cards, DROPOFF)
            card = result["reply"]["card"]
            self.assertIn(START, buttons(card))
            self.model.assert_called_once()
            prompt, data = self.model.call_args.args
            self.assertTrue(prompt.strip())
            self.assertEqual(data["numeric_refs"], [])
            self.assertEqual(data["text"], DROPOFF)
            state = cards.snapshot()
            self.assertEqual((state["kind"], state["rule"], state["status"]), ("dropoff", DROPOFF, "ready"))
            self.assertEqual(cards.paired_owner(state["revision"]), (self.binding, APP))
            self.assertIsNone(cards.pickup_grant(state["revision"]))
            self.duty.set_state.assert_not_called()

    def test_only_a_valid_clock_time_passes_the_four_digit_guard_on_dropoff(self):
        self.model.side_effect = None
        self.model.return_value = intent_response("dropoff")
        with self.cards() as cards:
            for i, stamp in enumerate(("24:00", "11：60", "12-30", "14：35")):
                with self.subTest(stamp=stamp):
                    text = f"今天{stamp}有人送货，请对方放在门口的置物凳上。"
                    result = self.submit(cards, text, messageId=f"om_clock_fixture_{i}")
                    self.assertEqual("card" in result.get("reply", {}), stamp == "14：35")
                    self.assertNotIn(stamp, self.model.call_args.args[1]["text"])
            self.assertEqual(cards.snapshot()["rule"], text)

    def test_old_wording_still_requires_a_successful_model_decision(self):
        with self.cards(model=False) as cards:
            self.assertNotIn("card", self.submit(cards, RULE).get("reply", {}))
            self.assertIsNone(cards.snapshot()["rule"])
        with self.cards() as cards:
            self.model.side_effect = TimeoutError("synthetic model outage")
            result = self.submit(cards, RULE, messageId="om_model_unavailable")
            self.assertNotIn("card", result.get("reply", {}))
            self.assertIsNone(cards.snapshot()["rule"])
        self.model.assert_called_once()
        self.duty.set_state.assert_not_called()

    def test_pickup_preserves_safe_context_and_credentials_stay_in_memory(self):
        with self.cards() as cards:
            response = self.submit(cards, PICKUP)
            card = response["reply"]["card"]
            snapshot = cards.snapshot()
            revision = snapshot["revision"]
            self.assertEqual((snapshot["kind"], snapshot["status"]), ("pickup", "ready"))
            self.assertIn(CONTEXT, snapshot["rule"])
            self.model.assert_called_once()
            prompt, data = self.model.call_args.args
            refs = data["numeric_refs"]
            self.assertEqual(len(set(refs)), 2)
            for ref in refs:
                self.assertIn(ref, data["text"])
                self.assertFalse(any(char.isdecimal() for char in ref))
            self.assertEqual(cards.paired_owner(revision), (self.binding, APP))
            self.assertIsNone(cards.pickup_grant(revision + 1))
            grant = cards.pickup_grant(revision)
            self.assertTrue(grant.available)
            self.duty.set_state.assert_not_called()

            self.assertTrue(cards.bind_card(CARD_MESSAGE, nonce=buttons(card)[START]["nonce"]))
            clicked = cards.handle_card(callback(card, START), authorization=f"Bearer {TOKEN}")
            self.assertIn(clicked["ack"]["toast"]["type"], {"success", "info"})
            task, started = self.duty.set_state.call_args.args
            self.assertTrue(started)
            card_text = json.dumps(card, ensure_ascii=False)
            self.assertIn("原声", card_text)
            self.assertNotIn("静音", card_text)
            visible = json.dumps((prompt, data, response, snapshot, clicked, task.text), ensure_ascii=False)
            for value in (SUFFIX, "零一二三", PICKUP_CODE):
                self.assertNotIn(value, visible)
                self.assertNotIn(value, repr(grant))
                for database in self.folder.glob("tasks.sqlite*"):
                    self.assertNotIn(value.encode(), database.read_bytes())

        with self.cards() as restarted:
            self.assertFalse(grant.available)
            self.assertIsNone(restarted.pickup_grant(revision))
            resumed = restarted.handle_card(callback(card, START), authorization=f"Bearer {TOKEN}")
            self.assertNotIn(resumed["ack"]["toast"]["type"], {"success", "info"})
        self.assertEqual(self.duty.set_state.call_count, 1)

    def test_pickup_rejects_missing_invented_or_duplicated_references(self):
        def invalid_responses(_prompt, data):
            refs = data["numeric_refs"]
            return result(refs)

        with self.cards() as cards:
            self.model.side_effect = invalid_responses
            for index, result in enumerate((
                lambda refs: intent_response("pickup", context=CONTEXT),
                lambda refs: intent_response("pickup", suffix=refs[0], context=CONTEXT),
                lambda refs: intent_response("pickup", code=refs[1], context=CONTEXT),
                lambda refs: intent_response("pickup", suffix=refs[1], code=refs[0], context=CONTEXT),
                lambda refs: intent_response("pickup", suffix=refs[0], code=refs[1], context="不存在的柜子"),
                lambda refs: intent_response("pickup", suffix=refs[0]),
                lambda refs: intent_response("pickup", suffix=refs[0], code=refs[0]),
                lambda refs: intent_response("pickup", suffix=refs[0], code="invented-placeholder"),
                lambda refs: intent_response("pickup", suffix=refs[0], code=PICKUP_CODE),
                lambda refs: intent_response("pickup", suffix=refs[1], code=refs[0]),
                lambda refs: intent_response("pickup", suffix=refs[0], code=refs[1]),
                lambda _refs: intent_response("dropoff"),
            )):
                with self.subTest(case=index):
                    self.now += 1
                    submitted = self.submit(cards, PICKUP, messageId=f"om_invalid_pickup_{index}")
                    self.assertNotIn("card", submitted.get("reply", {}))
                    self.assertIsNone(cards.snapshot()["rule"])
                    self.assertNotIn(PICKUP_CODE, json.dumps(submitted))
        self.duty.set_state.assert_not_called()

    def test_model_can_choose_four_digit_values_from_an_unstructured_pickup_request(self):
        text = f"楼下师傅晚点上来收我的退货。{CONTEXT}，在第2层。手机末四个念零一二三，取走要报{PICKUP_CODE}。"

        def choose_references(_prompt, data):
            _shelf, suffix, code = data["numeric_refs"]
            self.assertIn(f"手机末四个念〔{suffix}〕", data["text"])
            return intent_response("pickup", suffix=suffix, code=code, context=CONTEXT)

        self.model.side_effect = choose_references
        with self.cards() as cards:
            self.assertIn("card", self.submit(cards, text)["reply"])
            snapshot = cards.snapshot()
            self.assertEqual(snapshot["kind"], "pickup")
            self.assertEqual(cards.pickup_grant(snapshot["revision"]).verify(SUFFIX), PICKUP_CODE)
        self.model.assert_called_once()
        self.duty.set_state.assert_not_called()

    def test_owner_can_describe_conditional_code_release_in_one_feishu_message(self):
        location = "门口的置物凳上"
        text = (
            f"今天有快递员来取件，请让快递员从{location}取走，"
            f"取件码你让他报出我手机号后四位{SUFFIX}后才允许告知他，真实的取件码是{PICKUP_CODE}，取走后核实并推送。"
        )

        def choose_references(_prompt, data):
            suffix, code = data["numeric_refs"][-2:]
            self.assertNotIn(SUFFIX, data["text"])
            self.assertNotIn(PICKUP_CODE, data["text"])
            return intent_response("pickup", suffix=suffix, code=code, context=location)

        self.model.side_effect = choose_references
        with self.cards() as cards:
            response = self.submit(cards, text)
            self.assertIn("card", response["reply"])
            snapshot = cards.snapshot()
            self.assertEqual(snapshot["kind"], "pickup")
            self.assertIn(location, snapshot["rule"])
            self.assertEqual(cards.pickup_grant(snapshot["revision"]).verify(SUFFIX), PICKUP_CODE)
        self.model.assert_called_once()
        self.duty.set_state.assert_not_called()

    def test_replacement_and_midnight_revoke_existing_grant_objects(self):
        with self.cards() as cards:
            self.submit(cards, PICKUP)
            revision = cards.snapshot()["revision"]
            replaced = cards.pickup_grant(revision)
            self.assertTrue(replaced.available)

            self.now += 1
            self.submit(cards, PICKUP, messageId="om_new_pickup")
            new_revision = cards.snapshot()["revision"]
            self.assertGreater(new_revision, revision)
            self.assertIsNone(cards.pickup_grant(revision))
            self.assertFalse(replaced.available)
            self.assertIsNone(replaced.verify(SUFFIX))

            expiring = cards.pickup_grant(new_revision)
            self.assertTrue(expiring.available)
            self.now = datetime(2026, 12, 24, tzinfo=TIMEZONE).timestamp()
            self.assertIsNone(cards.pickup_grant(new_revision))
            self.assertFalse(expiring.available)
            self.assertIsNone(expiring.verify(SUFFIX))

    def test_verified_pickup_sends_one_completion_to_original_card_and_cannot_restart(self):
        notices, patches = Queue(), Queue()
        self.duty.read_outcome.return_value = None

        def notify(message_id, run_id, text, *, authorize):
            notices.put((message_id, run_id, text, authorize()))
            return True

        with self.cards() as cards:
            cards.set_card_updater(lambda *args: patches.put(args), notify=notify,
                                   interval=.01, timeout=1, settle_delay=0, monitor_interval=.01)
            card = self.submit(cards, PICKUP)["reply"]["card"]
            self.assertTrue(cards.bind_card(CARD_MESSAGE, nonce=buttons(card)[START]["nonce"]))
            clicked = cards.handle_card(callback(card, START), authorization=f"Bearer {TOKEN}")
            self.assertIn(clicked["ack"]["toast"]["type"], {"success", "info"})
            self.duty.read_outcome.return_value = {
                "run_id": "pickup-completion-fixture", "end": "completed", "placement": "confirmed",
                "push_status": "sent",
            }
            with self.assertRaises(Empty):
                notices.get(timeout=.05)

            self.duty.read_outcome.return_value = {
                "run_id": "pickup-completion-fixture", "end": "completed", "placement": "taken",
                "push_status": "sent",
            }
            message_id, finished = patches.get(timeout=2)
            self.assertEqual(message_id, CARD_MESSAGE)
            self.assertNotIn(START, buttons(finished))
            message_id, run_id, text, authorized = notices.get(timeout=2)
            self.assertEqual((message_id, run_id, authorized), (CARD_MESSAGE, "pickup-completion-fixture", True))
            self.assertIn("已核实快递被取走", text)
            self.assertIn("视频已回传", text)
            for value in (SUFFIX, PICKUP_CODE, "零一二三"):
                self.assertNotIn(value, text)
            replay = cards.handle_card(callback(card, START), authorization=f"Bearer {TOKEN}")
            self.assertNotIn(replay["ack"]["toast"]["type"], {"success", "info"})
            self.duty.set_state.assert_called_once()
            with self.assertRaises(Empty):
                notices.get(timeout=.1)


class PickupGrantTest(unittest.TestCase):
    def test_partial_credentials_cannot_create_a_grant(self):
        for suffix, code in ((None, None), (SUFFIX, None), (None, PICKUP_CODE), ("123", PICKUP_CODE)):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                PickupGrant(suffix, code)

    def test_concurrent_matches_can_only_release_the_code_once(self):
        grant = PickupGrant(SUFFIX, PICKUP_CODE)
        attempts = Barrier(3)
        results = []

        def verify():
            attempts.wait(timeout=2)
            results.append(grant.verify(SUFFIX))

        workers = [Thread(target=verify) for _ in range(2)]
        for worker in workers:
            worker.start()
        attempts.wait(timeout=2)
        for worker in workers:
            worker.join(timeout=2)
        self.assertCountEqual(results, [PICKUP_CODE, None])
        self.assertFalse(grant.available)
        self.assertIsNone(grant.verify(SUFFIX))

    def test_three_wrong_candidates_exhaust_the_grant(self):
        grant = PickupGrant(SUFFIX, PICKUP_CODE)
        for attempt in (grant.verify, grant.get_code, grant.verify):
            self.assertIsNone(attempt("9999"))
        self.assertFalse(grant.available)
        self.assertIsNone(grant.verify(SUFFIX))
