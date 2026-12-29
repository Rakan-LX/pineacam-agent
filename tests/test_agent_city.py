"""Independent generated-workflow gates. All inputs are synthetic and all actions stay local."""
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.permissions import OwnerMessage, OwnerBinding
from core.storage import Store
from evolution.skill_inbox import SkillInbox
from evolution.author_skills import Development, author_guide, compose
from evolution.notation import translate
from evolution.workflow import EvolutionError
from tests.demo_skill import MORNING
from tests.test_skill_inbox import site_profile
from tools.city_forecast import summarize


def readings():
    start = MORNING.replace(hour=0, minute=0)
    return {
        "utc_offset_seconds": 28800,
        "daily": {"time": [start.date().isoformat()], "weather_code": [2],
                  "temperature_2m_min": [-3.3], "temperature_2m_max": [0]},
        "daily_units": {"temperature_2m_min": "°C", "temperature_2m_max": "°C", "weather_code": "wmo code"},
        "hourly_units": {"rain": "mm", "showers": "mm"},
        "hourly": {"rain": [0]*25, "showers": [0]*25,
                   "time": [(start+timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(25)]},
    }


class ForecastTest(unittest.TestCase):
    def test_agent_can_submit_on_pass_but_cannot_publish_or_skip_a_failed_test(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        spec = dict(name="hello", event="contact_entry_opened", submit_on_pass=True)
        steps = iter([
            {"action": "design_tests", "args": {"contains": ["早上好"]}},
            {"action": "compose_workflow", "args": dict(spec, branches=[{"text": "晚安"}])},
            {"action": "compose_workflow", "args": dict(spec, branches=[{"text": "早上好"}])},
        ])
        box = SkillInbox(store, OwnerBinding("a", "b"), root, site_profile(),
                         author=lambda _: json.dumps(next(steps)),
                         speak=lambda _: self.fail("unexpected audio"))
        output = box.handle(OwnerMessage("early", "a", "b", "p2p", "开门说早上好"))
        self.assertIn("早上好", output)
        self.assertIn("待审批", output)
        self.assertEqual(len(box.pending()), 1)
        self.assertFalse(box.installed())

    def test_boolean_report_uses_the_selected_field_and_all_three_lines(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        box = SkillInbox(store, OwnerBinding("a", "b"), root, site_profile(), author=None,
                         speak=lambda _: self.fail("unexpected audio"))
        spec = dict(name="conditional", event="contact_entry_opened", once_per_day=True,
                    query="city_forecast()", switch="rain",
                    yes="{sky}，{low}到{high}度，{rain_time}。", no="{sky}，{low}到{high}度。",
                    unknown="暂无数据。")
        workflow = translate(compose(spec, box.site)["workflow"])
        self.assertTrue(workflow["once_per_day"])
        for flag, expected in [(True, "晴，0到7度，16点左右。"), (False, "晴，0到7度。"), (None, "暂无数据。")]:
            row = dict(ok=flag is not None, sky="晴", low=0, high=7, rain=flag, rain_time="16点左右")
            self.assertEqual(box.site.preview(workflow, city_sample=row)[1], [expected])
        for override in ({"query": "city_forecast(123)"}, {"switch": "state"},
                         {"switch": "high"}, {"branches": []}):
            with self.assertRaises(EvolutionError):
                compose(dict(spec, **override), box.site)

    def test_custom_window_overrides_full_day_site_window(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        profile = site_profile()
        profile["event_window"] = {"start": "00:00", "end": "23:59", "timezone": "Asia/Shanghai"}
        box = SkillInbox(store, OwnerBinding("a", "b"), root, profile, author=None,
                         speak=lambda _: self.fail("unexpected audio"))
        base = dict(name="night_weather", event="contact_entry_opened", once_per_day=True,
                    query="city_forecast", switch="rain",
                    yes="南京今天{sky}，最低{low}度，最高{high}度，{rain_time}有雨，记得带伞。",
                    no="南京今天{sky}，最低{low}度，最高{high}度。",
                    unknown="暂时查不到南京天气。")
        custom = translate(compose(dict(base, start="21:55", end="22:55"), box.site)["workflow"])
        self.assertEqual(custom["window"], {"start": "21:55", "end": "22:55", "timezone": "Asia/Shanghai"})
        label, _ = box.site.preview(custom)
        self.assertEqual(label, "21:55 开门")
        defaulted = translate(compose(dict(base, start=None, end=None), box.site)["workflow"])
        self.assertEqual(defaulted["window"], profile["event_window"])

    def test_progress_is_not_an_owner_question(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        replies = iter([{"reply": "我先核对可用能力。"},
                        {"action": "ask_owner", "args": {"question": "请确认 contact_entry_opened 已接入。"}},
                        {"action": "ask_owner", "args": {"question": "需要说哪句话？"}}])
        box = SkillInbox(store, OwnerBinding("a", "b"), root, site_profile(),
                         author=lambda _: json.dumps(next(replies)),
                         speak=lambda _: self.fail("unexpected audio"))
        reply = box.handle(OwnerMessage("clarify", "a", "b", "p2p", "开门说一句话"))
        self.assertIn("需要说哪句话", reply)
        self.assertIn("补充", reply)
        self.assertFalse(box.pending())

    def test_duplicate_lookup_does_not_replay_the_failed_call_to_the_author(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        decisions = iter([
            {"action": "discover_capabilities", "args": {"name": "speak"}},
            {"action": "discover_capabilities", "args": {"name": "speak"}},
            {"action": "compose_workflow", "args": {"name": "again", "event": "contact_entry_opened",
                "branches": [{"when": {}, "text": "你好"}]}},
            {"action": "submit", "args": {}},
        ])
        packets = []
        def author(packet):
            packets.append(json.loads(json.dumps(packet)))
            return json.dumps(next(decisions))
        box = SkillInbox(store, OwnerBinding("a", "b"), root, site_profile(), author=author,
                         speak=lambda _: self.fail("unexpected audio"))
        box.handle(OwnerMessage("lookup", "a", "b", "p2p", "开门说你好"))
        self.assertEqual(packets[2]["development"], [{"available": "speak"}])
        self.assertIn("discover_capabilities", author_guide(packets[0]))
        self.assertNotIn("discover_capabilities", author_guide(packets[1]))
        self.assertIn("find_examples", author_guide(packets[1]))
        self.assertIn("compose_workflow", author_guide(packets[1]))
        self.assertNotIn("previous", packets[2]["correction"])
        self.assertIn("speak", [tool["name"] for tool in packets[2]["inventory"]["tools"]])
        self.assertEqual(len(box.pending()), 1)
        self.assertFalse(box.installed())

    def test_clock_example_needs_only_the_event_and_speech(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        box = SkillInbox(store, OwnerBinding("a", "b"), root, site_profile(), author=None,
                         speak=lambda _: self.fail("unexpected audio"))
        dev = Development(box.site, None)
        samples = dev.call("find_examples", {"topic": "weather forecast"})
        self.assertEqual(set(samples), {"time", "guard", "field"})
        self.assertNotIn("find_examples", author_guide({"development": [{"example": "all"}]}))
        example = dev.call("find_examples", {"topic": "time"})
        spec = dict(name="clock_test", event="contact_entry_opened", **example)
        workflow = translate(compose(spec, box.site)["workflow"])
        self.assertEqual(len(workflow["steps"]), 1)
        self.assertEqual(box.site.preview(workflow)[1], ["现在是9点30分。"])
        unwanted = dict(spec, query="city_forecast", branches=[
            *spec["branches"], {"when": {"rain": True}, "text": "有雨。"}])
        with self.assertRaisesRegex(EvolutionError, "query"):
            box.site.verify(translate(compose(unwanted, box.site)["workflow"]), {"city_weather"})

    def test_compose_uses_selected_fields_and_speaks_no_real_audio(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        profile = site_profile()
        profile["public_city"] = {"name":"Test", "latitude":1.0, "longitude":2.0}
        store = self.enterContext(Store(root/"test.db", clock=MORNING.timestamp))
        box = SkillInbox(store, OwnerBinding("a","b"), root, profile, author=None,
                         speak=lambda _: self.fail("hardware used"))
        spec = dict(name="unit", event="contact_entry_opened", query="city_forecast",
                    branches=[dict(when={"ok":True}, text="读数为{low}，{high}。"),
                              dict(when={"ok":False}, text="数据不可用。")])
        with patch("tools.city_forecast._fetch",side_effect=AssertionError("network used")):
            w = translate(compose(spec,box.site)["workflow"])
            _, words = box.site.verify(w, {"city_weather"})
            self.assertEqual(words,["读数为8，16。"])
            fallback = dict(spec, branches=[dict(when={}, text="其他情况"),
                                            dict(when={"ok": True}, text="数据可用")])
            _, words = box.site.verify(translate(compose(fallback,box.site)["workflow"]), {"city_weather"})
            self.assertEqual(words, ["数据可用"])
        for invalid in ("{unknown}","{low+1}","{input.location}","{x.__class__}"):
            with self.assertRaises(EvolutionError):
                compose(dict(spec, branches=[dict(text=invalid)]),box.site)

    def test_city_summary(self):
        data = readings()
        data["hourly"]["rain"][9] = 1
        self.assertEqual(summarize(data, MORNING),
                         dict(ok=True, sky="多云", low=-3, high=0, rain=False, rain_time=None))
        for i, text in [(24,"23点左右"), (20,"19点左右"), (17,"16点左右"), (10,"这一小时内")]:
            data["hourly"]["showers"][i] = 0.3
            self.assertEqual(summarize(data, MORNING)["rain_time"], text)
        data["hourly"]["rain"][12] = None
        self.assertFalse(summarize(data, MORNING)["ok"])
        self.assertFalse(summarize(readings(), MORNING+timedelta(days=1))["ok"])

    def test_daily_claim_survives_restart_and_date_change(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        now = MORNING.timestamp()
        profile = site_profile()
        profile["public_city"] = {"name":"Test", "latitude":1.0, "longitude":2.0}
        played = []
        def draft(packet):
            return json.dumps({"name":"once","skill":"测试每日首个事件",
                               "workflow":{"events":["contact_entry_opened"],"once_per_day":True,
                               "window":profile["event_window"],
                               "calls":[{"run":"speak(text='你好')"}]}})
        def connect():
            store = self.enterContext(Store(root/"test.db", clock=lambda: now))
            return SkillInbox(store, OwnerBinding("a","b"),root,profile,author=draft,
                              speak=lambda req: played.append(req.payload["text"]))
        box = connect()
        def send(mid, text):
            return box.handle(OwnerMessage(mid,"a","b","p2p",text))
        def trigger():
            box.site.contact.observe("closed",observed_at=now-1,snapshot=True)
            box.site.contact.observe("open",observed_at=now)
            return box.runtime.dispatch_next("once", context=box.site.context(now))["status"]
        self.assertIn("第一次开门",send("1","开门打招呼"))
        self.assertIn("发布成功",send("2","上线 1"))
        self.assertIn("已启用",send("3","启用 once@1 2天"))
        self.assertEqual(trigger(),"completed")
        box.store.close()
        now += 4
        box = connect()
        self.assertEqual(trigger(),"duplicate")
        now += 86400
        self.assertEqual(trigger(),"completed")
        self.assertEqual(played, ["你好","你好"])
        with patch("tools.city_forecast._fetch",side_effect=TimeoutError):
            self.assertFalse(box.site.city.read()["ok"])
