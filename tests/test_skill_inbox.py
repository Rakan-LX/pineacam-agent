"""A synthetic private chat drives the real BotMux frames, approval and hot swap."""

from itertools import groupby
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from core.permissions import OwnerBinding, OwnerMessage
from core.storage import Store
from evolution.notation import translate
from evolution.skill_inbox import SkillInbox
from evolution.workflow import EvolutionError, execute, inspect_workflow
from tests.demo_skill import MORNING
from tests.test_delivery_runner import APP, CHAT, ENV, OWNER, SESSION, command, turn
from tools.skill_author import AuthorFailure, MODEL_TIMEOUT, WORKER_TIMEOUT
from tools.skill_board import author as board_author
from tools.skill_botmux import bot_config
from tools.skill_feishu import OwnerLookup
from tools.skill_runner import HostContext, SkillRunner


def site_profile(day=MORNING):
    return {
        "public_city": {"name": "测试市", "latitude": 39.90, "longitude": 116.39},
        "event_window": {"start": "09:30", "end": "10:30", "timezone": "Asia/Shanghai"},
    }


class SkillInboxTest(unittest.TestCase):
    def setUp(self):
        self.clock = MORNING.timestamp()
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.binding = OwnerBinding(OWNER, CHAT)
        self.app = dict(app_id=APP, owner=OWNER, app_secret="fixture")
        self.lookup = OwnerLookup(self.app, request=self.feishu, clock=lambda: self.clock)
        self.chat, self.spoken, self.calls = {}, [], []
        self.connect()
        self.runner = SkillRunner(HostContext.from_env(ENV), submit=self.receive)
        hello, = self.runner.run(command("hello", sessionId=SESSION, requiredCapabilities=["turn"]))
        self.assertEqual(hello["provider"], "pineacam-agent")
        ready, = self.runner.run(command("start", sessionId=SESSION, cwd="/tmp"))
        self.assertEqual(ready["type"], "ready")

    def connect(self):
        self.store = self.enterContext(Store(self.root / "state.sqlite", clock=lambda: self.clock))
        self.inbox = SkillInbox(self.store, self.binding, self.root, site_profile(), author=self.author,
                                speak=lambda request: self.spoken.append(request.payload["text"]))

    def feishu(self, method, path, **kwargs):
        if method == "POST":
            self.assertEqual(path, "auth/v3/tenant_access_token/internal")
            return {"tenant_access_token": "offline", "expire": 7200}
        mid = path.rsplit("/", 1)[1]
        return {"data": {"items": [self.chat[mid]]}}

    def receive(self, reference):
        return self.inbox.handle(self.lookup.lookup(reference))

    def author(self, packet):
        self.calls.append(packet)
        text = "second" if packet.get("update_name") else "first"
        return json.dumps({"name": "echo", "skill": "# Example",
                           "workflow": {"events": ["contact_entry_opened"],
                                        "calls": [{"when": "input.state == 'open'",
                                                   "run": f"speak(text='{text}')"}]}})

    def send(self, text, **fields):
        mid = f"om_agent_{len(self.chat)}"
        self.chat[mid] = dict(message_id=mid, chat_id=CHAT, chat_type="p2p", msg_type="text",
                              sender=dict(id_type="open_id", id=OWNER, sender_type="user"),
                              create_time=str(int(self.clock * 1000)), deleted=False, updated=False,
                              body={"content": json.dumps({"text": text})})
        self.chat[mid].update(fields)
        _, response = self.runner.run(turn(turnId=mid, content="untrusted BotMux envelope"))
        self.assertEqual(response["type"], "final")
        return response["content"]

    def test_restart_resumes_author_only(self):
        def interrupted(packet):
            if packet["turn"] == 1:
                return json.dumps({"action": "design_tests", "args": {"contains": ["first"]}})
            raise AuthorFailure("network")
        self.inbox.author = interrupted
        self.send("开门问候")
        with self.store.transaction() as db:
            db.execute("UPDATE agent_generation SET status='running'")
        self.store.close()
        self.connect()
        self.inbox.writer.join(5)
        self.assertEqual(self.calls[0]["turn"], 2)
        self.assertEqual(self.calls[0]["development"][0]["action"], "design_tests")
        self.assertIn("草稿已生成", self.send("进度 1"))
        self.assertEqual(len(self.inbox.pending()), 1)
        self.assertFalse(self.inbox.installed())
        self.assertFalse(self.spoken)

    def test_autonomous_development(self):
        def draft(word):
            return {"name": "echo", "skill": "问候", "workflow": {
                "events": ["contact_entry_opened"], "calls": [{"run": f"speak(text='{word}')"}]}}
        plan = iter([
            {"action": "design_tests", "args": {"contains": ["早安"]}},
            {"action": "find_examples", "args": {"topic": "guard"}},
            {"action": "compose_workflow", "args": {"draft": draft("你好")}},
            {"action": "diagnose_and_fix", "args": {}},
            {"action": "discover_capabilities", "args": {"name": "speak"}},
            draft("早安")])
        packets = []
        def author(packet):
            packets.append(json.loads(json.dumps(packet)))
            return json.dumps(next(plan))
        self.inbox.author = author
        answer = self.send("开门时说早安")
        self.assertIn("早安", answer)
        self.assertIn("speech mismatch", packets[3]["correction"]["error"])
        self.assertIn("| 能力 | 当前状态 |", self.send("进度"))
        self.assertFalse(self.inbox.installed())
        self.assertFalse(self.spoken)

    def test_private_request_to_live_version(self):
        preview = self.send("create a short spoken greeting")
        draft, = self.inbox.pending()
        self.assertIn("\n上线 1\n", preview)
        self.assertIn("\n删除 1", preview)
        self.assertNotIn(draft.approval_command, preview)
        self.assertEqual(self.spoken, [])
        self.assertEqual(self.inbox.installed(), [])
        self.assertNotIn(OWNER, json.dumps(self.calls))
        self.assertIn("没有匹配", self.send(draft.approval_command + "0"))
        self.assertIn("没有变更", self.send(draft.approval_command, chat_type="group"))
        self.assertFalse(self.inbox.installed())
        self.assertIn("未启用", self.send(draft.approval_command))
        self.assertIn("已启用", self.send("启用 echo@1 7天"))
        self.send("更新 echo change greeting")
        newer, = self.inbox.pending()
        self.assertIn("已启用", self.send("上线 2"))
        self.assertEqual(self.inbox.engine.get(newer.candidate_id).status, "published")
        self.store.close()
        self.connect()
        self.assertEqual(self.inbox.runtime.current_session("echo").skill_version, "2")
        sensor = self.inbox.site.contact
        sensor.observe("closed", observed_at=self.clock - 1, snapshot=True)
        self.assertEqual(sensor.observe("open", observed_at=self.clock), 1)
        self.inbox.runtime.dispatch_next("echo", context=self.inbox.site.context(self.clock))
        self.assertEqual(self.spoken, ["second"])
        self.assertIn("echo@1", self.send("回滚 echo"))
        self.assertIn("已停用", self.send("停用 echo"))
        self.assertIsNone(self.inbox.runtime.current_session("echo"))
        self.assertEqual(len(self.calls), 2)

    def test_slow_generation_can_be_retried_after_timeout(self):
        gate = Event()
        self.inbox.reply_wait = 0

        def delayed(packet):
            gate.wait(3)
            raise AuthorFailure("timeout")

        self.inbox.author = delayed
        request = "create a short spoken greeting"
        try:
            self.assertIn("正在生成", self.send(request))
            self.assertIn("正在生成", self.send("技能状态"))
            self.assertIn("未加入队列", self.send(request))
        finally:
            gate.set()
            self.inbox.writer.join(3)
        self.assertIn("超时", self.send("技能状态"))
        self.assertEqual(self.inbox.pending(), [])
        self.store.close()
        self.connect()
        self.assertIn("\n上线 1\n", self.send("重试生成"))
        self.assertEqual(self.calls[0]["owner_task"], request)
        self.assertIn("没有需要重试", self.send("重试生成"))
        self.assertEqual(len(self.inbox.pending()), 1)
        self.assertFalse(self.inbox.installed())
        self.assertFalse(self.spoken)

    def test_worker_timeout_survives_process_boundary(self):
        with patch("tools.skill_board.BusyLease"), patch("tools.skill_board.subprocess.run") as invoke:
            invoke.return_value.returncode = 70
            with self.assertRaisesRegex(AuthorFailure, "^timeout$"):
                board_author({"owner_task": "test"})
            self.assertGreater(WORKER_TIMEOUT, MODEL_TIMEOUT)
            self.assertGreater(invoke.call_args.kwargs["timeout"], WORKER_TIMEOUT)

    def test_visible_progress_and_single_final(self):
        with patch("tools.skill_botmux._runner_executable", return_value="/opt/tools/skill_runner.py"):
            config = bot_config(self.app)
        self.assertFalse(config["disableStreamingCard"])
        self.assertFalse(config["cotEnabled"])
        stages = []
        gate = Event()
        saving = Event()
        stage_skill = self.inbox.engine.stage_skill

        def slow_save(*args, **kwargs):
            saving.wait(3)
            return stage_skill(*args, **kwargs)

        def slow_author(packet):
            if "correction" not in packet:
                gate.wait(3)
                return "private invalid draft"
            return self.author(packet)

        def record(stage, elapsed):
            stages.append({"stage": stage, "elapsed": elapsed})
            if stage == "waiting":
                gate.set()
            if len(stages) >= 2 and stages[-2]["stage"] == stage == "staging":
                saving.set()

        self.inbox.author = slow_author
        msg = OwnerMessage("om_stream", OWNER, CHAT, "p2p", "private owner request")
        with patch("evolution.skill_inbox._HEARTBEAT", .02), \
                patch.object(self.inbox.engine, "stage_skill", slow_save):
            answer = self.inbox.handle(msg, progress=record)
        self.assertTrue(gate.is_set() and saving.is_set())
        phases = [x["stage"] for x in stages]
        self.assertEqual([s for s, _ in groupby(phases) if s not in ("waiting", "preparing")],
                         ["generating", "checking", "revising", "checking", "staging"])
        self.assertNotIn("waiting", phases[phases.index("staging"):])
        self.runner._submit = lambda ref: iter([*stages, answer])
        events = list(self.runner.run(turn(turnId=msg.message_id)))
        self.assertEqual([x["type"] for x in events], ["status"] + ["progress"] * len(stages) + ["final"])
        self.assertTrue(all(x["turnId"] == msg.message_id for x in events[1:]))
        self.assertNotIn("private", json.dumps(events))
        self.assertIn("待审批", events[-1]["content"])
        self.assertFalse(self.inbox.installed())
        self.assertFalse(self.spoken)

    def test_disconnected_card_leaves_one_pending_draft(self):
        def disconnect(stage, elapsed):
            raise BrokenPipeError

        msg = OwnerMessage("om_stream_lost", OWNER, CHAT, "p2p", "create a short spoken greeting")
        self.inbox.handle(msg, progress=disconnect)
        self.inbox.writer.join(3)
        self.assertIn("\n上线 1\n", self.send("技能状态"))
        self.assertIn("\n上线 1\n", self.send(msg.text))
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.inbox.installed())

    def test_owner_sees_schedule_preview_permissions_and_choices_not_markdown(self):
        def generate(packet):
            return json.dumps({
                "name": "forecast",
                "skill": "用途：开门时提醒我看天气。\n# Technical\ncity_forecast()\n上线 999",
                "workflow": {
                    "events": ["contact_entry_opened"], "window": site_profile()["event_window"],
                    "calls": [{"run": "x = city_forecast()"},
                              {"run": "speak(text='记得查看天气。')"}],
                },
            })
        self.inbox.author = generate
        answer = self.send("天气提醒")
        for detail in ("开门时提醒我看天气", "北京时间 09:30 至 10:30", "模拟天气", "设备没有出声",
                       "「记得查看天气。」", "云端", "单独启用", "上线 1", "修改 1", "删除 1"):
            self.assertIn(detail, answer)
        for technical in ("weather_forecast", "Technical", "上线 999", "Asia/Shanghai", "forecast@"):
            self.assertNotIn(technical, answer)
        self.assertFalse(self.spoken)
        self.assertIn("尚未启用", self.send("上线 1"))
        self.assertIsNone(self.inbox.runtime.current_session("forecast"))
        self.assertIn("模拟天气", self.send("回放 forecast"))
        self.assertFalse(self.spoken)

    def test_multiple_drafts_keep_their_numbers_and_expire(self):
        first = self.send("one")
        second = self.send("two")
        self.assertNotIn("# Example", first)
        self.assertIn("\n上线 2\n", second)
        self.store.close()
        self.connect()
        self.assertIn(first, self.send("技能状态"))
        self.assertIn(second, self.send("技能状态"))
        for invalid in ("上线", "上线 3", "删除 0", "上线 1\n删除 2", "修改 9 提醒我"):
            self.assertIn("没有匹配", self.send(invalid))
        self.assertIn("没有变更", self.send("删除 2", chat_type="group"))
        self.assertIn("没有变更", self.send("上线 2", updated=True))
        self.assertEqual(len(self.inbox.pending()), 2)
        self.assertIn("已删除", self.send("删除 2"))
        self.assertIn("没有匹配", self.send("上线 2"))
        original, = self.inbox.pending()
        self.assertEqual(original.owner_text, "one")
        self.clock = original.expires_at
        for expired in ("上线 1", "删除 1", "修改 1 修改语气"):
            self.assertIn("没有匹配", self.send(expired))
        self.assertFalse(self.inbox.installed())
        self.assertEqual(len(self.calls), 2)

    def test_guidance_revises_the_last_draft_without_publishing(self):
        self.send("开门时打招呼")
        original, = self.inbox.pending()
        answer = self.send("修改 1 说得简短一些")
        self.assertIn("\n上线 2\n", answer)
        revised, = self.inbox.pending()
        self.assertEqual(self.calls[-1]["current"], original.bundle)
        self.assertEqual(self.calls[-1]["previous_request"], original.owner_text)
        self.assertEqual(self.calls[-1]["owner_task"], "说得简短一些")
        self.assertIn("没有匹配", self.send(original.approval_command))
        self.assertIn("没有匹配", self.send("删除 1"))
        self.assertIn("没有匹配", self.send("上线 1"))
        self.assertFalse(self.inbox.installed())
        self.store.close()
        self.connect()
        self.assertIn("\n上线 3\n", self.send("继续修改 2，语气再温柔一些"))
        self.assertEqual(self.calls[-1]["current"], revised.bundle)
        self.assertEqual(self.calls[-1]["previous_request"], "说得简短一些")
        self.assertIn("没有匹配", self.send("上线 2"))
        self.assertIn("尚未启用", self.send("上线3"))
        self.assertFalse(self.inbox.pending())
        self.assertEqual(self.inbox.installed()[0].version, "1")
        self.assertFalse(self.spoken)

    def test_owner_can_clarify_a_request_before_there_is_a_draft(self):
        self.inbox.author = lambda packet: json.dumps({"reply": "你希望什么时候提醒？"})
        self.assertIn("补充", self.send("提醒我检查窗户"))
        self.assertFalse(self.inbox.pending())
        self.store.close()
        self.connect()
        self.assertIn("\n上线 1\n", self.send("补充 开门时提醒"))
        self.assertIn("提醒我检查窗户", self.calls[-1]["owner_task"])
        self.assertIn("开门时提醒", self.calls[-1]["owner_task"])
        self.assertIn("修改 编号", self.send("补充 改一下"))
        self.assertFalse(self.inbox.installed())

    def test_revised_speech_uses_live_interval_result_and_skips_missing_time(self):
        def author(packet):
            self.calls.append(dict(packet))
            utterance = "speak(text='请查看预报。')"
            if "correction" in packet:
                utterance = "speak(text=f'预计{x.rain_time}有雨，记得带伞。')"
            return json.dumps({
                "name": "notice", "skill": "用途：按当天的预报提醒出行。",
                "workflow": {"events": ["contact_entry_opened"], "calls": [
                    {"run": "x = city_forecast()"},
                    {"when": "x is not None and x.rain_time is not None", "run": utterance},
                ]},
            })

        self.inbox.author = author
        self.assertIn("请查看预报。", self.send("出门提醒"))
        answer = self.send("修改 1 告诉我预计几点会下雨")
        self.assertIn("预计16点左右有雨，记得带伞。", answer)
        self.assertEqual(self.calls[-1]["previous_preview"]["speech"], ["请查看预报。"])
        self.assertIn("same words", self.calls[-1]["correction"]["error"])
        self.assertIn("尚未启用", self.send("上线 2"))
        self.assertIn("已启用", self.send("启用 notice@1 7天"))
        self.assertFalse(self.spoken)
        site = self.inbox.site
        fixture = dict(ok=True, sky="阵雨",low=2,high=12,rain=True,rain_time="19点左右")
        self.assertIn("预计19点左右有雨",site.preview(self.inbox.installed()[0].bundle["workflow"],city_sample=fixture)[1][0])
        for rain in (True, False):
            if not rain:
                fixture.update(rain=False,rain_time=None)
            self.clock += 3
            site.contact.observe("closed", observed_at=self.clock - 1, snapshot=True)
            self.assertEqual(site.contact.observe("open", observed_at=self.clock), 1)
            with patch.object(site.city, "read", return_value=fixture):
                self.inbox.runtime.dispatch_next("notice", context=site.context(self.clock))
            self.assertEqual(self.spoken, ["预计19点左右有雨，记得带伞。"])
        self.assertEqual(site.preview(self.inbox.installed()[0].bundle["workflow"],city_sample=fixture)[1], [])

    def test_speech_templates_allow_only_bounded_fields_and_local_times(self):
        def template(value):
            return translate({"events": ["contact_entry_opened"],
                              "calls": [{"run": f"speak(text={value})"}]})

        for bad in ("f'{input.now!r}'", "f'{input.now:>90}'", "f'{input.now:{input.fmt}}'",
                    "f'{input.now.upper()}'", "f'{input.now[1]}'", "f'{missing.value}'",
                    "f'{1 + 2}'", "'现在是{input.now:time}'"):
            with self.subTest(value=bad), self.assertRaises(EvolutionError):
                template(bad)
        flow = template("f'{input.now:time}，读数{input.value}。'")
        inspect_workflow(flow, self.inbox.site.catalog, 2)
        calls = []

        def run(**inputs):
            execute(flow, inputs, {}, lambda name, args, step: calls.append(args["text"]), None)

        run(now="2027-01-05T09:05:00+08:00", value=2.5)
        self.assertEqual(calls, ["9点05分，读数2.5。"])
        for bad in (None, "2027-01-05T19:00:00", "not a time", {}):
            with self.assertRaises(EvolutionError):
                run(now=bad, value=2)
        for bad in (None, {"x": 1}, "a" * 160, True):
            with self.assertRaises(EvolutionError):
                run(now=MORNING.isoformat(), value=bad)
        self.assertEqual(len(calls), 1)
        flow["steps"][0]["name"] = "weather_forecast"
        with self.assertRaises(EvolutionError):
            inspect_workflow(flow, self.inbox.site.catalog, 2)

    def test_number_cannot_approve_another_payload(self):
        self.send("greeting")
        with self.store.transaction() as db:
            db.execute("UPDATE evolution_choices SET payload='outdated' WHERE number=1")
        self.assertIn("没有匹配", self.send("上线 1"))
        self.assertIn("没有匹配", self.send("删除 1"))
        self.assertFalse(self.inbox.installed())
        self.assertEqual(len(self.inbox.pending()), 1)

    def test_unsuccessful_revision_keeps_the_draft_and_deleting_it_keeps_the_live_skill(self):
        self.send("first")
        self.assertIn("尚未启用", self.send("上线 1"))
        self.assertIn("已启用", self.send("启用 echo@1 7天"))
        self.assertIn("\n上线 2\n", self.send("更新 echo new greeting"))
        draft, = self.inbox.pending()
        self.inbox.author = lambda packet: "invalid"
        self.assertIn("修改 2", self.send("修改 2 替换提示"))
        self.assertEqual(self.inbox.pending(), [draft])
        self.inbox.author = self.author
        self.assertIn("\n上线 3\n", self.send("修改 2 只改语气"))
        self.assertIn("已删除", self.send("删除 3"))
        self.assertFalse(self.inbox.pending())
        self.assertEqual(self.inbox.runtime.current_session("echo").skill_version, "1")
        self.assertEqual(self.inbox.installed()[0].version, "1")
        self.assertFalse(self.spoken)

    def test_discard_while_revising_cannot_restore_a_deleted_draft(self):
        self.send("greeting")
        parent, = self.inbox.pending()
        gate = Event()
        self.inbox.reply_wait = 0

        def delayed(packet):
            gate.wait(3)
            return self.author(packet)

        self.inbox.author = delayed
        try:
            self.assertIn("正在生成", self.send("修改 1 说慢一点"))
            self.assertIn("已删除", self.send(parent.approval_command.replace("批准上线 ", "放弃 ")))
        finally:
            gate.set()
            self.inbox.writer.join(3)
        self.assertEqual(self.inbox.engine.get(parent.candidate_id).status, "rejected")
        self.assertFalse(self.inbox.pending())
        self.assertFalse(self.inbox.installed())
