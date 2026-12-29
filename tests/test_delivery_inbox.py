"""Offline coverage of the paired Feishu task source used by the delivery console."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

from core.permissions import OwnerBinding
from tests.test_delivery_cards_live import intent_response
from tools.delivery_inbox import DeliveryInbox


OWNER = "ou_owner_fixture"
APP = "cli_app_fixture"
CHAT = "oc_chat_fixture"
FIRST = "  今天请让快递员把蓝色纸箱放到门口的桌子上，离场后核实位置。\n"
UPDATED = "今天的快递让小哥放在门旁架子上，放好后把视频发给我。"
OWNER_TIMEZONE = timezone(timedelta(hours=8))


def inbox_intent_fixture(_prompt, data):
    intent = {
        FIRST.strip(): "dropoff",
        UPDATED: "dropoff",
        "取消快递": "cancel",
        "开启快递接待": "start",
        "停止快递接待": "stop",
        "开启值守": "start",
        "停止值守": "stop",
        "开始值守": "start",
        "关闭值守": "stop",
        "开始快递值守": "start",
        "暂停值守": "stop",
        "结束值守": "stop",
    }.get(data["text"].strip(), "unsupported")
    return intent_response(intent)


class TestDeliveryInbox(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.owner_path = folder / "owner.json"
        self.owner_path.write_text(json.dumps({"open_id": OWNER, "app_id": APP, "chat_id": CHAT}), encoding="utf-8")
        self.profile_home = folder / "profile"
        profile = self.profile_home / ".lark-cli" / "config.json"
        profile.parent.mkdir(parents=True)
        profile.write_text(json.dumps({"apps": [{"appId": APP}]}), encoding="utf-8")
        self.receipt_path = folder / "receipts.sqlite"
        with closing(sqlite3.connect(self.receipt_path)) as db, db:
            db.execute("CREATE TABLE receipts(mid TEXT PRIMARY KEY, created INTEGER, reply TEXT, sent INTEGER)")
        self.now = datetime(2026, 12, 23, 12, tzinfo=OWNER_TIMEZONE).timestamp()
        self.messages = {}
        self.calls = []
        self.unavailable = set()

    def run_cli(self, argv, **_options):
        self.calls.append(tuple(argv))
        message_id = argv[3].rsplit("/", 1)[-1]
        if message_id in self.unavailable:
            return CompletedProcess(argv, 1, stdout=b"", stderr=b"synthetic failure")
        item = self.messages[message_id]
        body = json.dumps({"ok": True, "data": {"items": [item]}}).encode()
        return CompletedProcess(argv, 0, stdout=body, stderr=b"")

    def receipt(self, name, text, *, sender=OWNER, chat=CHAT, chat_type="p2p", old=False):
        message_id = f"om_{name}"
        created = int((self.now - 60 if old else self.now) * 1000)
        self.messages[message_id] = {
            "message_id": message_id,
            "create_time": str(created),
            "sender": {"id": sender, "id_type": "open_id", "sender_type": "user"},
            "body": {"content": json.dumps({"text": text})},
            "msg_type": "text",
            "chat_id": chat,
            "chat_type": chat_type,
        }
        with closing(sqlite3.connect(self.receipt_path)) as db, db:
            db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)", (message_id, created, UPDATED, 0))
        return message_id

    def inbox(self):
        return self.enterContext(DeliveryInbox(
            owner_path=self.owner_path, profile_home=self.profile_home, receipt_path=self.receipt_path,
            clock=lambda: self.now, run=self.run_cli, poll_interval=.01, intent_model=inbox_intent_fixture,
        ))

    def eventually(self, predicate):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            result = predicate()
            if result:
                return result
            sleep(.01)
        self.fail("Feishu inbox did not reach the expected state")

    def state(self, inbox, expected):
        def snapshot():
            result = inbox.snapshot()
            return result if result["status"] == expected else None

        return self.eventually(snapshot)

    def fetched(self, message_id):
        expected = ("/usr/local/bin/lark-cli", "api", "GET", f"/open-apis/im/v1/messages/{message_id}", "--as", "bot")
        return expected in self.calls

    def test_new_paired_message_preserves_original_text_and_revokes_on_owner_cancel(self):
        old_message = self.receipt("old", UPDATED, old=True)
        inbox = self.inbox()
        waiting = self.state(inbox, "waiting")
        self.assertIsNone(waiting["rule"])

        self.now += 1
        authorized = self.receipt("first", FIRST)
        first = self.state(inbox, "ready")
        self.assertEqual(first["rule"], FIRST)
        self.assertEqual(first["revision"], waiting["revision"] + 1)
        self.assertEqual(inbox.paired_owner(first["revision"]), (OwnerBinding(OWNER, CHAT), APP))
        self.assertFalse(self.fetched(old_message))
        self.assertTrue(self.fetched(authorized))

        self.now += 1
        for name, text, fields in (
            ("visitor", "取消快递", {"sender": "ou_visitor_fixture"}),
            ("wrong_chat", UPDATED, {"chat": "oc_other_fixture"}),
            ("group", UPDATED, {"chat_type": "group"}),
            ("extra_command", "今天的快递放门旁架子上，放好后确认位置，再把门打开。", {}),
            ("unpaired_recipient", "今天的快递放门旁架子上，放好后把视频发给物业。", {}),
        ):
            self.receipt(name, text, **fields)
        self.now += 1
        updated = self.receipt("updated", UPDATED)

        def updated_rule():
            state = inbox.snapshot()
            return state if state["rule"] == UPDATED else None

        current = self.eventually(updated_rule)

        self.assertTrue(self.fetched(updated))
        self.assertEqual(current["revision"], first["revision"] + 1)
        self.assertIsNone(inbox.paired_owner(first["revision"]))
        self.assertEqual(inbox.paired_owner(current["revision"]), (OwnerBinding(OWNER, CHAT), APP))
        self.now += 1
        self.receipt("cancel", "取消快递")
        cancelled = self.state(inbox, "cancelled")
        self.assertIsNone(cancelled["rule"])
        self.assertGreater(cancelled["revision"], current["revision"])
        self.assertIsNone(inbox.paired_owner(current["revision"]))
        self.assertIsNone(inbox.paired_owner(cancelled["revision"]))

    def test_today_task_expires_at_local_midnight(self):
        inbox = self.inbox()
        self.state(inbox, "waiting")
        self.now += 1
        self.receipt("today", FIRST)
        ready = self.state(inbox, "ready")
        self.now = datetime(2026, 12, 24, tzinfo=OWNER_TIMEZONE).timestamp()
        expired = self.state(inbox, "expired")
        self.assertIsNone(expired["rule"])
        self.assertGreater(expired["revision"], ready["revision"])
        self.assertIsNone(inbox.paired_owner(ready["revision"]))

    def test_failed_feishu_read_withdraws_current_authorization(self):
        inbox = self.inbox()
        self.state(inbox, "waiting")
        self.now += 1
        self.receipt("today", FIRST)
        ready = self.state(inbox, "ready")
        self.now += 1
        self.unavailable.add("om_failed")
        self.receipt("failed", UPDATED)
        unavailable = self.state(inbox, "unavailable")
        self.assertIsNone(unavailable["rule"])
        self.assertGreater(unavailable["revision"], ready["revision"])
        self.assertIsNone(inbox.paired_owner(ready["revision"]))

    def test_start_and_stop_commands_require_active_owner_rule_and_are_consumed_once(self):
        inbox = self.inbox()
        waiting = self.state(inbox, "waiting")
        self.now += 1
        self.receipt("start_without_rule", "开启快递接待")
        self.now += 1
        self.receipt("rule", FIRST)
        ready = self.state(inbox, "ready")
        self.assertIsNone(ready["command"])
        self.assertEqual(ready["command_id"], waiting["command_id"])

        self.now += 1
        self.receipt("visitor_start", "开启快递接待", sender="ou_visitor_fixture")
        self.now += 1
        start = self.receipt("owner_start", "开启快递接待")

        def command(expected):
            snapshot = inbox.snapshot()
            return snapshot if snapshot["command"] == expected else None

        started = self.eventually(lambda: command("start"))
        self.assertEqual(started["command_id"], ready["command_id"] + 1)
        self.assertEqual(started["revision"], ready["revision"])
        self.assertEqual(started["rule"], FIRST)
        self.assertIsInstance(started["command_at"], (int, float))

        self.now += 16
        stale_start = inbox.snapshot()
        self.assertIsNone(stale_start["command"])
        self.assertEqual(stale_start["command_id"], started["command_id"])
        self.assertEqual(stale_start["status"], "ready")
        self.assertEqual(stale_start["rule"], FIRST)

        self.now += 1
        stop = self.receipt("owner_stop", "停止快递接待")
        stopped = self.eventually(lambda: command("stop"))
        self.assertEqual(stopped["command_id"], started["command_id"] + 1)
        self.assertEqual(stopped["revision"], started["revision"] + 1)
        self.assertEqual(stopped["rule"], FIRST)
        self.assertGreaterEqual(stopped["command_at"], started["command_at"])
        self.assertIsNone(inbox.paired_owner(started["revision"]))
        self.assertEqual(inbox.paired_owner(stopped["revision"]), (OwnerBinding(OWNER, CHAT), APP))
        self.assertEqual(sum(call[3].endswith("/" + start) for call in self.calls), 1)
        self.assertEqual(sum(call[3].endswith("/" + stop) for call in self.calls), 1)

    def test_paired_watch_commands_control_only_the_current_delivery_rule(self):
        inbox = self.inbox()
        waiting = self.state(inbox, "waiting")
        self.now += 1
        self.receipt("watch_no_rule_start", "开启值守")
        self.receipt("watch_no_rule_stop", "停止值守")
        self.now += 1
        self.receipt("watch_rule", FIRST)
        current = self.state(inbox, "ready")
        self.assertEqual(current["command_id"], waiting["command_id"])
        self.assertIsNone(current["command"])

        self.now += 1
        for name, text, identity in (
            ("watch_negative_start", "不要开启值守", {}),
            ("watch_negative_stop", "别停止值守", {}),
            ("watch_question", "开启值守？", {}),
            ("watch_question_ascii", "关闭值守?", {}),
            ("watch_other_scenario", "开始会议值守", {}),
            ("watch_other_scenario_stop", "停止午休值守", {}),
            ("watch_other_sender", "开始值守", {"sender": "ou_visitor_fixture"}),
            ("watch_other_chat", "结束值守", {"chat": "oc_other_fixture"}),
            ("watch_group", "开始快递值守", {"chat_type": "group"}),
        ):
            self.receipt(name, text, **identity)

        for number, (text, expected) in enumerate((
            ("开启值守", "start"), ("停止值守", "stop"),
            ("开始值守", "start"), ("关闭值守", "stop"),
            ("开始快递值守", "start"), ("暂停值守", "stop"),
            ("开始值守", "start"), ("结束值守", "stop"),
            ("开启值守", "start"),
        )):
            with self.subTest(text=text):
                self.now += 1
                self.receipt(f"watch_command_{number}", text)
                previous = current

                def next_command():
                    snapshot = inbox.snapshot()
                    return snapshot if snapshot["command_id"] > previous["command_id"] else None

                current = self.eventually(next_command)
                self.assertEqual(current["command_id"], previous["command_id"] + 1)
                self.assertEqual(current["command"], expected)
                self.assertEqual(current["status"], "ready")
                self.assertEqual(current["rule"], FIRST)
                if expected == "stop":
                    self.assertEqual(current["revision"], previous["revision"] + 1)
                    self.assertIsNone(inbox.paired_owner(previous["revision"]))
                else:
                    self.assertEqual(current["revision"], previous["revision"])

        self.now += 1
        self.receipt("watch_cancel", "取消快递")
        cancelled = self.state(inbox, "cancelled")
        self.assertIsNone(cancelled["rule"])
        self.assertIsNone(cancelled["command"])
        self.assertIsNone(inbox.paired_owner(current["revision"]))

        self.now += 1
        self.receipt("watch_start_after_cancel", "开始快递值守")
        self.now += 1
        self.receipt("watch_reauthorized", UPDATED)
        reauthorized = self.state(inbox, "ready")
        self.assertEqual(reauthorized["rule"], UPDATED)
        self.assertEqual(reauthorized["command_id"], cancelled["command_id"])
        self.assertIsNone(reauthorized["command"])


if __name__ == "__main__":
    unittest.main()
