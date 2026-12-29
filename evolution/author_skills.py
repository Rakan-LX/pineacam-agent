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
    if not any(request.get("acceptance", {}).values()):
        helpers.append("design_tests 可登记固定台词片段，args.contains 为必说短语数组，args.excludes 为禁用短语数组。不要登记动态数值。")
    if request.get("correction") and (not evidence or evidence[-1].get("action") != "diagnose_and_fix"):
        helpers.append("diagnose_and_fix 诊断上次错误，args 为空对象。")
    helpers.append("compose_workflow 编写或重写草稿并静音试播，args 见下文。")
    if request.get("ready"):
        helpers.append('台词正确时返回 {"action":"submit","args":{}} 提交已回放的草稿。')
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


class Development:
    def __init__(self, site, preview):
        self.site = site
        self.preview = preview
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
        if action == "diagnose_and_fix":
            return {"failure": self.last_error, "tests": self.rules}
        raise ValueError("unknown development skill")
