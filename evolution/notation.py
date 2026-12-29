"""Translate a small authoring notation to data. Never execute or import model text."""

import ast
import re

from evolution.workflow import EvolutionError, encode, identifier, require, shape, text


_COMPARISONS = {ast.Eq: "eq", ast.NotEq: "eq", ast.Is: "eq", ast.IsNot: "eq",
                ast.Gt: "gt", ast.GtE: "gte", ast.Lt: "lt", ast.LtE: "lte"}


def _value(node, bindings):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float, bool, str, type(None)):
        return node.value
    if (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
            and isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float)):
        return -node.operand.value
    if isinstance(node, ast.List):
        return [_value(item, bindings) for item in node.elts]
    if isinstance(node, ast.Dict):
        result = {}
        for key, value in zip(node.keys, node.values):
            require(isinstance(key, ast.Constant) and type(key.value) is str
                    and not key.value.startswith("$") and key.value not in result, "invalid object key")
            result[key.value] = _value(value, bindings)
        return result
    fields = []
    while isinstance(node, ast.Attribute):
        fields.append(identifier(node.attr))
        node = node.value
    require(isinstance(node, ast.Name) and node.id in bindings,
            "use only literals, input or earlier fields. For dynamic speak use f'结果{a.field}。' "
            "without concatenation or expressions. Use True, False, None in guard strings.")
    return {"$ref": [*bindings[node.id], *reversed(fields)]}


def _condition(node, bindings):
    if isinstance(node, ast.BoolOp):
        op = "and" if isinstance(node.op, ast.And) else "or"
        return {op: [_condition(value, bindings) for value in node.values]}
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return {"not": _condition(node.operand, bindings)}
    require(isinstance(node, ast.Compare) and len(node.ops) == 1, "expected a single comparison")
    op = type(node.ops[0])
    require(op in _COMPARISONS, "unknown comparison")
    right = _value(node.comparators[0], bindings)
    require(op not in (ast.Is, ast.IsNot) or right is None, "identity check only supports None")
    cond = {_COMPARISONS[op]: [_value(node.left, bindings), right]}
    return {"not": cond} if op in (ast.NotEq, ast.IsNot) else cond


def _spoken_text(node, bindings):
    """Translate simple field substitutions to data without running Python formatting."""
    parts = []
    for item in node.values:
        if isinstance(item, ast.Constant):
            parts.append(item.value)
            continue
        require(isinstance(item, ast.FormattedValue) and item.conversion == -1
                and isinstance(item.value, (ast.Name, ast.Attribute)),
                "speech placeholders must be plain field references")
        ref = _value(item.value, bindings)
        spec = item.format_spec
        if spec is not None:
            require(isinstance(spec, ast.JoinedStr) and len(spec.values) == 1
                    and isinstance(spec.values[0], ast.Constant) and spec.values[0].value == "time",
                    "only :time is supported for a timestamp")
            ref = {"$time": ref["$ref"]}
        parts.append(ref)
    return {"$text": parts}


def _arguments(call, bindings):
    if call.args:
        require(len(call.args) == 1 and not call.keywords, "expected one request object")
        args = _value(call.args[0], bindings)
        require(type(args) is dict, "expected request object")
        return args
    result = {}
    for arg in call.keywords:
        key = identifier(arg.arg)
        require(key not in result, "duplicate tool argument")
        if call.func.id == "speak" and key == "text":
            if isinstance(arg.value, ast.JoinedStr):
                result[key] = _spoken_text(arg.value, bindings)
                continue
            if isinstance(arg.value, ast.Constant) and type(arg.value.value) is str:
                require(not re.search(r"\{[a-z][\w.]*(:time)?\}", arg.value.value),
                        "use an f-string for dynamic speech, e.g. speak(text=f'{input.now:time}')")
        result[key] = _value(arg.value, bindings)
    return result


def _block(body, bindings):
    steps = []
    for stmt in body:
        if isinstance(stmt, ast.If):
            before = bindings.copy()
            left, right = before.copy(), before.copy()
            steps.append({"op": "if", "when": _condition(stmt.test, before),
                          "then": _block(stmt.body, left), "else": _block(stmt.orelse, right)})
            # A name is readable afterwards only if defined the same way on both paths.
            bindings.clear()
            bindings.update((k, v) for k, v in left.items() if right.get(k) == v)
            continue
        if isinstance(stmt, ast.Assign):
            require(len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name),
                    "expected simple assignment")
            name = identifier(stmt.targets[0].id)
            require(name != "input" and not name.startswith("discard_"), "reserved variable")
        else:
            require(isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call),
                    "expected assignment, tool call or conditional")
            name = f"discard_{stmt.lineno}_{stmt.col_offset}"
        value = stmt.value
        if isinstance(value, ast.Call):
            require(isinstance(value.func, ast.Name), "expected catalog tool name")
            steps.append({"op": "tool", "name": identifier(value.func.id),
                          "args": _arguments(value, bindings), "save": name})
            bindings[name] = ("vars", name, "value")
        else:
            steps.append({"op": "let", "save": name, "value": _value(value, bindings)})
            bindings[name] = ("vars", name)
    return steps


def _calls(rows):
    """Single-line calls with optional guards. A skipped call has a null result."""
    require(type(rows) is list and 0 < len(rows) <= 8, "expected one to eight calls")
    bindings = {"input": ("input",)}
    steps = []
    for index, row in enumerate(rows):
        shape(row, ("run",), ("when",))
        run = text(row["run"], 2048, "call").strip()
        stmt = ast.parse(run).body
        require(len(stmt) == 1 and isinstance(stmt[0], (ast.Assign, ast.Expr))
                and isinstance(stmt[0].value, ast.Call), "run must be one tool call")
        stmt[0].lineno = index + 1
        func = stmt[0].value.func
        if isinstance(func, ast.Name) and func.id == "emit":
            raise EvolutionError("emit is not registered. For speech use speak(text=...)")
        condition = None
        if "when" in row:
            predicate = text(row["when"], 1024, "guard").strip()
            parsed = ast.parse(predicate, mode="eval")
            require(sum(1 for _ in ast.walk(parsed)) <= 128, "guard too large")
            for node in ast.walk(parsed):
                if isinstance(node, ast.Name) and node.id not in bindings:
                    raise EvolutionError(f"calls[{index}].when reads {node.id} before assignment. "
                                         "Every when is evaluated BEFORE its run. Omit when on the "
                                         "first call. Never test a call's own result in its guard.")
            condition = _condition(parsed.body, bindings)
        existing = set(bindings)
        call, = _block(stmt, bindings)
        require(call["save"] not in existing, "use a fresh result name for each call")
        if condition is None:
            steps.append(call)
        else:
            # A later guard can safely test the skipped result with 'is None'.
            skipped = {"op": "let", "save": call["save"], "value": {"value": None}}
            steps.append({"op": "if", "when": condition, "then": [call], "else": [skipped]})
    return steps


def translate(workflow):
    """Only the resulting ordinary workflow may enter the normal catalog and scope checks."""
    try:
        if "calls" in workflow:
            shape(workflow, ("events", "calls"), ("window", "once_per_day"))
            steps = _calls(workflow["calls"])
        else:
            shape(workflow, ("events", "script"), ("window", "once_per_day"))
            source = text(workflow["script"], 6144, "declarative script")
            tree = ast.parse(source)
            require(sum(1 for _ in ast.walk(tree)) <= 512 and tree.body, "invalid script size")
            steps = _block(tree.body, {"input": ("input",)})
    except EvolutionError:
        raise
    except SyntaxError as exc:
        raise EvolutionError(f"invalid authoring syntax at line {exc.lineno}: {exc.msg}") from None
    except (ValueError, RecursionError, OverflowError):
        raise EvolutionError("invalid authoring syntax") from None
    result = {"events": workflow["events"], "steps": steps, "result": None}
    if "once_per_day" in workflow:
        result["once_per_day"] = workflow["once_per_day"]
    if "window" in workflow:
        result["window"] = workflow["window"]
    encode(result)
    return result
