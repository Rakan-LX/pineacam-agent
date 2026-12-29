"""Offline replay & cryptographic digest verification for L3 skill `airer_ctrl`.

Verifies BOTH archives through the REAL `WorkflowRuntime`, `SkillInbox` and `VoiceHub`:
  1. `v1-board-original/` — exact unmodified board-generated release (SHA-256 verified)
     plus legacy-compatibility safety under the unified `WorkflowRuntime`.
  2. `v2-feedback-fix/`   — upgraded 4-state (`CONFIRMED`/`ACCEPTED`/`FAILED`/`UNKNOWN`)
     workflow asserting REAL returned `execution_status`, `readback` and `speech`.

Zero credentials, zero network calls, zero hardware required.
Run from the repository root:
    python -B docs/demos/l3-airer-ctrl/replay.py
"""

from contextlib import nullcontext
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

DEMO_DIR = Path(__file__).resolve().parent
REPO_ROOT = DEMO_DIR.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.permissions import OwnerBinding, OwnerMessage
from core.scheduler import ActionResult
from core.storage import Store
from evolution import sandbox
from evolution.publisher import Acceptance
from evolution.skill_inbox import SkillInbox
from evolution.workflow import encode, execute
from tools.miot_device import (
    EXEC_ACCEPTED,
    EXEC_CONFIRMED,
    EXEC_FAILED,
    EXEC_UNKNOWN,
    MiotDeviceService,
    SimulatedMiotBackend,
    make_independent_check,
)
from tools.voice_hub import build_hub_tools


def run_transform_portable(source, data):
    """Run transform in Linux OS sandbox on Linux, or bounded AST interpreter elsewhere."""
    if sys.platform == "linux":
        return sandbox.run(source, data)
    fn = sandbox._parse(source)
    return sandbox._Interpreter(data).execute(fn)


def sandbox_patch():
    if sys.platform == "linux":
        return nullcontext()

    def local_run(source, data):
        sandbox.validate(source)
        fn = sandbox._parse(source)
        out = sandbox._Interpreter(data).execute(fn)
        return json.loads(sandbox._json_bytes(out))

    return patch("evolution.sandbox.run", side_effect=local_run)


def verify_archive_digest(folder):
    skill_md = (folder / "SKILL.md").read_text(encoding="utf-8")
    m = re.search(r"-\s*摘要\s+([0-9a-f]{64})", skill_md)
    assert m, f"missing SHA-256 digest in {folder / 'SKILL.md'}"
    declared = m.group(1)
    bundle_raw = (folder / "bundle.json").read_text(encoding="utf-8")
    actual = sha256(bundle_raw.encode("utf-8")).hexdigest()
    assert actual == declared, f"{folder.name} digest mismatch: {actual} != {declared}"
    bundle = json.loads(bundle_raw)
    assert (folder / "workflow.json").read_text(encoding="utf-8") == encode(bundle["workflow"])
    assert (folder / "transform.py").read_text(encoding="utf-8") == bundle["source"]
    assert (folder / "transform-tests.json").read_text(encoding="utf-8") == encode(bundle["transform_tests"])
    return declared, bundle


def _install_bundle(root, spec_entries, bundle, backend):
    store = Store(root / "replay.db", clock=lambda: 1798464000.0)
    profile = {
        "event_window": {"start": "00:00", "end": "23:59", "timezone": "Asia/Shanghai"},
        "miot_devices": spec_entries,
    }
    box = SkillInbox(
        store, OwnerBinding("owner", "chat"), root, profile,
        author=lambda _: json.dumps({"action": "compose_l3_skill", "args": {"bundle": bundle, "submit_on_pass": True}}),
        speak=lambda _: ActionResult("completed", {"accepted": True}),
        miot_backend=backend,
    )
    assert "上线 1" in box.handle(OwnerMessage("m1", "owner", "chat", "p2p", "加载归档技能"))
    assert "发布成功" in box.handle(OwnerMessage("m2", "owner", "chat", "p2p", "上线 1"))
    assert "已启用" in box.handle(OwnerMessage("m3", "owner", "chat", "p2p", f"启用 {bundle['name']}@1 7天"))
    _, handlers = build_hub_tools(box)
    return store, box, handlers[bundle["name"]]


def main():
    spec_entries = json.loads((DEMO_DIR / "airer_spec.json").read_text(encoding="utf-8"))
    v1_dir = DEMO_DIR / "v1-board-original"
    v2_dir = DEMO_DIR / "v2-feedback-fix"

    # 1. Cryptographic SHA-256 digest verification for both v1 and v2 archives
    v1_digest, v1_bundle = verify_archive_digest(v1_dir)
    v2_digest, v2_bundle = verify_archive_digest(v2_dir)
    assert v1_bundle["source"] == v2_bundle["source"], "v2 must keep original model-written transform.py"
    print(f"[OK] v1-board-original SHA-256 verified: {v1_digest}")
    print(f"[OK] v2-feedback-fix   SHA-256 verified: {v2_digest}")

    source = v2_bundle["source"]
    workflow_v2 = v2_bundle["workflow"]
    tests = v2_bundle["transform_tests"]

    # 2. AST & restricted-Python static validation
    sandbox.validate(source)
    mode_note = "Linux nobody:nogroup OS sandbox" if sys.platform == "linux" else "bounded AST interpreter (OS sandbox runs on Linux/board)"
    print(f"[OK] AST & subset validation passed ({mode_note})")

    # 3. Spec-enforcing MIoT service
    miot = MiotDeviceService(spec_entries)
    print(f"[OK] Loaded sanitized MIoT-Spec devices: {miot.aliases()}")

    # 4. Archived transform-tests.json unit tests
    print("\n--- Transform Unit Tests (archived transform-tests.json) ---")
    for idx, case in enumerate(tests, 1):
        actual = run_transform_portable(source, case["input"])
        assert actual == case["expected"], f"case #{idx} mismatch: {actual} != {case['expected']}"
        print(f"  [PASS #{idx}] input={case['input']} -> {actual}")

    # 5. End-to-end v2 replay through REAL WorkflowRuntime + VoiceHub (asserting actual returned fields!)
    class FaultInjectableBackend(SimulatedMiotBackend):
        def __init__(self, devices):
            super().__init__(devices)
            self.mode = "ok"

        def set_prop(self, alias, siid, piid, value):
            if self.mode == "reject":
                return {"ok": False, "error": "device_offline"}
            if self.mode == "silent_mismatch":
                self.log.append({"op": "set_prop", "device": alias, "siid": siid, "piid": piid, "value": value})
                return {"ok": True}
            if self.mode == "accepted_readback_timeout":
                self.log.append({"op": "set_prop", "device": alias, "siid": siid, "piid": piid, "value": value})
                return {"ok": True}
            if self.mode == "timeout_after_exec":
                super().set_prop(alias, siid, piid, value)
                raise TimeoutError("reply timed out after execution")
            if self.mode == "timeout_uncertain":
                raise TimeoutError("request timed out")
            return super().set_prop(alias, siid, piid, value)

        def read_prop(self, alias, siid, piid):
            if self.mode == "accepted_readback_timeout":
                raise TimeoutError("readback timed out")
            return super().read_prop(alias, siid, piid)

    print("\n--- End-to-End v2 Replay Through Real WorkflowRuntime & VoiceHub ---")
    with sandbox_patch(), TemporaryDirectory() as tmp:
        backend = FaultInjectableBackend(miot.devices)
        store, box, voice_tool = _install_bundle(Path(tmp), spec_entries, v2_bundle, backend)
        try:
            # 5a. Normal commands: assert ACTUAL execution_status, readback, and speech
            res_on = voice_tool(None, {"command": "开灯"})
            assert res_on["ok"] is True and res_on["execution_status"] == EXEC_CONFIRMED and res_on["readback"] is True
            assert res_on["speech"] == "晾衣架灯已打开"
            print(f"  cmd='开灯' -> ok={res_on['ok']} | status={res_on['execution_status']} | readback={res_on['readback']} | speech={res_on['speech']}")

            res_up = voice_tool(None, {"command": "上升"})
            assert res_up["ok"] is True and res_up["execution_status"] == EXEC_ACCEPTED and "readback" not in res_up
            assert "已受理" in res_up["speech"] and "正在上升" not in res_up["speech"]
            print(f"  cmd='上升' -> ok={res_up['ok']} | status={res_up['execution_status']} | speech={res_up['speech']}")

            res_down = voice_tool(None, {"command": "下降"})
            assert res_down["ok"] is True and res_down["execution_status"] == EXEC_ACCEPTED and "readback" not in res_down
            assert "已受理" in res_down["speech"] and "正在下降" not in res_down["speech"]
            print(f"  cmd='下降' -> ok={res_down['ok']} | status={res_down['execution_status']} | speech={res_down['speech']}")

            res_off = voice_tool(None, {"command": "关灯"})
            assert res_off["ok"] is True and res_off["execution_status"] == EXEC_CONFIRMED and res_off["readback"] is False
            assert res_off["speech"] == "晾衣架灯已关闭"
            print(f"  cmd='关灯' -> ok={res_off['ok']} | status={res_off['execution_status']} | readback={res_off['readback']} | speech={res_off['speech']}")

            res_bad = voice_tool(None, {"command": "跳舞"})
            assert res_bad["ok"] is False and "execution_status" not in res_bad
            print(f"  cmd='跳舞' -> ok={res_bad['ok']} | speech={res_bad['speech']}")

            # 5b. Fault injection through real WorkflowRuntime (zero hardcoded prints!)
            print("\n--- Fault & Edge-Case Replay Through Real WorkflowRuntime ---")

            backend.mode = "reject"
            out = voice_tool(None, {"command": "开灯"})
            assert out["ok"] is False and out["execution_status"] == EXEC_FAILED and out["error"] == "device_offline"
            assert "已打开" not in out["speech"] and backend.state["airer"][(3, 1)] is False
            print(f"  [explicit_failure]          -> ok={out['ok']} | status={out['execution_status']} | err={out['error']} | speech={out['speech']}")

            backend.mode = "silent_mismatch"
            out = voice_tool(None, {"command": "开灯"})
            assert out["ok"] is False and out["execution_status"] == EXEC_FAILED and out["error"] == "state_mismatch"
            assert "已打开" not in out["speech"] and backend.state["airer"][(3, 1)] is False
            print(f"  [silent_state_mismatch]     -> ok={out['ok']} | status={out['execution_status']} | err={out['error']} | speech={out['speech']}")

            backend.mode = "accepted_readback_timeout"
            out = voice_tool(None, {"command": "开灯"})
            assert out["ok"] is True and out["execution_status"] == EXEC_ACCEPTED and "readback" not in out
            assert "已打开" not in out["speech"] and "已受理" in out["speech"]
            print(f"  [accepted_readback_timeout] -> ok={out['ok']} | status={out['execution_status']} | speech={out['speech']}")

            backend.mode = "timeout_after_exec"
            out = voice_tool(None, {"command": "开灯"})
            assert out["ok"] is True and out["execution_status"] == EXEC_CONFIRMED and out["readback"] is True
            assert out["speech"] == "晾衣架灯已打开" and backend.state["airer"][(3, 1)] is True
            print(f"  [timeout_after_exec]        -> ok={out['ok']} | status={out['execution_status']} | readback={out['readback']} | speech={out['speech']}")

            backend.mode = "timeout_uncertain"
            out = voice_tool(None, {"command": "上升"})
            assert out["ok"] is False and out["execution_status"] == EXEC_UNKNOWN
            assert "避免重复操作" in out["speech"]
            print(f"  [motor_timeout_unknown]     -> ok={out['ok']} | status={out['execution_status']} | speech={out['speech']}")
        finally:
            store.close()

    # 6. Legacy v1-board-original compatibility through REAL WorkflowRuntime (Feishu + VoiceHub)
    print("\n--- Legacy v1-board-original Compatibility Under Unified WorkflowRuntime ---")
    with sandbox_patch(), TemporaryDirectory() as tmp:
        backend = FaultInjectableBackend(miot.devices)
        store, box, voice_v1 = _install_bundle(Path(tmp), spec_entries, v1_bundle, backend)
        try:
            backend.mode = "reject"
            feishu_fail = box.handle(OwnerMessage("l4", "owner", "chat", "p2p", "执行 airer_ctrl 开灯"))
            voice_fail = voice_v1(None, {"command": "开灯"})
            assert "执行失败" in feishu_fail and "打开" not in feishu_fail
            assert voice_fail["ok"] is False and voice_fail["execution_status"] == EXEC_FAILED
            print(f"  [v1_reject]  -> feishu={feishu_fail.splitlines()[0]} | voice_status={voice_fail['execution_status']}")

            backend.mode = "timeout_uncertain"
            feishu_to = box.handle(OwnerMessage("l5", "owner", "chat", "p2p", "执行 airer_ctrl 上升"))
            voice_to = voice_v1(None, {"command": "上升"})
            assert "状态未确认" in feishu_to and "上升" not in feishu_to
            assert voice_to["ok"] is False and voice_to["execution_status"] == EXEC_UNKNOWN
            print(f"  [v1_timeout] -> feishu={feishu_to.splitlines()[0]} | voice_status={voice_to['execution_status']}")
        finally:
            store.close()

    # 7. Independent black-box acceptance gate
    gate = make_independent_check(miot)
    probe = Acceptance(
        name="airer_ctrl",
        digest=v2_digest,
        owner_text="offline replay",
        run_workflow=lambda event, state, tool: execute(
            workflow_v2, event, state, tool, lambda p: run_transform_portable(source, p), timeout=3
        ),
        run_transform=lambda payload: run_transform_portable(source, payload),
    )
    assert gate(probe) is True, "independent negative probe gate failed"
    print("\n[OK] Independent black-box acceptance gate passed (unseen invalid & empty commands safely rejected).")
    print("\nALL L3 OFFLINE REPLAY & DIGEST CHECKS PASSED.")


if __name__ == "__main__":
    main()
