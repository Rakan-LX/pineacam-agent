#!/usr/local/bin/python3 -I
"""BotMux Remote Runner. Only trusted Feishu references cross the private socket."""

import json
import os
from pathlib import Path
import socket
import sys
from time import monotonic

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.delivery_runner import DeliveryRunner, HostContext, _failure, _frame, serve


SOCKET = "/run/pineacam-skills/owner.sock"
_STAGES = {
    "preparing": "正在检查这台设备能做什么",
    "generating": "正在按你的要求准备方案",
    "waiting": "还在准备，不用重复发送",
    "checking": "正在检查需要哪些权限，并模拟运行一次",
    "revising": "检查没通过，正在修改",
    "staging": "模拟完成，正在保存草稿",
}
_SKILLS = {"discover_capabilities": "能力查询", "find_examples": "开发范例",
           "design_tests": "验收用例", "compose_workflow": "草稿静音回放",
           "diagnose_and_fix": "修复诊断", "search_miot_devices": "查找米家设备",
           "inspect_device_spec": "设备协议查询",
           "compose_l3_skill": "L3代码编写与沙箱验证", "reuse_skill": "复用已有技能"}


def _progress_line(frame):
    # Never pass through arbitrary model output, diagnostics or terminal control bytes.
    if (not isinstance(frame, dict) or frame.keys() != {"stage", "elapsed"}
            or type(frame["stage"]) is not str or frame["stage"] not in (_STAGES | _SKILLS)
            or type(frame["elapsed"]) is not int or not 0 <= frame["elapsed"] <= 86400):
        raise ValueError("invalid skill progress")
    if frame["stage"] in _SKILLS:
        return f'| 能力 | 当前状态 |\n| --- | --- |\n| {_SKILLS[frame["stage"]]} | ✅ 已执行 |\n'
    return f'{frame["elapsed"]} 秒 · {_STAGES[frame["stage"]]}。\n'


def submit(reference):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.settimeout(60)
        channel.connect(SOCKET)
        channel.sendall(json.dumps(reference).encode("ascii") + b"\n")
        with channel.makefile("rb") as stream:
            while True:
                line = stream.readline(64000)
                if not line.endswith(b"\n"):
                    raise ValueError("incomplete skill response")
                result = json.loads(line)
                yield result
                if isinstance(result, str):
                    return


class SkillRunner(DeliveryRunner):
    provider = "pineacam-agent"
    session_prefix = "skills"

    def _turn(self, command):
        request_id = command["requestId"]
        reference = self._owner_reference(command)
        if not reference or self._status != "ready" or self._close_only:
            yield _failure(request_id, "forbidden", "请由配对主人在飞书私聊中操作。")
            return
        self._status = "busy"
        try:
            yield self._status_frame(request_id)
            started = monotonic()
            stream = self._submit(reference)
            streamed = False
            for event in (stream,) if isinstance(stream, str) else stream:
                if isinstance(event, str) and event.strip():
                    answer = event
                    break
                yield _frame("progress", turnId=reference["message_id"], content=_progress_line(event))
                streamed = True
            else:
                raise ValueError("missing skill response")
            if streamed:
                answer = f"本次处理用时 {int(monotonic() - started)} 秒。\n" + answer
        except PermissionError:
            answer = "只接受配对主人近期发送的未编辑纯文字私聊。没有变更。"
        except (OSError, ValueError, RecursionError):
            answer = "技能服务暂时无法应答。请稍后发送「技能状态」核对结果。"
        finally:
            self._status = "ready"
        yield _frame("final", turnId=reference["message_id"], content=answer, state=dict(self._state))


if __name__ == "__main__":
    try:
        context = HostContext.from_env(os.environ)
        serve(sys.stdin.buffer, sys.stdout.buffer, SkillRunner(context, submit=submit))
    except (OSError, ValueError, KeyError, RecursionError):
        raise SystemExit("无法建立已配对的技能私聊通道。") from None
