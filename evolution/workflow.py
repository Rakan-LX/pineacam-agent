"""Bounded JSON workflow language shared by quarantine and the runtime."""

from datetime import datetime
import json
import math
import re
from time import monotonic

from core.windows import DailyWindow


class EvolutionError(ValueError):
    """A validation or execution failure with a bounded diagnostic."""


class BackendUnavailable(EvolutionError):
    """No approved pure computation interpreter is available."""


MAX_CASES = 6
MAX_CALLS = 8
MAX_STEPS = 32
MAX_JSON = 48 * 1024
_IDENT = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")
_RESERVED = {"con", "nul", "prn", "aux"} | {f"{p}{i}" for p in ("com", "lpt") for i in range(10)}
_MISSING = object()


def require(condition, message):
    if not condition:
        raise EvolutionError(message)


def identifier(value):
    require(type(value) is str and _IDENT.fullmatch(value) and value not in _RESERVED,
            "expected a lowercase capability or field identifier")
    return value


def shape(value, required, optional=()):
    require(type(value) is dict, f"expected an object with fields {', '.join(required)}")
    missing = sorted(set(required) - value.keys())
    extra = value.keys() - set(required) - set(optional)
    if missing or extra:
        details = [f"missing {', '.join(missing)}"] if missing else []
        if extra:
            details.append(f"{len(extra)} unknown field(s)")
        raise EvolutionError(f"expected fields {', '.join(required)} ({', '.join(details)})")
    return value


def text(value, limit, label):
    require(type(value) is str and 0 < len(value) <= limit and bool(value.strip()), f"invalid {label}")
    return value


def encode(value):
    pending = [(value, 0)]
    nodes = 0
    characters = 0
    while pending:
        item, depth = pending.pop()
        nodes += 1
        require(nodes + len(pending) <= 4096 and depth <= 16, "JSON structure exceeds limits")
        if type(item) is dict:
            require(len(item) <= 128 and all(type(key) is str and len(key) <= 128 for key in item),
                    "invalid JSON object keys")
            characters += sum(map(len, item))
            pending.extend((v, depth + 1) for v in item.values())
        elif type(item) is list:
            require(len(item) <= 512, "JSON array exceeds limits")
            pending.extend((v, depth + 1) for v in item)
        elif type(item) is str:
            characters += len(item)
        elif type(item) is int:
            require(item.bit_length() <= 53, "JSON integer exceeds limits")
        elif type(item) is float:
            require(math.isfinite(item), "JSON number must be finite")
        else:
            require(item is None or type(item) is bool, "expected plain JSON data")
        require(characters <= MAX_JSON, "JSON string budget exceeded")
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
                             allow_nan=False)
        require(len(encoded.encode("utf-8")) <= MAX_JSON, "JSON byte budget exceeded")
    except UnicodeError:
        raise EvolutionError("invalid Unicode in JSON data") from None
    return encoded


def clone(value):
    return json.loads(encode(value))


def _path(value):
    require(type(value) is list and 2 <= len(value) <= 8 and value[0] in ("input", "state", "vars"),
            "reference must start with input, state or vars")
    for segment in value[1:]:
        require(
            (type(segment) is str and 0 < len(segment) <= 128)
            or (type(segment) is int and 0 <= segment < 512),
            "invalid reference segment",
        )


def _check_expression(value):
    if type(value) is list:
        for child in value:
            _check_expression(child)
    elif type(value) is dict:
        if "$ref" in value:
            shape(value, ("$ref",))
            _path(value["$ref"])
        else:
            require(not any(key.startswith("$") for key in value), "unknown expression operator")
            for child in value.values():
                _check_expression(child)


def _speech_parts(step):
    """Only speak(text=...) may interpolate, and only from bounded JSON paths."""
    args = step["args"]
    if step.get("name") != "speak" or type(args) is not dict:
        return None
    template = args.get("text")
    if type(template) is not dict or "$text" not in template:
        return None
    shape(args, ("text",))
    parts = shape(template, ("$text",))["$text"]
    require(type(parts) is list and 1 <= len(parts) <= 16, "expected 1 to 16 speech parts")
    for part in parts:
        if type(part) is str:
            continue
        require(type(part) is dict and len(part) == 1 and ("$ref" in part or "$time" in part),
                "speech parts must be text, fields or times")
        _path(next(iter(part.values())))
    return parts


def _spoken_time(value):
    # Interval timestamps already carry the local offset of the requested location.
    require(type(value) is str and len(value) <= 48, "guard missing times with is not None")
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        raise EvolutionError("expected an ISO timestamp for :time") from None
    require(instant.tzinfo is not None, "expected a timestamp with a UTC offset")
    return f"{instant.hour}点" + (f"{instant.minute:02d}分" if instant.minute else "")


def _render_speech(parts, lookup):
    words = []
    for part in parts:
        if type(part) is str:
            words.append(part)
        elif "$time" in part:
            words.append(_spoken_time(lookup(part["$time"])))
        else:
            value = lookup(part["$ref"])
            require(type(value) in (str, int, float), "speech field missing or not a string or number")
            words.append(str(value))
    require(sum(map(len, words)) <= 160, "spoken sentence exceeds 160 characters")
    return "".join(words)


def _check_condition(value):
    require(type(value) is dict and len(value) == 1, "expected one condition operator")
    operator, args = next(iter(value.items()))
    if operator == "exists":
        _path(args)
    elif operator == "not":
        _check_condition(args)
    elif operator in ("and", "or"):
        require(type(args) is list and 1 <= len(args) <= 8, "invalid boolean operands")
        for child in args:
            _check_condition(child)
    else:
        require(operator in ("eq", "gt", "gte", "lt", "lte") and type(args) is list and len(args) == 2,
                "unsupported comparison or invalid operands")
        for child in args:
            _check_expression(child)


def inspect_workflow(workflow, catalog, level):
    """Validate the whole tree and return its actual capability set."""
    encode(workflow)
    shape(workflow, ("events", "steps", "result"), ("window", "once_per_day"))
    if "once_per_day" in workflow:
        require(type(workflow["once_per_day"]) is bool and "window" in workflow,
                "once_per_day requires a boolean and a window with timezone")
    if "window" in workflow:
        args = shape(workflow["window"], ("start", "end", "timezone"))
        try:
            DailyWindow(**args)
        except ValueError as error:
            raise EvolutionError("invalid workflow time window") from error
    events = workflow["events"]
    require(type(events) is list and len(events) <= 8, "invalid event subscriptions")
    capabilities = set()
    for event in events:
        identifier(event)
        require(event in catalog.events, "unknown event subscription")
        if catalog.events[event] is not None:
            capabilities.add(catalog.events[event])
    require(len(set(events)) == len(events), "duplicate event subscription")

    counts = {"step": 0, "tool": 0, "transform": 0}

    def check_steps(steps):
        require(type(steps) is list and len(steps) <= MAX_STEPS, "invalid workflow steps")
        for step in steps:
            require(type(step) is dict, "invalid workflow step")
            kind = step.get("op")
            counts["step"] += 1
            require(counts["step"] <= MAX_STEPS, "workflow step budget exceeded")
            if kind == "if":
                shape(step, ("op", "when", "then"), ("else",))
                _check_condition(step["when"])
                check_steps(step["then"])
                check_steps(step.get("else", []))
            elif kind in ("tool", "transform"):
                keys = ("op", "name", "args", "save") if kind == "tool" else ("op", "args", "save")
                shape(step, keys)
                identifier(step["save"])
                if _speech_parts(step) is None:
                    _check_expression(step["args"])
                counts[kind] += 1
                require(counts["tool"] + counts["transform"] <= MAX_CALLS, "call budget exceeded")
                if kind == "tool":
                    tool = catalog.tools.get(identifier(step["name"]))
                    require(tool is not None, "unknown tool")
                    capabilities.add(tool.capability)
            elif kind in ("let", "set"):
                target = "save" if kind == "let" else "key"
                shape(step, ("op", target, "value"))
                identifier(step[target])
                _check_expression(step["value"])
            else:
                raise EvolutionError("unknown workflow step")

    check_steps(workflow["steps"])
    _check_expression(workflow["result"])
    require((counts["transform"] > 0) == (level == 3), "transform is required only for L3")
    return frozenset(capabilities)


def execute(workflow, data, prior, call_tool, transform, *, timeout=10.0):
    """Interpret validated JSON; adapters and input provenance belong to the platform."""
    encode({"input": data, "state": prior})
    context = {"input": clone(data), "state": clone(prior), "vars": {}}
    deadline = monotonic() + timeout
    step_index = 0

    def lookup(path):
        value = context[path[0]]
        for segment in path[1:]:
            if type(value) is dict and type(segment) is str:
                value = value.get(segment, _MISSING)
            elif type(value) is list and type(segment) is int and segment < len(value):
                value = value[segment]
            else:
                return _MISSING
        return value

    def expression(value):
        if type(value) is list:
            return [expression(item) for item in value]
        if type(value) is dict:
            if "$ref" in value:
                item = lookup(value["$ref"])
                require(item is not _MISSING, "reference is missing")
                return item
            return {key: expression(item) for key, item in value.items()}
        return value

    def condition(value):
        operator, args = next(iter(value.items()))
        if operator == "exists":
            return lookup(args) is not _MISSING
        if operator == "not":
            return not condition(args)
        if operator == "and":
            return all(condition(item) for item in args)
        if operator == "or":
            return any(condition(item) for item in args)
        left, right = map(expression, args)
        if operator == "eq":
            return encode(left) == encode(right)
        require(type(left) in (int, float) and type(right) in (int, float),
                "ordered comparisons take numbers")
        if operator == "gt":
            return left > right
        if operator == "gte":
            return left >= right
        if operator == "lt":
            return left < right
        return left <= right

    def run_steps(steps):
        nonlocal step_index
        for step in steps:
            require(monotonic() < deadline, "workflow deadline exceeded")
            step_index += 1
            kind = step["op"]
            if kind == "if":
                run_steps(step["then"] if condition(step["when"]) else step.get("else", []))
            elif kind == "set":
                context["state"][step["key"]] = clone(expression(step["value"]))
            elif kind == "let":
                context["vars"][step["save"]] = clone(expression(step["value"]))
            else:
                parts = _speech_parts(step)
                args = {"text": _render_speech(parts, lookup)} if parts else clone(expression(step["args"]))
                if kind == "tool":
                    result = call_tool(step["name"], args, step_index)
                else:
                    result = transform(args)
                context["vars"][step["save"]] = clone(result)
            encode(context)

    run_steps(workflow["steps"])
    require(monotonic() < deadline, "workflow deadline exceeded")
    return clone({"result": expression(workflow["result"]), "state": context["state"]})
