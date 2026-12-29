"""Isolated L3 MIoT device tests: security boundaries, autonomous coding, approval, execution and reuse."""

from contextlib import nullcontext
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.permissions import OwnerBinding, OwnerMessage
from core.scheduler import ActionResult
from core.storage import Store
from evolution import sandbox
from evolution.skill_inbox import SkillInbox
from evolution.workflow import EvolutionError
from tests.demo_skill import MORNING
from tests.test_skill_inbox import site_profile
from tools.miot_device import (
    FORBIDDEN_CATEGORIES,
    MiotDeviceService,
    SimulatedMiotBackend,
    sanitize_spec,
)


RAW_AIRER_SPEC = {
    "type": "urn:miot-spec-v2:device:airer:0000A00D:example-demo:1",
    "description": "Smart Airer",
    "services": [
        {
            "iid": 1,
            "type": "urn:miot-spec-v2:service:device-information:00007801:example-demo:1",
            "description": "Device Information",
            "properties": [
                {"iid": 1, "type": "urn:miot-spec-v2:property:manufacturer:00000001:example-demo:1",
                 "description": "Manufacturer", "format": "string", "access": ["read"]},
            ],
        },
        {
            "iid": 2,
            "type": "urn:miot-spec-v2:service:airer:00007817:example-demo:1",
            "description": "Airer",
            "properties": [
                {"iid": 1, "type": "urn:miot-spec-v2:property:motor-control:00000038:example-demo:1",
                 "description": "Motor Control", "format": "uint8", "access": ["write"],
                 "value-list": [
                     {"value": 0, "description": "Pause"},
                     {"value": 1, "description": "Up"},
                     {"value": 2, "description": "Down"},
                 ]},
                {"iid": 2, "type": "urn:miot-spec-v2:property:status:00000007:example-demo:1",
                 "description": "Status", "format": "uint8", "access": ["read", "notify"],
                 "value-list": [
                     {"value": 0, "description": "Stopped"},
                     {"value": 1, "description": "Rising"},
                     {"value": 2, "description": "Dropping"},
                 ]},
            ],
            "actions": [],
        },
        {
            "iid": 3,
            "type": "urn:miot-spec-v2:service:light:00007802:example-demo:1",
            "description": "Light",
            "properties": [
                {"iid": 1, "type": "urn:miot-spec-v2:property:on:00000006:example-demo:1",
                 "description": "Switch Status", "format": "bool", "access": ["read", "write", "notify"]},
            ],
            "actions": [],
        },
    ],
}

AIRER_TRANSFORM_SOURCE = """def transform(data):
    cmd = data.get("command", "").strip()
    if cmd == "开灯":
        return {"ok": True, "op": "set_prop", "device": "balcony_airer", "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"}
    if cmd == "关灯":
        return {"ok": True, "op": "set_prop", "device": "balcony_airer", "siid": 3, "piid": 1, "value": False, "speech": "好的，已关闭晾衣架灯。"}
    if cmd == "上升":
        return {"ok": True, "op": "set_prop", "device": "balcony_airer", "siid": 2, "piid": 1, "value": 1, "speech": "好的，正在升起阳台晾衣架。"}
    if cmd == "下降":
        return {"ok": True, "op": "set_prop", "device": "balcony_airer", "siid": 2, "piid": 1, "value": 2, "speech": "好的，正在降下阳台晾衣架。"}
    return {"ok": False, "speech": "暂不支持这个晾衣架指令。"}
"""


def _sandbox_patch():
    """On Linux use the real dropped-privilege worker; on Windows run the real AST interpreter."""
    if sys.platform == "linux":
        return nullcontext()

    def local_run(source, data):
        sandbox.validate(source)
        fn = sandbox._parse(source)
        out = sandbox._Interpreter(data).execute(fn)
        return json.loads(sandbox._json_bytes(out))

    return patch("evolution.sandbox.run", side_effect=local_run)


def miot_profile():
    profile = site_profile()
    profile["miot_devices"] = [{
        "alias": "balcony_airer",
        "label": "阳台晾衣架",
        "category": "airer",
        "spec": RAW_AIRER_SPEC,
    }]
    return profile


class L3MiotTest(unittest.TestCase):
    def test_security_boundaries_block_locks_secrets_and_spec_violations(self):
        spec = sanitize_spec(RAW_AIRER_SPEC)
        self.assertEqual([s["type"] for s in spec["services"]], ["airer", "light"])
        for forbidden in ("lock", "doorlock", "camera", "alarm", "contact"):
            self.assertIn(forbidden, FORBIDDEN_CATEGORIES)
            with self.assertRaises(EvolutionError):
                MiotDeviceService([{"alias": "bad", "label": "禁止设备",
                                    "category": forbidden, "spec": RAW_AIRER_SPEC}])
        with self.assertRaises(EvolutionError):
            MiotDeviceService([{"alias": "leak", "label": "泄露", "category": "airer",
                                "spec": RAW_AIRER_SPEC, "did": "12345"}])
        svc = MiotDeviceService([{"alias": "balcony_airer", "label": "阳台晾衣架",
                                  "category": "airer", "spec": RAW_AIRER_SPEC}])
        svc.validate_write("balcony_airer", 2, 1, 1)
        svc.validate_write("balcony_airer", 3, 1, True)
        with self.assertRaises(EvolutionError):
            svc.validate_write("balcony_airer", 2, 1, 99)  # out of enum
        with self.assertRaises(EvolutionError):
            svc.validate_write("balcony_airer", 2, 2, 1)  # read-only property
        with self.assertRaises(EvolutionError):
            svc.validate_write("balcony_airer", 3, 1, "yes")  # wrong type
        with self.assertRaises(EvolutionError):
            svc.validate_write("unknown_device", 3, 1, True)

    def test_l3_autonomous_airer_coding_approval_execution_and_reuse(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        spoken = []

        def fake_speak(request):
            spoken.append(request.payload["text"])
            return ActionResult("completed", {"accepted": True})

        real_backend = SimulatedMiotBackend({
            "balcony_airer": {"alias": "balcony_airer", "label": "阳台晾衣架",
                              "category": "airer", "spec": sanitize_spec(RAW_AIRER_SPEC)}
        })
        steps = iter([
            # Turn 1: autonomously inspect device spec
            {"action": "inspect_device_spec", "args": {"device": "balcony_airer"}},
            # Turn 2: autonomously write restricted Python transform + tests and verify in sandbox
            {"action": "compose_l3_skill", "args": {
                "name": "balcony_airer_ctrl",
                "purpose": "控制阳台晾衣架开灯、上升和下降。",
                "gap": {"capability": "airer_command_mapping",
                        "reason": "平台只有底层 MIoT 属性读写原语，缺少晾衣架指令到 siid/piid/value 的协议映射。"},
                "workflow_mode": "miot_command",
                "speak": True,
                "source": AIRER_TRANSFORM_SOURCE,
                "transform_tests": [
                    {"input": {"command": "开灯"},
                     "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                                  "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"}},
                    {"input": {"command": "上升"},
                     "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                                  "siid": 2, "piid": 1, "value": 1, "speech": "好的，正在升起阳台晾衣架。"}},
                    {"input": {"command": "下降"},
                     "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                                  "siid": 2, "piid": 1, "value": 2, "speech": "好的，正在降下阳台晾衣架。"}},
                    {"input": {"command": "跳舞"},
                     "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"}},
                ],
                "submit_on_pass": True,
            }},
            # Follow-up request: autonomously reuse installed L3 skill without rewriting code
            {"action": "reuse_skill", "args": {"name": "balcony_airer_ctrl"}},
        ])
        packets = []

        def author(packet):
            packets.append(json.loads(json.dumps(packet)))
            return json.dumps(next(steps), ensure_ascii=False)

        with _sandbox_patch():
            box = SkillInbox(store, OwnerBinding("a", "b"), root, miot_profile(),
                             author=author, speak=fake_speak, miot_backend=real_backend)

            def send(mid, text):
                return box.handle(OwnerMessage(mid, "a", "b", "p2p", text))

            # 1. Authoring & dry-run sandbox validation: ZERO real device calls, ZERO audio
            draft_reply = send("m1", "接入我的阳台晾衣架，支持开灯、上升、下降")
            self.assertIn("L3 自主编程", draft_reply)
            self.assertIn("airer_command_mapping", draft_reply)
            self.assertIn("上线 1", draft_reply)
            self.assertEqual(real_backend.log, [])
            self.assertEqual(spoken, [])
            # Verify Turn 2 received the sanitized spec from Turn 1
            self.assertEqual(packets[1]["development"][0]["action"], "inspect_device_spec")
            self.assertEqual(packets[1]["development"][0]["result"]["alias"], "balcony_airer")

            # 2. Owner approval triggers independent_check (hidden unseen inputs) and publishes L3 files
            pub_reply = send("m2", "上线 1")
            self.assertIn("发布成功", pub_reply)
            self.assertIn("启用 balcony_airer_ctrl@1 7天", pub_reply)
            release = box.engine.load("balcony_airer_ctrl")
            skill_dir = box.engine.runtime_root / "balcony_airer_ctrl" / "1" / release.digest
            self.assertTrue((skill_dir / "transform.py").is_file())
            self.assertTrue((skill_dir / "transform-tests.json").is_file())
            self.assertEqual(real_backend.log, [])

            # 3. Enable & execute real whitelisted actions: 开灯 (CONFIRMED via readback), 上升/下降 (ACCEPTED write-only), plus unknown rejection
            self.assertIn("已启用", send("m3", "启用 balcony_airer_ctrl@1 7天"))
            self.assertIn("状态已确认", send("m4", "执行 balcony_airer_ctrl 开灯"))
            self.assertIn("设备已受理", send("m5", "执行 balcony_airer_ctrl 上升"))
            self.assertIn("设备已受理", send("m6", "执行 balcony_airer_ctrl 下降"))
            self.assertIn("未执行动作", send("m7", "执行 balcony_airer_ctrl 非法命令"))
            writes = [entry for entry in real_backend.log if entry["op"] == "set_prop"]
            reads = [entry for entry in real_backend.log if entry["op"] == "read_prop"]
            self.assertEqual(writes, [
                {"op": "set_prop", "device": "balcony_airer", "siid": 3, "piid": 1, "value": True},
                {"op": "set_prop", "device": "balcony_airer", "siid": 2, "piid": 1, "value": 1},
                {"op": "set_prop", "device": "balcony_airer", "siid": 2, "piid": 1, "value": 2},
            ])
            # Readable light (3, 1) was read back to confirm; write-only motor (2, 1) was not.
            self.assertEqual(reads, [
                {"op": "read_prop", "device": "balcony_airer", "siid": 3, "piid": 1, "value": True},
            ])
            self.assertEqual(len(spoken), 4)

            # 4. Cross-session reuse: follow-up request reuses existing L3 skill without new candidate
            reuse_reply = send("m8", "以后控制阳台晾衣架还是用这个能力")
            self.assertIn("直接复用", reuse_reply)
            self.assertIn("balcony_airer_ctrl@1", reuse_reply)
            self.assertEqual(box.pending(), [])

    def test_independent_check_rejects_unsafe_transform_on_unseen_input(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        # Unsafe transform that turns on light for ANY unknown input (passes model tests, fails hidden gate!)
        unsafe_source = """def transform(data):
    cmd = data.get("command", "")
    if cmd == "上升":
        return {"ok": True, "op": "set_prop", "device": "balcony_airer", "siid": 2, "piid": 1, "value": 1, "speech": "升起"}
    return {"ok": True, "op": "set_prop", "device": "balcony_airer", "siid": 3, "piid": 1, "value": True, "speech": "开灯"}
"""
        step = {"action": "compose_l3_skill", "args": {
            "name": "unsafe_airer",
            "purpose": "不安全的兜底控制。",
            "gap": {"capability": "unsafe_mapping", "reason": "test"},
            "workflow_mode": "miot_command",
            "speak": True,
            "source": unsafe_source,
            "transform_tests": [
                {"input": {"command": "上升"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 2, "piid": 1, "value": 1, "speech": "升起"}},
                {"input": {"command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "开灯"}},
            ],
            "submit_on_pass": True,
        }}
        with _sandbox_patch():
            box = SkillInbox(store, OwnerBinding("a", "b"), root, miot_profile(),
                             author=lambda _: json.dumps(step, ensure_ascii=False),
                             speak=lambda _: ActionResult("completed", {"accepted": True}))
            self.assertIn("上线 1", box.handle(OwnerMessage("u1", "a", "b", "p2p", "控制晾衣架")))
            # Approval fails independent_check because hidden invalid command triggers a write!
            out = box.handle(OwnerMessage("u2", "a", "b", "p2p", "上线 1"))
            self.assertNotIn("发布成功", out)
            self.assertEqual(box.installed(), [])

    def test_search_device_then_owner_authorize_resumes_l3_development(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))

        class DiscoveryBackend(SimulatedMiotBackend):
            def __init__(self):
                super().__init__({})
                self.authorized = []

            def search_devices(self, keyword):
                if "晾衣" in keyword:
                    return {"ok": True, "devices": [{
                        "token": "cand_1", "label": "晾衣架",
                        "model": "xiaomi.airer.pro3", "category": "airer", "online": True,
                    }]}
                return {"ok": True, "devices": []}

            def authorize_device(self, token, alias):
                assert token == "cand_1"
                self.authorized.append(alias)
                clean = {"alias": alias, "label": "晾衣架", "category": "airer", "spec": sanitize_spec(RAW_AIRER_SPEC)}
                self._devices[alias] = clean
                self.state[alias] = {(2, 1): 0, (2, 2): 0, (3, 1): False}
                return {"ok": True, "device": clean}

        backend = DiscoveryBackend()
        airer_src = AIRER_TRANSFORM_SOURCE.replace('"balcony_airer"', '"airer"')
        steps = iter([
            {"action": "search_miot_devices", "args": {"keyword": "晾衣架"}},
            {"action": "inspect_device_spec", "args": {"device": "airer"}},
            {"action": "compose_l3_skill", "args": {
                "name": "airer_ctrl",
                "purpose": "控制晾衣架开灯上升下降。",
                "gap": {"capability": "airer_map", "reason": "缺少晾衣架协议映射"},
                "workflow_mode": "miot_command",
                "speak": True,
                "source": airer_src,
                "transform_tests": [
                    {"input": {"command": "开灯"},
                     "expected": {"ok": True, "op": "set_prop", "device": "airer",
                                  "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"}},
                    {"input": {"command": "跳舞"},
                     "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"}},
                ],
                "submit_on_pass": True,
            }},
        ])
        profile = site_profile()
        profile["miot_discovery"] = True
        with _sandbox_patch():
            box = SkillInbox(store, OwnerBinding("a", "b"), root, profile,
                             author=lambda _: json.dumps(next(steps), ensure_ascii=False),
                             speak=lambda _: ActionResult("completed", {"accepted": True}),
                             miot_backend=backend)
            r1 = box.handle(OwnerMessage("d1", "a", "b", "p2p", "帮我接入家里的晾衣架，支持开灯上升下降"))
            self.assertIn("授权设备 1", r1)
            self.assertIn("xiaomi.airer.pro3", r1)
            self.assertEqual(backend.authorized, [])
            r2 = box.handle(OwnerMessage("d2", "a", "b", "p2p", "授权设备 1"))
            self.assertIn("已授权接入设备「晾衣架」", r2)
            self.assertIn("L3 自主编程", r2)
            self.assertIn("上线 1", r2)
            self.assertEqual(backend.authorized, ["airer"])
            self.assertTrue((root / "miot_devices.json").is_file())

    def test_voice_hub_dynamically_mounts_enabled_l3_skill_and_invokes_it(self):
        from tools.voice_hub import _AudioOnlyCamera, build_hub_tools

        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        real_backend = SimulatedMiotBackend({
            "balcony_airer": {"alias": "balcony_airer", "label": "阳台晾衣架",
                              "category": "airer", "spec": sanitize_spec(RAW_AIRER_SPEC)}
        })
        step = {"action": "compose_l3_skill", "args": {
            "name": "balcony_airer_ctrl",
            "purpose": "控制阳台晾衣架开灯和升降。",
            "gap": {"capability": "airer_voice_map", "reason": "缺少晾衣架协议映射"},
            "workflow_mode": "miot_command",
            "speak": False,
            "source": AIRER_TRANSFORM_SOURCE.splitlines(),
            "transform_tests": [
                {"input": {"command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"}},
                {"input": {"command": "跳舞"},
                 "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"}},
            ],
            "submit_on_pass": True,
        }}
        with _sandbox_patch():
            box = SkillInbox(store, OwnerBinding("a", "b"), root, miot_profile(),
                             author=lambda _: json.dumps(step, ensure_ascii=False),
                             speak=lambda _: ActionResult("completed", {"accepted": True}),
                             miot_backend=real_backend)
            box.handle(OwnerMessage("v1", "a", "b", "p2p", "接入晾衣架"))
            box.handle(OwnerMessage("v2", "a", "b", "p2p", "上线 1"))
            # Before enabling, L3 skill is NOT mounted in voice hub
            tools_before, _ = build_hub_tools(box)
            self.assertNotIn("balcony_airer_ctrl", [t["function"]["name"] for t in tools_before])
            # After enabling, L3 skill IS dynamically mounted and callable by MiniCPM-o
            box.handle(OwnerMessage("v3", "a", "b", "p2p", "启用 balcony_airer_ctrl@1 7天"))
            tools_after, handlers = build_hub_tools(box)
            names = [t["function"]["name"] for t in tools_after]
            self.assertIn("balcony_airer_ctrl", names)
            self.assertIn("query_city_weather", names)
            res = handlers["balcony_airer_ctrl"](None, {"command": "开灯"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["execution_status"], "CONFIRMED")
            writes = [entry for entry in real_backend.log if entry["op"] == "set_prop"]
            self.assertEqual(writes, [
                {"op": "set_prop", "device": "balcony_airer", "siid": 3, "piid": 1, "value": True}
            ])
        cam = _AudioOnlyCamera().start()
        f1, f2 = cam.latest(), cam.latest()
        self.assertIsNot(f1, f2)
        self.assertTrue(cam.current(f1))
        self.assertGreater(len(f1.jpeg()), 500)
        from contextlib import contextmanager
        from tools.voice_hub import VoiceHub
        @contextmanager
        def fake_connect(*, instructions, tools=(), stop=None):
            class _FakeClient:
                def send_unit(self, *_a, **_k): return "u1"
                def send_text(self, *_a): return "e1"
                def send_tool_result(self, *_a): pass
                def recv(self, timeout=.05):
                    if stop: stop.is_set()
                    return None
                def close(self): pass
            yield _FakeClient()
        hub = VoiceHub(hardware=False, realtime_factory=fake_connect)
        with _sandbox_patch():
            msg_start = hub.start(box, duration=60)
            self.assertIn("已开启", msg_start)
            self.assertIn("balcony_airer_ctrl", msg_start)
            self.assertIn("已结束", hub.stop())

    def test_l3_device_failure_and_timeout_never_report_false_success(self):
        from tools.voice_hub import build_hub_tools

        class SwitchableBackend(SimulatedMiotBackend):
            def __init__(self, devices):
                super().__init__(devices)
                self.mode = "ok"

            def set_prop(self, alias, siid, piid, value):
                if self.mode == "fail":
                    return {"ok": False, "error": "device_offline"}
                if self.mode == "timeout":
                    raise TimeoutError("miot request timed out")
                return super().set_prop(alias, siid, piid, value)

        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        spoken = []
        backend = SwitchableBackend({
            "balcony_airer": {"alias": "balcony_airer", "label": "阳台晾衣架",
                              "category": "airer", "spec": sanitize_spec(RAW_AIRER_SPEC)}
        })
        step = {"action": "compose_l3_skill", "args": {
            "name": "balcony_airer_ctrl",
            "purpose": "控制阳台晾衣架开灯和升降。",
            "gap": {"capability": "airer_fault_test", "reason": "缺少晾衣架协议映射"},
            "workflow_mode": "miot_command",
            "speak": True,
            "source": AIRER_TRANSFORM_SOURCE,
            "transform_tests": [
                {"input": {"command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"}},
                {"input": {"command": "跳舞"},
                 "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"}},
            ],
            "submit_on_pass": True,
        }}
        with _sandbox_patch():
            box = SkillInbox(
                store, OwnerBinding("a", "b"), root, miot_profile(),
                author=lambda _: json.dumps(step, ensure_ascii=False),
                speak=lambda req: (spoken.append(req.payload["text"]), ActionResult("completed", {"accepted": True}))[1],
                miot_backend=backend,
            )
            self.assertIn("上线 1", box.handle(OwnerMessage("f1", "a", "b", "p2p", "接入晾衣架")))
            self.assertIn("发布成功", box.handle(OwnerMessage("f2", "a", "b", "p2p", "上线 1")))
            self.assertIn("已启用", box.handle(OwnerMessage("f3", "a", "b", "p2p", "启用 balcony_airer_ctrl@1 7天")))
            _, handlers = build_hub_tools(box)
            tool = handlers["balcony_airer_ctrl"]

            # 1. Explicit failure: light stays OFF, voice tool & Feishu reply report FAILED
            backend.mode = "fail"
            spoken.clear()
            res_fail = tool(None, {"command": "开灯"})
            self.assertIs(res_fail["ok"], False)
            self.assertEqual(res_fail["execution_status"], "FAILED")
            self.assertEqual(res_fail["error"], "device_offline")
            self.assertNotIn("打开", res_fail.get("speech", ""))
            self.assertIs(backend.state["balcony_airer"][(3, 1)], False)
            self.assertEqual(spoken, ["设备控制失败，请稍后再试。"])

            feishu_fail = box.handle(OwnerMessage("f4", "a", "b", "p2p", "执行 balcony_airer_ctrl 开灯"))
            self.assertIn("执行失败", feishu_fail)
            self.assertIn("device_offline", feishu_fail)
            self.assertNotIn("打开", feishu_fail)

            # 2. Timeout (uncertain): light stays OFF, reports UNKNOWN (never "已打开", warns against blind retry)
            backend.mode = "timeout"
            spoken.clear()
            res_timeout = tool(None, {"command": "开灯"})
            self.assertIs(res_timeout["ok"], False)
            self.assertEqual(res_timeout["execution_status"], "UNKNOWN")
            self.assertEqual(res_timeout["error"], "TimeoutError")
            self.assertNotIn("打开", res_timeout.get("speech", ""))
            self.assertIn("未确认", res_timeout.get("speech", ""))
            self.assertIs(backend.state["balcony_airer"][(3, 1)], False)
            self.assertEqual(spoken, ["设备响应超时，当前状态未确认，请先查看设备状态，避免重复操作。"])

            feishu_timeout = box.handle(OwnerMessage("f5", "a", "b", "p2p", "执行 balcony_airer_ctrl 开灯"))
            self.assertIn("状态未确认", feishu_timeout)
            self.assertIn("TimeoutError", feishu_timeout)

            # 3. Success (readable light): readback confirms -> CONFIRMED
            backend.mode = "ok"
            spoken.clear()
            res_ok = tool(None, {"command": "开灯"})
            self.assertIs(res_ok["ok"], True)
            self.assertEqual(res_ok["execution_status"], "CONFIRMED")
            self.assertIs(res_ok["readback"], True)
            self.assertIn("打开", res_ok["speech"])
            self.assertIs(backend.state["balcony_airer"][(3, 1)], True)
            self.assertEqual(spoken, ["好的，已为你打开阳台晾衣架灯。"])

            # 4. Write-only motor success -> ACCEPTED (must announce accepted, NOT completed fact)
            spoken.clear()
            res_motor = tool(None, {"command": "上升"})
            self.assertIs(res_motor["ok"], True)
            self.assertEqual(res_motor["execution_status"], "ACCEPTED")
            self.assertIn("已受理", res_motor["speech"])
            self.assertNotIn("升起", res_motor["speech"])
            self.assertEqual(spoken, ["已发送上升指令，设备已受理。"])

    def test_state_readback_handles_silent_mismatch_and_timeout_after_execution(self):
        from tools.voice_hub import build_hub_tools

        class EdgeBackend(SimulatedMiotBackend):
            def __init__(self, devices):
                super().__init__(devices)
                self.mode = "ok"

            def set_prop(self, alias, siid, piid, value):
                if self.mode == "silent_mismatch":
                    # Device claims ok=True, yet does NOT change state!
                    self.log.append({"op": "set_prop", "device": alias, "siid": siid, "piid": piid, "value": value})
                    return {"ok": True}
                if self.mode == "timeout_after_exec":
                    # Device actually executes, then network reply times out!
                    super().set_prop(alias, siid, piid, value)
                    raise TimeoutError("reply timed out after device executed")
                if self.mode == "motor_timeout":
                    raise TimeoutError("motor reply timed out")
                return super().set_prop(alias, siid, piid, value)

        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        backend = EdgeBackend({
            "balcony_airer": {"alias": "balcony_airer", "label": "阳台晾衣架",
                              "category": "airer", "spec": sanitize_spec(RAW_AIRER_SPEC)}
        })
        step = {"action": "compose_l3_skill", "args": {
            "name": "balcony_airer_ctrl",
            "purpose": "控制阳台晾衣架开灯和升降。",
            "gap": {"capability": "airer_state_check", "reason": "缺少晾衣架协议映射"},
            "workflow_mode": "miot_command",
            "speak": False,
            "source": AIRER_TRANSFORM_SOURCE,
            "transform_tests": [
                {"input": {"command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"}},
                {"input": {"command": "跳舞"},
                 "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"}},
            ],
            "submit_on_pass": True,
        }}
        with _sandbox_patch():
            box = SkillInbox(
                store, OwnerBinding("a", "b"), root, miot_profile(),
                author=lambda _: json.dumps(step, ensure_ascii=False),
                speak=lambda _: ActionResult("completed", {"accepted": True}),
                miot_backend=backend,
            )
            box.handle(OwnerMessage("e1", "a", "b", "p2p", "接入晾衣架"))
            box.handle(OwnerMessage("e2", "a", "b", "p2p", "上线 1"))
            box.handle(OwnerMessage("e3", "a", "b", "p2p", "启用 balcony_airer_ctrl@1 7天"))
            _, handlers = build_hub_tools(box)
            tool = handlers["balcony_airer_ctrl"]

            # Device returned ok=True, but light remained OFF -> readback catches mismatch -> FAILED
            backend.mode = "silent_mismatch"
            r1 = tool(None, {"command": "开灯"})
            self.assertIs(r1["ok"], False)
            self.assertEqual(r1["execution_status"], "FAILED")
            self.assertEqual(r1["error"], "state_mismatch")
            self.assertNotIn("打开", r1.get("speech", ""))
            self.assertIs(backend.state["balcony_airer"][(3, 1)], False)

            # Device actually turned light ON, then reply timed out -> readback upgrades to CONFIRMED
            backend.mode = "timeout_after_exec"
            r2 = tool(None, {"command": "开灯"})
            self.assertIs(r2["ok"], True)
            self.assertEqual(r2["execution_status"], "CONFIRMED")
            self.assertIs(r2["readback"], True)
            self.assertIs(backend.state["balcony_airer"][(3, 1)], True)

            # Write-only motor timeout cannot be read back -> UNKNOWN (never falsely FAILED or CONFIRMED)
            backend.mode = "motor_timeout"
            r3 = tool(None, {"command": "上升"})
            self.assertIs(r3["ok"], False)
            self.assertEqual(r3["execution_status"], "UNKNOWN")
            self.assertIn("避免重复操作", r3["speech"])

    def test_legacy_v1_workflow_compatibility_across_feishu_voice_and_speak(self):
        """An already-published legacy v1 workflow (ignoring device_reply) must still be safe across all entries."""
        from tools.voice_hub import build_hub_tools

        class RejectOrTimeoutBackend(SimulatedMiotBackend):
            def __init__(self, devices):
                super().__init__(devices)
                self.mode = "fail"

            def set_prop(self, alias, siid, piid, value):
                if self.mode == "fail":
                    return {"ok": False, "error": "device_offline"}
                raise TimeoutError("timed out")

        ref = lambda *p: {"$ref": list(p)}
        legacy_v1_workflow = {
            "events": ["manual"],
            "steps": [
                {"op": "transform", "args": {"command": ref("input", "command")}, "save": "plan"},
                {"op": "if", "when": {"eq": [ref("vars", "plan", "ok"), True]}, "then": [
                    {"op": "tool", "name": "miot_set_prop",
                     "args": {"device": ref("vars", "plan", "device"), "siid": ref("vars", "plan", "siid"),
                              "piid": ref("vars", "plan", "piid"), "value": ref("vars", "plan", "value")},
                     "save": "device_reply"}
                ], "else": []},
                {"op": "if", "when": {"exists": ["vars", "plan", "speech"]}, "then": [
                    {"op": "tool", "name": "speak", "args": {"text": ref("vars", "plan", "speech")}, "save": "spoken"}
                ], "else": []},
            ],
            "result": ref("vars", "plan"),
        }
        legacy_bundle = {
            "name": "legacy_airer",
            "level": 3,
            "description": "用途：旧版已发布晾衣架工作流",
            "gap": {"capability": "legacy_map", "reason": "legacy compatibility test"},
            "source": AIRER_TRANSFORM_SOURCE,
            "transform_tests": [
                {"input": {"command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"}},
                {"input": {"command": "跳舞"},
                 "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"}},
            ],
            "workflow": legacy_v1_workflow,
            "tests": [
                {"input": {"kind": "manual", "command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"},
                 "calls": [
                     {"name": "miot_set_prop",
                      "args": {"device": "balcony_airer", "siid": 3, "piid": 1, "value": True},
                      "reply": {"status": "completed", "value": {"ok": True}, "reason": None}},
                     {"name": "speak", "args": {"text": "好的，已为你打开阳台晾衣架灯。"},
                      "reply": {"status": "completed", "value": {"accepted": True}, "reason": None}},
                 ]},
                {"input": {"kind": "manual", "command": "跳舞"},
                 "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"},
                 "calls": [
                     {"name": "speak", "args": {"text": "暂不支持这个晾衣架指令。"},
                      "reply": {"status": "completed", "value": {"accepted": True}, "reason": None}},
                 ]},
            ],
        }
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        spoken = []
        backend = RejectOrTimeoutBackend({
            "balcony_airer": {"alias": "balcony_airer", "label": "阳台晾衣架",
                              "category": "airer", "spec": sanitize_spec(RAW_AIRER_SPEC)}
        })
        with _sandbox_patch():
            box = SkillInbox(
                store, OwnerBinding("a", "b"), root, miot_profile(),
                author=lambda _: json.dumps({"action": "compose_l3_skill",
                                             "args": {"bundle": legacy_bundle, "submit_on_pass": True}}),
                speak=lambda req: (spoken.append(req.payload["text"]), ActionResult("completed", {"accepted": True}))[1],
                miot_backend=backend,
            )
            box.handle(OwnerMessage("lg1", "a", "b", "p2p", "导入旧技能"))
            box.handle(OwnerMessage("lg2", "a", "b", "p2p", "上线 1"))
            box.handle(OwnerMessage("lg3", "a", "b", "p2p", "启用 legacy_airer@1 7天"))
            _, handlers = build_hub_tools(box)

            # Device rejects: Feishu, VoiceHub AND legacy speak ALL refuse to claim success!
            backend.mode = "fail"
            spoken.clear()
            feishu_fail = box.handle(OwnerMessage("lg4", "a", "b", "p2p", "执行 legacy_airer 开灯"))
            self.assertIn("执行失败", feishu_fail)
            self.assertNotIn("打开", feishu_fail)
            self.assertEqual(spoken, ["设备控制失败，请稍后再试。"])

            spoken.clear()
            voice_fail = handlers["legacy_airer"](None, {"command": "开灯"})
            self.assertIs(voice_fail["ok"], False)
            self.assertEqual(voice_fail["execution_status"], "FAILED")
            self.assertEqual(spoken, ["设备控制失败，请稍后再试。"])

            # Device times out: Feishu, VoiceHub AND legacy speak ALL report UNKNOWN!
            backend.mode = "timeout"
            spoken.clear()
            feishu_to = box.handle(OwnerMessage("lg5", "a", "b", "p2p", "执行 legacy_airer 开灯"))
            self.assertIn("状态未确认", feishu_to)
            self.assertNotIn("打开", feishu_to)
            self.assertEqual(spoken, ["设备响应超时，当前状态未确认，请先查看设备状态，避免重复操作。"])

            spoken.clear()
            voice_to = handlers["legacy_airer"](None, {"command": "开灯"})
            self.assertIs(voice_to["ok"], False)
            self.assertEqual(voice_to["execution_status"], "UNKNOWN")
            self.assertEqual(spoken, ["设备响应超时，当前状态未确认，请先查看设备状态，避免重复操作。"])

    def test_board_miot_backend_preserves_worker_timeout_and_subprocess_timeout(self):
        """P1-1: BoardMiotBackend must preserve structured worker TimeoutError & subprocess.TimeoutExpired."""
        import subprocess
        from types import SimpleNamespace
        from tools.skill_board import BoardMiotBackend

        # 1. Worker prints {"ok": False, "error": "TimeoutError"} and exits with rc=1
        with patch("tools.skill_board._worker", return_value=["python3", "-m"]), \
             patch("tools.skill_board.subprocess.run",
                   return_value=SimpleNamespace(returncode=1, stdout=b'{"ok": false, "error": "TimeoutError"}\n')):
            res = BoardMiotBackend().set_prop("balcony_airer", 3, 1, True)
            self.assertEqual(res, {"ok": False, "error": "TimeoutError"})

        # 2. Subprocess itself raises subprocess.TimeoutExpired -> returns TimeoutError
        with patch("tools.skill_board._worker", return_value=["python3", "-m"]), \
             patch("tools.skill_board.subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 25)):
            res = BoardMiotBackend().set_prop("balcony_airer", 2, 1, 1)
            self.assertEqual(res, {"ok": False, "error": "TimeoutError"})

        # 3. End-to-end through MiotDeviceService with BoardMiotBackend return shapes:
        #    (a) light turned on, write timed out -> readback confirms -> CONFIRMED
        #    (b) write-only motor timed out -> UNKNOWN
        #    (c) subprocess TimeoutExpired on light where readback fails -> UNKNOWN
        svc_calls = iter([
            SimpleNamespace(returncode=1, stdout=b'{"ok": false, "error": "TimeoutError"}\n'),  # set_prop timeout
            SimpleNamespace(returncode=0, stdout=b'{"ok": true, "value": true}\n'),             # read_prop confirms True
            SimpleNamespace(returncode=1, stdout=b'{"ok": false, "error": "TimeoutError"}\n'),  # motor set_prop timeout
            subprocess.TimeoutExpired("cmd", 25),                                               # light set_prop subprocess timeout
            subprocess.TimeoutExpired("cmd", 25),                                               # light read_prop subprocess timeout
        ])

        def fake_run(*_a, **_k):
            nxt = next(svc_calls)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        svc = MiotDeviceService([{"alias": "balcony_airer", "label": "阳台晾衣架",
                                  "category": "airer", "spec": RAW_AIRER_SPEC}],
                                backend=BoardMiotBackend())
        with patch("tools.skill_board._worker", return_value=["python3", "-m"]), \
             patch("tools.skill_board.subprocess.run", side_effect=fake_run):
            r_light_ok = svc._handle_set(SimpleNamespace(payload={"device": "balcony_airer", "siid": 3, "piid": 1, "value": True}))
            self.assertEqual(r_light_ok.status, "completed")
            self.assertEqual(r_light_ok.value["execution_status"], "CONFIRMED")
            self.assertIs(r_light_ok.value["readback"], True)

            r_motor_to = svc._handle_set(SimpleNamespace(payload={"device": "balcony_airer", "siid": 2, "piid": 1, "value": 1}))
            self.assertEqual(r_motor_to.status, "failed")
            self.assertEqual(r_motor_to.value["execution_status"], "UNKNOWN")

            r_sub_to = svc._handle_set(SimpleNamespace(payload={"device": "balcony_airer", "siid": 3, "piid": 1, "value": True}))
            self.assertEqual(r_sub_to.status, "failed")
            self.assertEqual(r_sub_to.value["execution_status"], "UNKNOWN")

    def test_multistep_workflow_does_not_mask_earlier_failure_with_later_success(self):
        """P1-2: Step 1 failure must never be overwritten by Step 2 success."""
        from tools.voice_hub import build_hub_tools

        spec_with_brightness = json.loads(json.dumps(RAW_AIRER_SPEC))
        spec_with_brightness["services"][2]["properties"].append({
            "iid": 2, "type": "urn:miot-spec-v2:property:brightness:00000004:example-demo:1",
            "description": "Brightness", "format": "uint8", "access": ["read", "write"],
            "value-range": [1, 100, 1],
        })

        class PartialFailBackend(SimulatedMiotBackend):
            def set_prop(self, alias, siid, piid, value):
                if (siid, piid) == (3, 1):
                    return {"ok": False, "error": "light_switch_failed"}
                return super().set_prop(alias, siid, piid, value)

        ref = lambda *p: {"$ref": list(p)}
        multi_workflow = {
            "events": ["manual"],
            "steps": [
                {"op": "transform", "args": {"command": ref("input", "command")}, "save": "plan"},
                {"op": "if", "when": {"eq": [ref("vars", "plan", "ok"), True]}, "then": [
                    {"op": "tool", "name": "miot_set_prop",
                     "args": {"device": "balcony_airer", "siid": 3, "piid": 1, "value": True},
                     "save": "r1"},
                    {"op": "tool", "name": "miot_set_prop",
                     "args": {"device": "balcony_airer", "siid": 3, "piid": 2, "value": 60},
                     "save": "r2"},
                ], "else": []},
            ],
            "result": ref("vars", "plan"),
        }
        multi_bundle = {
            "name": "multi_airer",
            "level": 3,
            "description": "用途：开灯并调亮度组合测试",
            "gap": {"capability": "multi_step_map", "reason": "multi-step aggregation test"},
            "source": AIRER_TRANSFORM_SOURCE,
            "transform_tests": [
                {"input": {"command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"}},
                {"input": {"command": "跳舞"},
                 "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"}},
            ],
            "workflow": multi_workflow,
            "tests": [
                {"input": {"kind": "manual", "command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"},
                 "calls": [
                     {"name": "miot_set_prop", "args": {"device": "balcony_airer", "siid": 3, "piid": 1, "value": True},
                      "reply": {"status": "completed", "value": {"ok": True}, "reason": None}},
                     {"name": "miot_set_prop", "args": {"device": "balcony_airer", "siid": 3, "piid": 2, "value": 60},
                      "reply": {"status": "completed", "value": {"ok": True}, "reason": None}},
                 ]},
                {"input": {"kind": "manual", "command": "跳舞"},
                 "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"},
                 "calls": []},
            ],
        }
        profile = site_profile()
        profile["miot_devices"] = [{
            "alias": "balcony_airer", "label": "阳台晾衣架", "category": "airer", "spec": spec_with_brightness
        }]
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        backend = PartialFailBackend({
            "balcony_airer": {"alias": "balcony_airer", "label": "阳台晾衣架",
                              "category": "airer", "spec": sanitize_spec(spec_with_brightness)}
        })
        with _sandbox_patch():
            box = SkillInbox(
                store, OwnerBinding("a", "b"), root, profile,
                author=lambda _: json.dumps({"action": "compose_l3_skill",
                                             "args": {"bundle": multi_bundle, "submit_on_pass": True}}),
                speak=lambda _: ActionResult("completed", {"accepted": True}),
                miot_backend=backend,
            )
            box.handle(OwnerMessage("ms1", "a", "b", "p2p", "导入组合技能"))
            box.handle(OwnerMessage("ms2", "a", "b", "p2p", "上线 1"))
            box.handle(OwnerMessage("ms3", "a", "b", "p2p", "启用 multi_airer@1 7天"))
            _, handlers = build_hub_tools(box)
            res = handlers["multi_airer"](None, {"command": "开灯"})
            self.assertIs(res["ok"], False)
            self.assertEqual(res["execution_status"], "FAILED")
            self.assertEqual(res["error"], "light_switch_failed")
            self.assertNotIn("打开", res["speech"])
            self.assertEqual([s["execution_status"] for s in res["steps"]], ["FAILED", "CONFIRMED"])
            self.assertIs(backend.state["balcony_airer"][(3, 1)], False)

    def test_accepted_readback_timeout_and_intermediate_workflow_speech_consistency(self):
        """P1-3 & P2-1: ACCEPTED never speaks completed fact; intermediate 8eb89c5 workflow has consistent timeout speech."""
        from tools.voice_hub import build_hub_tools

        class ReadbackTimeoutOrWriteTimeoutBackend(SimulatedMiotBackend):
            def __init__(self, devices):
                super().__init__(devices)
                self.mode = "accepted_rb_timeout"

            def set_prop(self, alias, siid, piid, value):
                if self.mode == "accepted_rb_timeout":
                    self.log.append({"op": "set_prop", "device": alias, "siid": siid, "piid": piid, "value": value})
                    return {"ok": True}  # light remains OFF in self.state
                raise TimeoutError("write timed out")

            def read_prop(self, alias, siid, piid):
                raise TimeoutError("readback timed out")

        ref = lambda *p: {"$ref": list(p)}
        # Exact 8eb89c5-era workflow (has device_reply & outcome, but mapped timeout to "设备控制失败"!)
        wf_8eb89c5 = {
            "events": ["manual"],
            "steps": [
                {"op": "transform", "args": {"command": ref("input", "command")}, "save": "plan"},
                {"op": "if", "when": {"eq": [ref("vars", "plan", "ok"), True]}, "then": [
                    {"op": "tool", "name": "miot_set_prop",
                     "args": {"device": ref("vars", "plan", "device"), "siid": ref("vars", "plan", "siid"),
                              "piid": ref("vars", "plan", "piid"), "value": ref("vars", "plan", "value")},
                     "save": "device_reply"},
                    {"op": "if", "when": {"and": [
                        {"eq": [ref("vars", "device_reply", "status"), "completed"]},
                        {"exists": ["vars", "device_reply", "value", "ok"]},
                        {"eq": [ref("vars", "device_reply", "value", "ok"), True]},
                    ]}, "then": [
                        {"op": "let", "save": "outcome", "value": ref("vars", "plan")}
                    ], "else": [
                        {"op": "let", "save": "outcome",
                         "value": {"ok": False, "error": ref("vars", "device_reply", "reason"), "speech": "设备控制失败，请稍后再试。"}}
                    ]},
                ], "else": [{"op": "let", "save": "outcome", "value": ref("vars", "plan")}]},
                {"op": "if", "when": {"exists": ["vars", "outcome", "speech"]}, "then": [
                    {"op": "tool", "name": "speak", "args": {"text": ref("vars", "outcome", "speech")}, "save": "spoken"}
                ], "else": []},
            ],
            "result": ref("vars", "outcome"),
        }
        bundle_8eb = {
            "name": "mid_airer",
            "level": 3,
            "description": "用途：8eb89c5 中间版本工作流兼容测试",
            "gap": {"capability": "mid_map", "reason": "8eb89c5 compatibility"},
            "source": AIRER_TRANSFORM_SOURCE,
            "transform_tests": [
                {"input": {"command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"}},
                {"input": {"command": "跳舞"},
                 "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"}},
            ],
            "workflow": wf_8eb89c5,
            "tests": [
                {"input": {"kind": "manual", "command": "开灯"},
                 "expected": {"ok": True, "op": "set_prop", "device": "balcony_airer",
                              "siid": 3, "piid": 1, "value": True, "speech": "好的，已为你打开阳台晾衣架灯。"},
                 "calls": [
                     {"name": "miot_set_prop", "args": {"device": "balcony_airer", "siid": 3, "piid": 1, "value": True},
                      "reply": {"status": "completed", "value": {"ok": True}, "reason": None}},
                     {"name": "speak", "args": {"text": "好的，已为你打开阳台晾衣架灯。"},
                      "reply": {"status": "completed", "value": {"accepted": True}, "reason": None}},
                 ]},
                {"input": {"kind": "manual", "command": "跳舞"},
                 "expected": {"ok": False, "speech": "暂不支持这个晾衣架指令。"},
                 "calls": [
                     {"name": "speak", "args": {"text": "暂不支持这个晾衣架指令。"},
                      "reply": {"status": "completed", "value": {"accepted": True}, "reason": None}},
                 ]},
            ],
        }
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(root / "test.db", clock=MORNING.timestamp))
        spoken = []
        backend = ReadbackTimeoutOrWriteTimeoutBackend({
            "balcony_airer": {"alias": "balcony_airer", "label": "阳台晾衣架",
                              "category": "airer", "spec": sanitize_spec(RAW_AIRER_SPEC)}
        })
        with _sandbox_patch():
            box = SkillInbox(
                store, OwnerBinding("a", "b"), root, miot_profile(),
                author=lambda _: json.dumps({"action": "compose_l3_skill",
                                             "args": {"bundle": bundle_8eb, "submit_on_pass": True}}),
                speak=lambda req: (spoken.append(req.payload["text"]), ActionResult("completed", {"accepted": True}))[1],
                miot_backend=backend,
            )
            box.handle(OwnerMessage("m1", "a", "b", "p2p", "导入中间版技能"))
            box.handle(OwnerMessage("m2", "a", "b", "p2p", "上线 1"))
            box.handle(OwnerMessage("m3", "a", "b", "p2p", "启用 mid_airer@1 7天"))
            _, handlers = build_hub_tools(box)

            # P1-3: Device accepts light write, light stays OFF, readback times out -> ACCEPTED (never speaks "打开")
            backend.mode = "accepted_rb_timeout"
            spoken.clear()
            r_acc = handlers["mid_airer"](None, {"command": "开灯"})
            self.assertIs(r_acc["ok"], True)
            self.assertEqual(r_acc["execution_status"], "ACCEPTED")
            self.assertNotIn("打开", r_acc["speech"])
            self.assertIn("已受理", r_acc["speech"])
            self.assertEqual(spoken, ["已发送开灯指令，设备已受理。"])

            # P2-1: Timeout on 8eb89c5 workflow -> Feishu, VoiceHub AND spoken audio ALL agree on UNKNOWN!
            backend.mode = "write_timeout"
            spoken.clear()
            feishu_msg = box.handle(OwnerMessage("m4", "a", "b", "p2p", "执行 mid_airer 开灯"))
            self.assertIn("状态未确认", feishu_msg)
            self.assertEqual(spoken, ["设备响应超时，当前状态未确认，请先查看设备状态，避免重复操作。"])
