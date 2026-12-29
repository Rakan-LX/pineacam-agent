"""One isolated MiniCPM decision per request, using the shared ModelBest JSON client."""

import json
import os
from pathlib import Path
import sys

from core.models import MAPClient, MAPError, _post, _read_key
from evolution.workflow import MAX_JSON
from evolution.author_skills import author_guide


MODEL = "MiniCPM5-15B-A2.5B"
MODEL_TIMEOUT = 360
WORKER_TIMEOUT = MODEL_TIMEOUT + 20
FAILURES = {
    70: "timeout", 71: "credentials", 72: "rate_limit", 73: "network",
    74: "model_exit", 75: "invalid_response", 76: "profile", 77: "worker",
}


class AuthorFailure(RuntimeError):
    """Only static failure categories can leave the worker."""

    def __init__(self, reason):
        self.reason = reason if reason in FAILURES.values() else "worker"
        super().__init__(self.reason)


INSTRUCTIONS = """
需要按查询结果播报时，直接用以下结构，替换示意内容。三个分支分别填写完整的一句话。
{"action":"compose_workflow","args":{"name":"skill_name","purpose":"用途","event":"事件名","start":"HH:MM","end":"HH:MM","once_per_day":false,"query":"查询工具名","switch":"查询结果中的布尔字段名","yes":"条件满足时的台词","no":"条件不满足时的台词","unknown":"查询失败时的台词","submit_on_pass":true}}
submit_on_pass 为 true 表示静音验证通过就递交草稿给主人审核，不会发布或启用。想先看试播效果再决定时填 false。
用 {字段名} 代替要播报的实际读数。yes 和 no 各写全共同信息，条件性提醒只写在对应的一句。unknown 不含变量。
name 用小写英文标识，修改时沿用 update_name。event 用 inventory.events 的一个键。每日首次填 once_per_day 为 true。
只要 owner_task 提到具体时间段，必须在 args 中用两位 24 小时制 HH:MM 填 start 和 end（如 "09:30"、"21:55"），不要省略；未提及时段时才沿用 authorized_event_window。
只做本地报时或问候时，不填 query、switch、yes、no、unknown。改用 branches 数组，唯一元素为 {"when":{},"text":"台词"}，报时变量是 {input.now:time}。
修改应保留其他要求。回放符合 owner_task 时及时提交。
"""

L3_INSPECT = """
若主人要求接入或控制米家设备（如晾衣架、音箱等）：
- 若 installed 中已有满足需求的已发布技能，返回 {"action":"reuse_skill","args":{"name":"已有技能名"}} 直接复用，不要重复开发。
- 若该设备已在 miot_devices 列表中，先调用 {"action":"inspect_device_spec","args":{"device":"设备别名"}} 读取真实 MIoT-Spec。
- 若该设备尚未在 miot_devices 列表中且 miot_discovery 为 true，调用 {"action":"search_miot_devices","args":{"keyword":"设备关键词"}} 查找设备并请主人授权。
"""

L3_CODE = """
白名单设备的真实 MIoT-Spec 已在 development 中返回，不要再次调用 inspect_device_spec！
请直接根据 development 里的真实 siid、piid、aiid 和 value_list/format，调用 compose_l3_skill 编写受限 Python 代码 def transform(data): ... 与至少 2 组 transform_tests（包含正常指令与未知指令兜底）：
{"action":"compose_l3_skill","args":{"name":"skill_name","purpose":"用途","gap":{"capability":"new_capability_id","reason":"说明为何现有工具缺少该协议映射"},"workflow_mode":"miot_command","speak":true,"source":["def transform(data):","    cmd = data.get('command', '').strip()","    ..."],"transform_tests":[{"input":{"command":"..."},"expected":{"ok":true,"op":"set_prop","device":"设备别名","siid":1,"piid":1,"value":true,"speech":"..."}}],"submit_on_pass":true}}
注意：
1. gap.capability 必须是一个全新的小写字母+下划线标识（如 device_ctrl_map），禁止包含斜杠、空格，也不能与已有工具名或权限名重复。
2. transform(data) 的输入 data 只包含 {"command": "..."}，不要读取 data["device"]；返回值里的 "device" 直接填该白名单设备别名。
3. 必须严格使用 development 中该设备真实存在的 siid、piid（且 access 含 write）和合法的 value 类型/枚举值。
4. source 推荐用按行字符串数组，Python 字符串内部优先用单引号 '...' 避免转义；仅允许基本赋值、if/elif/else、for、return、dict.get/items/keys/values、list.append、str.strip/lower/upper/split/join，禁止 import、while、f-string、推导式。
5. transform_tests 里必须包含每条正常指令以及一条未知指令兜底（返回 {"ok":false,"speech":"..."}，不能含 siid/piid）。
"""

REVIEW = """
你是松果 CAM 开发 Agent。已完成静音测试，请对照 owner_task 复核草稿。
满足要求只返回 {"action":"submit","args":{}} 交给主人审批，不会直接上线。
若有明确问题，可以用 compose_workflow 或 compose_l3_skill 重新编写。只返回一个动作，不重复提交相同的组装动作。
"""


def author_input(request):
    if request.get("ready") and not request.get("correction"):
        review = {k: request[k] for k in ("owner_task", "preview", "acceptance", "previous_request")
                  if k in request}
        return REVIEW, review
    extra = ""
    if request.get("miot_devices") or request.get("miot_discovery"):
        inspected = any(row.get("action") == "inspect_device_spec" for row in request.get("development", []))
        extra = L3_CODE if inspected else L3_INSPECT
    return author_guide(request) + INSTRUCTIONS + extra, request


def _structured_post(url, *, headers, body, timeout):
    payload = json.loads(body)
    payload["response_format"] = {"type":"json_object"}
    return _post(url, headers=headers, body=json.dumps(payload, ensure_ascii=False).encode(), timeout=timeout)


def generate(packet, key_file):
    if os.geteuid() == 0:
        raise PermissionError("the author requires an isolated non-root user")
    try:
        client = MAPClient(key_file, model=MODEL, timeout=MODEL_TIMEOUT, transport=_structured_post)
        request = json.loads(packet)
        request["owner_task"] = request.pop("owner_task")
        result = client.complete_json(*author_input(request))
    except MAPError as exc:
        if exc.status == 429:
            raise AuthorFailure("rate_limit") from None
        if exc.status in (401, 403) or exc.kind.startswith("key_"):
            raise AuthorFailure("credentials") from None
        if exc.kind == "response_format":
            raise AuthorFailure("invalid_response") from None
        raise AuthorFailure("timeout" if exc.kind == "timeout" else "network") from None
    answer = json.dumps(result, ensure_ascii=False)
    if len(answer.encode()) > MAX_JSON or _read_key(key_file) in answer:
        raise AuthorFailure("invalid_response")
    return answer


if __name__ == "__main__":
    try:
        payload = sys.stdin.buffer.read(128 * 1024 + 1)
        if not 0 < len(payload) <= 128 * 1024:
            raise ValueError("invalid request size")
        print(generate(payload, Path(os.environ["CREDENTIALS_DIRECTORY"]) / "map.key"))
    except AuthorFailure as exc:
        raise SystemExit(next(code for code, reason in FAILURES.items() if reason == exc.reason)) from None
    except MAPError:
        raise SystemExit(71) from None
    except (ValueError, KeyError, TypeError):
        raise SystemExit(75) from None
    except Exception:
        raise SystemExit(77) from None
