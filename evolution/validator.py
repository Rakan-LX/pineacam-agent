"""Independent structural checks and deterministic, side-effect-free candidate replays."""

from evolution.workflow import (
    MAX_CALLS, MAX_CASES, BackendUnavailable, EvolutionError, clone, encode, execute,
    identifier, inspect_workflow, require, shape, text,
)


def _sandbox():
    try:
        from evolution import sandbox
    except ImportError:
        raise BackendUnavailable("pure computation backend unavailable") from None
    if not all(callable(getattr(sandbox, method, None)) for method in ("validate", "run")):
        raise BackendUnavailable("pure computation backend unavailable")
    return sandbox


def _sandbox_call(method, *args):
    sandbox = _sandbox()
    try:
        return getattr(sandbox, method)(*args)
    except ValueError as error:
        if type(error).__name__ in ("SandboxUnavailable", "BackendUnavailable"):
            raise BackendUnavailable("pure computation backend unavailable") from None
        raise EvolutionError(f"pure computation {method} failed: {str(error)[:200]}") from None


def transform(source, data):
    return clone(_sandbox_call("run", source, clone(data)))


def _cases(cases, low):
    require(type(cases) is list and low <= len(cases) <= MAX_CASES, "invalid number of tests")
    return cases


def validate(bundle, catalog, allowed, inventory):
    """Check supplied tests with fake tools; no platform adapters are invoked."""
    encoded = encode(bundle)
    base = ("name", "level", "description", "workflow", "tests")
    extension = ("gap", "source", "transform_tests")
    if type(bundle) is dict and bundle.get("level") == 3:
        shape(bundle, (*base, *extension))
    else:
        shape(bundle, base, extension)
    name = identifier(bundle["name"])
    require(name != "delivery", "factory skill cannot be replaced")
    text(bundle["description"], 1200, "skill description")
    level = bundle["level"]
    require(type(level) is int and level in (2, 3), "expected level 2 or 3")
    capabilities = inspect_workflow(bundle["workflow"], catalog, level)
    require(capabilities <= allowed, "workflow requests capabilities outside owner scope")
    checked = {"workflow": 0, "transform": 0}
    source = None
    if level == 3:
        shape(bundle["gap"], ("capability", "reason"))
        gap = identifier(bundle["gap"]["capability"])
        text(bundle["gap"]["reason"], 600, "gap reason")
        existing = set(catalog.tools) | set(catalog.capabilities) | set(catalog.events)
        for skill in inventory:
            if skill["name"] != name:
                existing.update((skill["name"], *skill["capabilities"]))
                if skill.get("provides"):
                    existing.add(skill["provides"])
        require(gap not in existing, "the requested computation is already registered; reuse it")
        source = text(bundle["source"], 6000, "transform source")
        _sandbox_call("validate", source)
        inputs = set()
        for case in _cases(bundle["transform_tests"], 2):
            shape(case, ("input", "expected"))
            inputs.add(encode(case["input"]))
            require(encode(transform(source, case["input"])) == encode(case["expected"]),
                    f"transform test {checked['transform'] + 1} differs from expected")
            checked["transform"] += 1
        require(len(inputs) >= 2, "transform tests need distinct inputs")
    else:
        require(not {"gap", "source", "transform_tests"} & bundle.keys(),
                "L2 cannot include new code")

    used_transform = False
    for case in _cases(bundle["tests"], 1):
        shape(case, ("input", "expected"), ("state", "next_state", "calls"))
        initial = case.get("state", {})
        require(type(initial) is dict, "workflow test state must be an object")
        fixtures = case.get("calls", [])
        require(type(fixtures) is list and len(fixtures) <= MAX_CALLS, "invalid tool fixtures")
        calls = iter(fixtures)
        for fixture in fixtures:
            shape(fixture, ("name", "args", "reply"))
            shape(fixture["reply"], ("status", "value", "reason"))

        def fake_tool(tool, args, _index):
            fixture = next(calls, None)
            require(
                fixture is not None and fixture["name"] == tool
                and encode(fixture["args"]) == encode(args),
                f"unexpected tool call in workflow test {checked['workflow'] + 1}",
            )
            return clone(fixture["reply"])

        def compute(data):
            nonlocal used_transform
            used_transform = True
            return transform(source, data)

        require(event_allowed(bundle["workflow"], case["input"]), "test input event is not subscribed")
        result = execute(bundle["workflow"], case["input"], initial, fake_tool, compute)
        require(next(calls, None) is None, "unused tool fixture in workflow test")
        require(encode(result["result"]) == encode(case["expected"]),
                f"workflow test {checked['workflow'] + 1} output differs from expected")
        require(encode(result["state"]) == encode(case.get("next_state", initial)),
                f"workflow test {checked['workflow'] + 1} state differs from expected")
        checked["workflow"] += 1
    require(level == 2 or used_transform, "at least one workflow test must call the L3 transform")
    return encoded, capabilities, checked


def event_allowed(workflow, data):
    events = workflow["events"]
    return not events or (type(data) is dict and data.get("kind") in events)
