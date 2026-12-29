"""Data-only tools chosen by the author. No device or publication access."""

from dataclasses import asdict
import re

from evolution.workflow import identifier, require, shape, text


GUIDE = """
你是松果 CAM 开发 Agent。按 owner_task 要求亲自编写、测试、修正并提交待审批的门磁技能。
只返回一个 JSON 动作 {"action":"动作名","args":{}}。直接执行动作，不要说明计划。
inventory 中所有事件和工具已经接入并可用于静音测试。authorized_event_window 是允许的可用上限；主人指定了具体时段时，必须用 start 和 end 严格填写主人要求的时段。
contact_entry_opened 是开门，contact_entry_closed 是关门。门磁无法区分身份和方向。当前时间来自事件自身。
development 是已经完成的工作，correction 是要修正的问题。不要重复已完成的动作。最多10轮，留一轮提交。
自主选择本轮需要的动作，顺序由你决定。不能执行命令、读写文件、接触凭据、批准或发布。
"""


def author_guide(request):
    """Describe available operations. The model chooses the next action."""
    evidence = request.get("development", [])
    helpers = []
    if not any("available" in row for row in evidence):
        helpers.append("discover_capabilities 查能力，args.name 是 inventory 里的一个工具名或事件名。")
    if not any("example" in row for row in evidence):
        helpers.append("find_examples 找语法范例，args.topic 可选 time、guard、field。")
    if request.get("miot_discovery"):
        helpers.append("search_miot_devices 在主人米家账号下按关键词查找待授权的非安防设备，args.keyword 填设备关键词（如 晾衣架）。")
    if request.get("miot_devices") and not any(row.get("action") == "inspect_device_spec" for row in evidence):
        helpers.append("inspect_device_spec 查白名单米家设备 MIoT-Spec 协议，args.device 填设备别名。")
    if not any(request.get("acceptance", {}).values()):
        helpers.append("design_tests 可登记固定台词片段，args.contains 为必说短语数组，args.excludes 为禁用短语数组。不要登记动态数值。")
    if request.get("correction") and (not evidence or evidence[-1].get("action") != "diagnose_and_fix"):
        helpers.append("diagnose_and_fix 诊断上次错误，args 为空对象。")
    helpers.append("compose_workflow 编写或重写 L2 草稿并静音试播，args 见下文。")
    if request.get("miot_devices"):
        helpers.append("compose_l3_skill 当缺少高层设备控制能力时，编写受限 Python transform 代码与自测并在沙箱静音验证。")
    if request.get("installed"):
        helpers.append("reuse_skill 当 installed 里已有满足需求的已发布技能时，直接复用，args.name 填已有技能名。")
    if request.get("ready"):
        helpers.append('台词或测试正确时返回 {"action":"submit","args":{}} 提交已回放的草稿。')
    helpers.append("仅当主人未说明必要条件或确实缺少接口时，用 ask_owner，args.question 写具体问题。")
    return GUIDE + "\n".join(helpers)


EXAMPLES = {
    "guard": {"when": {"ok": True}, "text": "结果为{field}。"},
    "time": {"query": "", "branches": [{"when": {}, "text": "现在是{input.now:time}。"}]},
    "field": {"when": {}, "text": "结果为{field}。"},
}


def compose(args, site):
    """Compile an agent-chosen query and conditional utterances into ordinary L2 calls."""
    if args.keys() == {"draft"}:
        return args["draft"]
    switch = None
    if "switch" in args:
        # Shorthand for a nullable boolean reading. The author supplies the
        # source, field, event, and every line. Keep the normal validator.
        args = dict(args)
        switch = identifier(args.pop("switch"))
        require("branches" not in args and all(k in args for k in ("yes", "no", "unknown")),
                "switch 需要 yes、no、unknown 三句完整台词，和 branches 二选一")
        args["branches"] = [
            {"when": {switch: True}, "text": args.pop("yes")},
            {"when": {switch: False}, "text": args.pop("no")},
            {"when": {}, "text": args.pop("unknown")},
        ]
    allowed = {"name","event","branches","start","end","once_per_day","query","purpose"}
    extra = sorted(args.keys() - allowed)
    require(not extra, f"请移除不支持的字段 {extra}。台词只放在 branches 的 text 中。")
    shape(args, ("name", "event", "branches"), allowed)
    window = asdict(site.window)
    for key in ("start","end"):
        if args.get(key) is not None:
            window[key] = args[key]
    calls = []
    fields = set()
    uses_values = any(isinstance(b, dict) and (b.get("when") or
                      "{" in str(b.get("text","")).replace("{input.now:time}", ""))
                      for b in args["branches"]) if isinstance(args["branches"], list) else False
    if args.get("query"):
        require(uses_values, "当前台词和条件完全不需要查询结果。请省略 query，避免无关联网。")
        require(type(args["query"]) is str, "query 只填工具名")
        name = identifier(args["query"].strip().removesuffix("()"))
        tool = site.catalog.tools.get(name)
        require(tool is not None and tool.contract.get("args") == {}, "query must name a registered zero-argument data tool")
        if switch is not None:
            field_type = tool.contract["result"].get(switch, "")
            require(isinstance(field_type, str) and field_type.startswith("boolean"),
                    "switch 只填查询结果中的布尔字段名")
        fields = set(tool.contract["result"])
        calls.append({"run": f"data = {name}()"})

    def substitute(match):
        field = match[1]
        if field == "input.now:time":
            return match[0]
        require(field in fields, "unknown speech field. Use a result field of query or input.now:time")
        return "{data." + field + "}"

    require(isinstance(args["branches"], list) and 1 <= len(args["branches"]) <= 7, "expected branches list")
    selectors, fallback = [], None
    for branch in args["branches"]:
        shape(branch, ("text",), ("when",))
        guard = branch.get("when", {})
        require(type(guard) is dict and guard.keys() <= fields, "when must be a map of query field names to values")
        parts = []
        for key, value in guard.items():
            require(value is None or type(value) in (str,int,float,bool), "invalid field comparison")
            parts.append(f"data.{identifier(key)} == {value!r}")
        phrase = text(branch["text"], 240, "utterance")
        require(not re.search(r"[{}]", re.sub(r"\{([^{}]+)\}", "", phrase)), "invalid field placeholder")
        phrase = re.sub(r"\{([^{}]+)\}", substitute, phrase)
        call = {"run": f"speak(text=f{phrase!r})"}
        if parts:
            condition = " and ".join(parts)
            selectors.append(f"({condition})")
            call["when"] = "data is not None and " + condition
            calls.append(call)
        else:
            require(fallback is None, "只能有一项空条件作为兜底")
            fallback = call
    if fallback:
        if selectors:
            fallback["when"] = "data is None or not (" + " or ".join(selectors) + ")"
        calls.append(fallback)
    purpose = text(args.get("purpose", "根据约定的门磁事件播报。"), 200, "purpose")
    return {"name": identifier(args["name"]), "skill": "用途：" + purpose,
            "workflow": {"events":[args["event"]], "window":window, "calls":calls,
                         "once_per_day":args.get("once_per_day",False)}}


def _miot_command_workflow(speak):
    """Build a declarative L3 workflow that reflects the actual MIoT device execution result."""
    ref = lambda *path: {"$ref": list(path)}
    set_step = {
        "op": "tool", "name": "miot_set_prop",
        "args": {"device": ref("vars", "plan", "device"), "siid": ref("vars", "plan", "siid"),
                 "piid": ref("vars", "plan", "piid"), "value": ref("vars", "plan", "value")},
        "save": "device_reply",
    }
    act_step = {
        "op": "tool", "name": "miot_call_action",
        "args": {"device": ref("vars", "plan", "device"), "siid": ref("vars", "plan", "siid"),
                 "aiid": ref("vars", "plan", "aiid"), "in_args": ref("vars", "plan", "in_args")},
        "save": "device_reply",
    }
    dispatch = {
        "op": "if",
        "when": {"eq": [ref("vars", "plan", "op"), "set_prop"]},
        "then": [set_step],
        "else": [act_step],
    }
    device_ok = {
        "and": [
            {"eq": [ref("vars", "device_reply", "status"), "completed"]},
            {"exists": ["vars", "device_reply", "value", "ok"]},
            {"eq": [ref("vars", "device_reply", "value", "ok"), True]},
        ]
    }
    device_accepted = {
        "and": [
            {"exists": ["vars", "device_reply", "value", "execution_status"]},
            {"eq": [ref("vars", "device_reply", "value", "execution_status"), "ACCEPTED"]},
        ]
    }
    device_unknown = {
        "and": [
            {"exists": ["vars", "device_reply", "value", "execution_status"]},
            {"eq": [ref("vars", "device_reply", "value", "execution_status"), "UNKNOWN"]},
        ]
    }
    accepted_outcome = {
        "ok": True,
        "execution_status": "ACCEPTED",
        "speech": "已发送控制指令，设备已受理。",
    }
    unknown_outcome = {
        "ok": False,
        "execution_status": "UNKNOWN",
        "error": ref("vars", "device_reply", "reason"),
        "speech": "设备响应超时，当前状态未确认，请先查看设备状态，避免重复操作。",
    }
    fail_outcome = {
        "ok": False,
        "execution_status": "FAILED",
        "error": ref("vars", "device_reply", "reason"),
        "speech": "设备控制失败，请稍后再试。",
    }
    resolve_ok = {
        "op": "if",
        "when": device_accepted,
        "then": [{"op": "let", "save": "outcome", "value": accepted_outcome}],
        "else": [{"op": "let", "save": "outcome", "value": ref("vars", "plan")}],
    }
    resolve_non_ok = {
        "op": "if",
        "when": device_unknown,
        "then": [{"op": "let", "save": "outcome", "value": unknown_outcome}],
        "else": [{"op": "let", "save": "outcome", "value": fail_outcome}],
    }
    resolve_device = {
        "op": "if",
        "when": device_ok,
        "then": [resolve_ok],
        "else": [resolve_non_ok],
    }
    steps = [
        {"op": "transform", "args": {"command": ref("input", "command")}, "save": "plan"},
        {
            "op": "if",
            "when": {"eq": [ref("vars", "plan", "ok"), True]},
            "then": [dispatch, resolve_device],
            "else": [{"op": "let", "save": "outcome", "value": ref("vars", "plan")}],
        },
    ]
    if speak:
        steps.append({
            "op": "if",
            "when": {"and": [{"exists": ["vars", "outcome", "speech"]},
                             {"not": {"eq": [ref("vars", "outcome", "speech"), ""]}},
                             {"not": {"eq": [ref("vars", "outcome", "speech"), None]}}]},
            "then": [{"op": "tool", "name": "speak",
                      "args": {"text": ref("vars", "outcome", "speech")}, "save": "spoken"}],
            "else": [],
        })
    return {"events": ["manual"], "steps": steps, "result": ref("vars", "outcome")}


def compose_l3(args, site):
    """Compile an L3 candidate (full bundle or miot_command shorthand) with zero hardcoded device logic."""
    if args.keys() == {"bundle"}:
        return args["bundle"]
    allowed = {"name", "purpose", "gap", "source", "transform_tests", "workflow", "tests",
               "workflow_mode", "speak"}
    extra = sorted(args.keys() - allowed)
    require(not extra, f"请移除不支持的 L3 字段 {extra}")
    shape(args, ("name", "purpose", "gap", "source", "transform_tests"), allowed)
    name = identifier(args["name"])
    purpose = text(args["purpose"], 200, "purpose")
    gap = args["gap"]
    shape(gap, ("capability", "reason"))
    raw_source = args["source"]
    if isinstance(raw_source, list) and all(isinstance(line, str) for line in raw_source):
        raw_source = "\n".join(raw_source)
    source = text(raw_source, 6000, "transform source")
    t_tests = args["transform_tests"]
    require(isinstance(t_tests, list) and len(t_tests) >= 2, "transform_tests 至少需要 2 组不同输入")
    if "workflow" in args and "tests" in args:
        workflow = args["workflow"]
        tests = args["tests"]
    else:
        require(args.get("workflow_mode", "miot_command") == "miot_command",
                "请提供 workflow 与 tests，或使用 workflow_mode='miot_command'")
        require(site.miot is not None, "当前站点未配置白名单米家设备")
        speak = bool(args.get("speak", True))
        workflow = _miot_command_workflow(speak)
        tests = []
        for case in t_tests:
            shape(case, ("input", "expected"))
            inp = case["input"]
            exp = case["expected"]
            require(type(inp) is dict and "command" in inp, "miot_command 模式下 transform_tests 输入须含 command")
            require(type(exp) is dict and "ok" in exp, "miot_command 模式下 transform_tests 预期输出须含 ok")
            calls = []
            if exp.get("ok") is True:
                op = exp.get("op")
                require(op in ("set_prop", "call_action"), "ok 为 true 时 op 必须是 set_prop 或 call_action")
                if op == "set_prop":
                    shape(exp, ("ok", "op", "device", "siid", "piid", "value"), ("speech",))
                    site.miot.validate_write(exp["device"], exp["siid"], exp["piid"], exp["value"])
                    calls.append({
                        "name": "miot_set_prop",
                        "args": {"device": exp["device"], "siid": exp["siid"],
                                 "piid": exp["piid"], "value": exp["value"]},
                        "reply": {"status": "completed", "value": {"ok": True}, "reason": None},
                    })
                else:
                    shape(exp, ("ok", "op", "device", "siid", "aiid", "in_args"), ("speech",))
                    site.miot.validate_action(exp["device"], exp["siid"], exp["aiid"], exp["in_args"])
                    calls.append({
                        "name": "miot_call_action",
                        "args": {"device": exp["device"], "siid": exp["siid"],
                                 "aiid": exp["aiid"], "in_args": exp["in_args"]},
                        "reply": {"status": "completed", "value": {"ok": True, "out": []}, "reason": None},
                    })
            if speak and exp.get("speech"):
                calls.append({
                    "name": "speak",
                    "args": {"text": exp["speech"]},
                    "reply": {"status": "completed", "value": {"accepted": True}, "reason": None},
                })
            tests.append({
                "input": {"kind": "manual", "command": inp["command"]},
                "expected": exp,
                "calls": calls,
            })
    return {
        "name": name,
        "level": 3,
        "description": "用途：" + purpose,
        "gap": {"capability": identifier(gap["capability"]), "reason": text(gap["reason"], 600, "gap reason")},
        "source": source,
        "transform_tests": t_tests,
        "workflow": workflow,
        "tests": tests,
    }


class Development:
    def __init__(self, site, preview, *, preview_l3=None):
        self.site = site
        self.preview = preview
        self.preview_l3 = preview_l3
        self.rules = {"contains": [], "excludes": []}
        self.last_error = None
        self.history = []

    def evidence(self):
        """Give the model lookup results without repeating requests or full inventory entries."""
        evidence = []
        for item in self.history:
            result = item["result"]
            if item["action"] == "discover_capabilities":
                key = "unavailable" if result.get("available") is False else "available"
                evidence.append({key: item["args"]["name"]})
            elif item["action"] == "find_examples":
                evidence.append({"example": item["args"].get("topic", "all"), "sample": result})
            else:
                evidence.append(item)
        return evidence

    def check(self, preview):
        speech = " ".join(preview[1])
        for key, values in self.rules.items():
            for value in values:
                if "{input.now:time}" in value:
                    hour, minute = map(int, preview[0].split()[0].split(":"))
                    phrase = f"{hour}点" + (f"{minute:02d}分" if minute else "")
                    value = value.replace("{input.now:time}", phrase)
                require((value in speech) == (key == "contains"),
                        f"speech mismatch: {key} {value!r}, actual {speech[:200]!r}")
        return preview

    def call(self, action, args):
        require(type(args) is dict, "expected skill arguments")
        if action == "discover_capabilities":
            inventory = self.site.catalog.inventory()
            name = args.get("name")
            require(type(name) is str, "expected a name")
            if name in inventory["events"]:
                return {"event": name, "permission": inventory["events"][name],
                        "limit": "contact state only, no identity or direction"}
            for tool in inventory["tools"]:
                if tool["name"] == name:
                    return tool
            return {"available": False}
        if action == "inspect_device_spec":
            require(self.site.miot is not None, "no whitelisted miot devices configured")
            device = args.get("device")
            require(type(device) is str, "expected device alias")
            return self.site.miot.spec_of(device)
        if action == "find_examples":
            topic = args.get("topic")
            require(topic is None or isinstance(topic, str), "expected a topic name")
            # Free-form searches get the complete, small syntax reference.
            return EXAMPLES.get(topic, EXAMPLES)
        if action == "design_tests":
            require(args and args.keys() <= self.rules.keys(), "unknown speech test")
            updated = {}
            for key, old in self.rules.items():
                values = args.get(key, [])
                require(type(values) is list and all(type(v) is str and v.strip()
                        and len(v) <= 80 for v in values), "invalid speech test")
                require(not any(re.search(r"[{}]", v.replace("{input.now:time}", "")) for v in values),
                        "只登记固定短语，不能把字段名当成实际播报内容")
                updated[key] = list(dict.fromkeys(old + values))
            require(1 <= sum(map(len, updated.values())) <= 12 and
                    not set(updated["contains"]).intersection(updated["excludes"]),
                    "empty, conflicting or excessive tests")
            self.rules = updated
            return self.rules
        if action == "compose_workflow":
            event, speech = self.check(self.preview(args["draft"]))
            return {"event": event, "speech": speech, "simulated": True}
        if action == "compose_l3_skill":
            require(self.preview_l3 is not None, "L3 preview unavailable")
            cases = self.preview_l3(args["bundle"])
            return {"level": 3, "cases": cases, "simulated": True}
        if action == "diagnose_and_fix":
            return {"failure": self.last_error, "tests": self.rules}
        raise ValueError("unknown development skill")
