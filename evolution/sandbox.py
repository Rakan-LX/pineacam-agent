"""Validate and interpret a bounded Python subset over JSON."""

import ast
import json
import math
import operator
import os
import subprocess
import sys


class SandboxError(ValueError):
    """The candidate, input, computation or output was rejected."""


class SandboxUnavailable(SandboxError):
    """A worker could not start with the required restrictions."""


_MAX_SOURCE = 16_384
_MAX_JSON = 65_536
_MAX_NODES = 4_096
_MAX_AST = 1_024
_MAX_DEPTH = 24
_MAX_ITEMS = 1_024
_MAX_STRING = 8_192
_MAX_STEPS = 50_000
_MAX_REQUEST = _MAX_JSON + 6 * _MAX_SOURCE + 8
_TIMEOUT = 4
_UNAVAILABLE = 20
_REJECTED = 21

_FUNCTIONS = {
    "len", "range", "enumerate", "sorted", "reversed", "sum",
    "min", "max", "str", "int", "float", "bool",
}
_METHODS = {
    dict: {"get", "keys", "values", "items"},
    list: {"append"},
    str: {"join", "split", "strip", "lower", "upper"},
}
_NUMBERS = (int, float)
_ARITHMETIC = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
}
_ORDER = {
    ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
}
_SYNTAX = {
    ast.Assign, ast.AugAssign, ast.If, ast.For, ast.Return, ast.Expr, ast.Pass,
    ast.Constant, ast.Name, ast.List, ast.Tuple, ast.Dict, ast.Subscript, ast.Slice,
    ast.IfExp, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare, ast.Call, ast.Attribute,
    ast.Load, ast.Store, ast.And, ast.Or, ast.Not, ast.USub, ast.UAdd,
    ast.Eq, ast.NotEq, ast.Is, ast.IsNot, ast.In, ast.NotIn,
    *_ARITHMETIC, *_ORDER,
}


def _measure_scalar(value):
    kind = type(value)
    if kind is str:
        if len(value) <= _MAX_STRING:
            try:
                size = len(value.encode("utf-8"))
            except UnicodeError:
                raise SandboxError("strings must be valid UTF-8") from None
            if size <= _MAX_STRING:
                return size
        raise SandboxError("string size limit exceeded")
    if kind is int and value.bit_length() > 63:
        raise SandboxError("integer magnitude limit exceeded")
    if kind is float and not math.isfinite(value):
        raise SandboxError("numbers must be finite")
    if kind in (int, float, bool, type(None)):
        return 0
    raise SandboxError("expected a JSON value")


def _json_bytes(value):
    nodes = 0
    text_size = 0

    def visit(item, depth):
        nonlocal nodes, text_size
        nodes += 1
        if nodes > _MAX_NODES or depth > _MAX_DEPTH:
            raise SandboxError("JSON shape limit exceeded")
        kind = type(item)
        if kind is list:
            if len(item) > _MAX_ITEMS:
                raise SandboxError("collection size limit exceeded")
            return [visit(child, depth + 1) for child in item]
        elif kind is dict:
            if len(item) > _MAX_ITEMS:
                raise SandboxError("collection size limit exceeded")
            result = {}
            for key, child in item.items():
                if type(key) is not str:
                    raise SandboxError("JSON object keys must be strings")
                visit(key, depth + 1)
                result[key] = visit(child, depth + 1)
            return result
        else:
            text_size += _measure_scalar(item)
            if text_size > _MAX_JSON:
                raise SandboxError("JSON size limit exceeded")
            return item

    try:
        snapshot = visit(value, 0)
    except RuntimeError:
        raise SandboxError("JSON object changed during inspection") from None
    encoded = json.dumps(snapshot, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    payload = encoded.encode("utf-8")
    if len(payload) > _MAX_JSON:
        raise SandboxError("JSON size limit exceeded")
    return payload


def _source_check(source):
    if type(source) is not str or len(source) > _MAX_SOURCE:
        raise SandboxError("source must be a string within the size limit")
    try:
        size = len(source.encode("utf-8"))
    except UnicodeError:
        raise SandboxError("source must be valid UTF-8") from None
    if size > _MAX_SOURCE:
        raise SandboxError("source size limit exceeded")


def _parse(source):
    _source_check(source)
    try:
        module = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise SandboxError(f"invalid syntax at line {exc.lineno or 1}: {exc.msg}") from None
    if len(module.body) != 1 or type(module.body[0]) is not ast.FunctionDef:
        raise SandboxError("expected a single def transform(data)")
    fn = module.body[0]
    args = fn.args
    if (
        fn.name != "transform" or fn.decorator_list or fn.returns
        or getattr(fn, "type_params", ()) or len(args.args) != 1
        or args.args[0].arg != "data" or args.args[0].annotation or args.posonlyargs
        or args.kwonlyargs or args.defaults or args.vararg or args.kwarg
    ):
        raise SandboxError("expected an undecorated def transform(data)")
    pending = [(node, fn, 1) for node in fn.body]
    nodes = 0
    while pending:
        node, parent, depth = pending.pop()
        kind = type(node)
        nodes += 1
        if nodes > _MAX_AST or depth > _MAX_DEPTH:
            raise SandboxError("syntax tree limit exceeded")
        if kind not in _SYNTAX:
            line = getattr(node, "lineno", getattr(parent, "lineno", fn.lineno))
            raise SandboxError(f"syntax is outside the supported subset at line {line}")
        if kind is ast.Name:
            if (
                not node.id.isascii() or len(node.id) > 64 or node.id.startswith("__")
                or (type(node.ctx) is ast.Store and node.id in _FUNCTIONS)
            ):
                raise SandboxError("unsupported variable name")
        elif kind is ast.Constant:
            _measure_scalar(node.value)
        elif kind is ast.Dict and None in node.keys:
            raise SandboxError("dictionary unpacking is unsupported")
        elif kind is ast.Attribute:
            if (
                type(parent) is not ast.Call or parent.func is not node
                or not any(node.attr in methods for methods in _METHODS.values())
            ):
                raise SandboxError("attribute access is unsupported")
        elif kind is ast.Call:
            if node.keywords or not (
                (type(node.func) is ast.Name and node.func.id in _FUNCTIONS)
                or type(node.func) is ast.Attribute
            ):
                raise SandboxError("unsupported function call")
        elif kind is ast.Assign and len(node.targets) != 1:
            raise SandboxError("chained assignment is unsupported")
        elif kind is ast.AugAssign and type(node.target) is not ast.Name:
            raise SandboxError("augmented assignment requires a variable")
        elif kind is ast.Subscript and type(node.ctx) is ast.Store and type(node.slice) is ast.Slice:
            raise SandboxError("slice assignment is unsupported")
        elif kind is ast.For and node.orelse:
            raise SandboxError("for-else is unsupported")
        elif kind is ast.Compare and any(
            type(op) in (ast.Is, ast.IsNot)
            and (type(right) is not ast.Constant or right.value is not None)
            for op, right in zip(node.ops, node.comparators)
        ):
            raise SandboxError("identity checks require None on the right")
        pending.extend((child, node, depth + 1) for child in ast.iter_child_nodes(node))
    return fn


def _bounded(value):
    if type(value) in (list, dict):
        if len(value) > _MAX_ITEMS:
            raise SandboxError("collection size limit exceeded")
    else:
        _measure_scalar(value)
    return value


def _integer(value):
    if type(value) is not int:
        raise SandboxError("expected an integer")
    return value


def _key(value):
    if type(value) is not str:
        raise SandboxError("object keys must be strings")
    return value


class _Return(Exception):
    pass


class _Interpreter:
    def __init__(self, data):
        self.variables = {"data": data}
        self.steps = _MAX_STEPS

    def _charge(self, amount=1):
        self.steps -= amount
        if self.steps < 0:
            raise SandboxError("evaluation step limit exceeded")

    def _iterable(self, value):
        if type(value) not in (list, dict, str) or len(value) > _MAX_ITEMS:
            raise SandboxError("expected a bounded list, object or string")
        self._charge(len(value))
        return list(value)

    def _subscript(self, node):
        value = self._expression(node.value)
        part = node.slice
        if type(part) is ast.Slice:
            if type(value) not in (list, str):
                raise SandboxError("slices require a list or string")
            bounds = [
                _integer(self._expression(bound)) if bound is not None else None
                for bound in (part.lower, part.upper, part.step)
            ]
            return value, slice(*bounds)
        key = self._expression(part)
        if type(value) is dict:
            return value, _key(key)
        if type(value) in (list, str):
            return value, _integer(key)
        raise SandboxError("indexing requires a list, object or string")

    def _assign(self, target, value):
        self._charge()
        if type(target) is ast.Name:
            self.variables[target.id] = value
        elif type(target) is ast.Subscript:
            container, key = self._subscript(target)
            if type(container) is dict:
                if key not in container and len(container) >= _MAX_ITEMS:
                    raise SandboxError("collection size limit exceeded")
            elif type(container) is not list:
                raise SandboxError("only objects and lists support indexed assignment")
            container[key] = value
        elif type(target) in (ast.Tuple, ast.List):
            items = self._iterable(value)
            if len(target.elts) != len(items):
                raise SandboxError("unpack length mismatch")
            for item, element in zip(target.elts, items):
                self._assign(item, element)
        else:
            raise SandboxError("unsupported assignment target")

    def _binary(self, op, left, right):
        left_type, right_type = type(left), type(right)
        if left_type in _NUMBERS and right_type in _NUMBERS:
            return _bounded(_ARITHMETIC[op](left, right))
        if op is ast.Add and left_type is right_type and left_type in (list, str):
            size = len(left) + len(right)
        elif op is ast.Mult and left_type in (str, list) and right_type is int:
            size = len(left) * max(0, right)
        elif op is ast.Mult and left_type is int and right_type in (str, list):
            return self._binary(op, right, left)
        else:
            raise SandboxError("unsupported operands")
        limit = _MAX_ITEMS if left_type is list else _MAX_STRING
        if size > limit:
            raise SandboxError("sequence size limit exceeded")
        self._charge(1 + size // 32)
        return _bounded(_ARITHMETIC[op](left, right))

    def _equal(self, left, right, depth=0):
        self._charge()
        if depth > _MAX_DEPTH:
            raise SandboxError("comparison depth limit exceeded")
        kind = type(left)
        if kind is not type(right):
            return kind in _NUMBERS and type(right) in _NUMBERS and left == right
        if kind is list:
            return len(left) == len(right) and all(
                self._equal(a, b, depth + 1) for a, b in zip(left, right)
            )
        if kind is dict:
            return len(left) == len(right) and all(
                key in right and self._equal(value, right[key], depth + 1)
                for key, value in left.items()
            )
        return left == right

    def _compare(self, op, left, right):
        if op in _ORDER:
            if not (
                type(left) in _NUMBERS and type(right) in _NUMBERS
                or type(left) is str and type(right) is str
            ):
                raise SandboxError("ordering requires numbers or strings")
            return _ORDER[op](left, right)
        if op in (ast.Eq, ast.NotEq):
            return self._equal(left, right) == (op is ast.Eq)
        if op in (ast.Is, ast.IsNot):
            return (left is None) == (op is ast.Is)
        if type(right) is list:
            contains = any(self._equal(left, item) for item in right)
        elif type(right) in (dict, str):
            contains = _key(left) in right
        else:
            raise SandboxError("membership requires a list, object or string")
        return contains == (op is ast.In)

    def _method(self, receiver, name, args):
        kind = type(receiver)
        if name not in _METHODS.get(kind, ()):
            raise SandboxError("unsupported method for this value")
        if kind is dict:
            if name == "get" and len(args) in (1, 2):
                return receiver.get(_key(args[0]), *args[1:])
            if not args and name in ("keys", "values", "items"):
                self._charge(len(receiver))
                if name == "keys":
                    return list(receiver)
                if name == "values":
                    return list(receiver.values())
                return [[key, value] for key, value in receiver.items()]
        elif kind is list and len(args) == 1:
            if len(receiver) >= _MAX_ITEMS:
                raise SandboxError("collection size limit exceeded")
            receiver.append(args[0])
            return None
        elif kind is str:
            if name == "join" and len(args) == 1:
                strings = [_key(value) for value in self._iterable(args[0])]
                size = len(receiver) * max(0, len(strings) - 1) + sum(map(len, strings))
                if size > _MAX_STRING:
                    raise SandboxError("string size limit exceeded")
                return _bounded(receiver.join(strings))
            if name == "split" and len(args) <= 1:
                separator = _key(args[0]) if args else None
                return _bounded(receiver.split(separator, _MAX_ITEMS))
            if name == "strip" and len(args) <= 1:
                return receiver.strip(*map(_key, args))
            if not args and name in ("lower", "upper"):
                return _bounded(receiver.lower() if name == "lower" else receiver.upper())
        raise SandboxError("unsupported arguments")

    def _function(self, name, args):
        if name == "range" and 1 <= len(args) <= 3:
            values = range(*map(_integer, args))
            if len(values) > _MAX_ITEMS:
                raise SandboxError("range size limit exceeded")
            self._charge(len(values))
            return list(values)
        if len(args) != 1:
            raise SandboxError("expected one argument")
        value = args[0]
        if name == "len" and type(value) in (list, str, dict):
            return len(value)
        if name == "bool":
            return bool(value)
        if name == "str" and type(value) not in (list, dict):
            return _bounded(str(value))
        if name in ("int", "float") and (type(value) in _NUMBERS or type(value) is str):
            if type(value) is str and len(value) > 64:
                raise SandboxError("numeric conversion input is too large")
            return _bounded(int(value) if name == "int" else float(value))

        if name in ("enumerate", "reversed", "sorted", "min", "max", "sum"):
            sequence = self._iterable(value)
            if name == "enumerate":
                return [[index, item] for index, item in enumerate(sequence)]
            if name == "reversed":
                return sequence[::-1]
            numeric = all(type(item) in _NUMBERS for item in sequence)
            if name == "sum" and numeric:
                result = 0
                for item in sequence:
                    result = _bounded(result + item)
                return result
            if name in ("sorted", "min", "max") and (
                numeric or all(type(item) is str for item in sequence)
            ):
                if name == "min":
                    return min(sequence)
                if name == "max":
                    return max(sequence)
                return sorted(sequence)
        raise SandboxError("unsupported arguments")

    def _expression(self, node):
        self._charge()
        kind = type(node)
        if kind is ast.Constant:
            return node.value
        if kind is ast.Name:
            return self.variables[node.id]
        if kind in (ast.List, ast.Tuple):
            return _bounded([self._expression(item) for item in node.elts])
        if kind is ast.Dict:
            return _bounded({
                _key(self._expression(key)): self._expression(value)
                for key, value in zip(node.keys, node.values)
            })
        if kind is ast.Subscript:
            value, key = self._subscript(node)
            return value[key]
        if kind is ast.IfExp:
            return self._expression(node.body if self._expression(node.test) else node.orelse)
        if kind is ast.BoolOp:
            conjunction = type(node.op) is ast.And
            for child in node.values:
                value = self._expression(child)
                if bool(value) != conjunction:
                    break
            return value
        if kind is ast.UnaryOp:
            value = self._expression(node.operand)
            if type(node.op) is ast.Not:
                return not value
            if type(value) not in _NUMBERS:
                raise SandboxError("numeric operand required")
            return _bounded(-value if type(node.op) is ast.USub else +value)
        if kind is ast.BinOp:
            return self._binary(type(node.op), self._expression(node.left), self._expression(node.right))
        if kind is ast.Compare:
            left = self._expression(node.left)
            for op, right_node in zip(node.ops, node.comparators):
                right = self._expression(right_node)
                if not self._compare(type(op), left, right):
                    return False
                left = right
            return True
        if kind is ast.Call:
            func = node.func
            if type(func) is ast.Name:
                return self._function(func.id, [self._expression(arg) for arg in node.args])
            receiver = self._expression(func.value)
            return self._method(receiver, func.attr, [self._expression(arg) for arg in node.args])
        raise SandboxError("unsupported expression")

    def _block(self, nodes):
        for node in nodes:
            self._charge()
            kind = type(node)
            if kind is ast.Assign:
                self._assign(node.targets[0], self._expression(node.value))
            elif kind is ast.AugAssign:
                left = self.variables[node.target.id]
                value = self._binary(type(node.op), left, self._expression(node.value))
                self._assign(node.target, value)
            elif kind is ast.If:
                self._block(node.body if self._expression(node.test) else node.orelse)
            elif kind is ast.For:
                for value in self._iterable(self._expression(node.iter)):
                    self._assign(node.target, value)
                    self._block(node.body)
            elif kind is ast.Return:
                raise _Return(self._expression(node.value) if node.value is not None else None)
            elif kind is ast.Expr:
                self._expression(node.value)
            elif kind is not ast.Pass:
                raise SandboxError("unsupported statement")

    def execute(self, fn):
        try:
            self._block(fn.body)
        except _Return as result:
            return result.args[0]
        return None


def _drop_root():
    if 0 not in os.getresuid():
        return

    import grp
    import pwd

    uid = pwd.getpwnam("nobody").pw_uid
    gid = grp.getgrnam("nogroup").gr_gid
    if uid <= 0 or gid <= 0:
        raise ValueError("worker account must be unprivileged")
    os.setgroups([])
    os.setresgid(gid, gid, gid)
    os.setresuid(uid, uid, uid)
    if os.getgroups() or os.getresgid() != (gid,) * 3 or os.getresuid() != (uid,) * 3:
        raise ValueError("worker account change could not be verified")


def _limits():
    import resource

    ceilings = {
        resource.RLIMIT_CPU: 2,
        resource.RLIMIT_AS: 128 * 1024 * 1024,
        resource.RLIMIT_FSIZE: 0,
        resource.RLIMIT_CORE: 0,
        resource.RLIMIT_NOFILE: 3,
    }
    for key, ceiling in ceilings.items():
        caps = resource.getrlimit(key)
        limit = min([ceiling, *(cap for cap in caps if cap != resource.RLIM_INFINITY)])
        resource.setrlimit(key, (limit, limit))


def _worker(mode):
    if sys.platform == "linux":
        try:
            _drop_root()
            _limits()
        except (ImportError, AttributeError, KeyError, OSError, ValueError):
            return _UNAVAILABLE
    elif mode == "--run" or os.name != "nt":
        return _UNAVAILABLE
    try:
        raw = sys.stdin.buffer.read(_MAX_REQUEST + 1)
        if len(raw) > _MAX_REQUEST:
            raise SandboxError("request size limit exceeded")
        source, data = json.loads(raw)
        fn = _parse(source)
        result = _Interpreter(data).execute(fn) if mode == "--run" else None
        sys.stdout.buffer.write(_json_bytes(result))
    except SandboxError as exc:
        sys.stdout.buffer.write(str(exc).encode("utf-8"))
        return _REJECTED
    except (ArithmeticError, LookupError, ValueError, TypeError, RuntimeError, MemoryError):
        sys.stdout.buffer.write(b"invalid calculation or resource limit exceeded")
        return _REJECTED
    return 0


def _invoke(mode, source, data):
    _source_check(source)
    source_bytes = json.dumps(source, ensure_ascii=False).encode("utf-8")
    request = b"[" + source_bytes + b"," + _json_bytes(data) + b"]"
    script = os.path.realpath(__file__)
    try:
        child = subprocess.run(
            [os.path.realpath(sys.executable), "-I", "-S", "-B", script, mode],
            input=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={}, cwd=os.path.dirname(script), close_fds=True, timeout=_TIMEOUT,
            start_new_session=(sys.platform == "linux"),
        )
    except subprocess.TimeoutExpired:
        raise SandboxError("worker exceeded its wall-clock limit") from None
    except OSError:
        raise SandboxUnavailable("could not start the sandbox worker") from None
    if child.returncode == _UNAVAILABLE:
        raise SandboxUnavailable("worker identity or resource limits could not be secured")
    if child.returncode == _REJECTED:
        raise SandboxError(child.stdout.decode("utf-8", errors="replace"))
    if child.returncode or len(child.stdout) > _MAX_JSON:
        raise SandboxError("worker failed or exceeded a resource limit")
    try:
        return json.loads(child.stdout)
    except (ValueError, RecursionError):
        raise SandboxError("invalid response from sandbox worker") from None


def validate(source):
    """Raise SandboxError unless source matches the supported syntax and limits."""
    _invoke("--validate", source, None)


def run(source, data):
    """Run a candidate in a resource-limited Linux worker and return JSON."""
    if sys.platform != "linux":
        raise SandboxUnavailable("candidate execution requires a Linux worker")
    return _invoke("--run", source, data)


if __name__ == "__main__" and len(sys.argv) == 2 and sys.argv[1] in ("--validate", "--run"):
    sys.exit(_worker(sys.argv[1]))
