"""Generic whitelisted non-security MIoT device primitives. No device-specific logic."""

from copy import deepcopy
import math

from core.scheduler import ActionResult
from evolution.planner import Tool
from evolution.workflow import EvolutionError, identifier, require, shape, text


FORBIDDEN_CATEGORIES = frozenset({
    "lock", "doorlock", "smartlock", "camera", "alarm", "security",
    "gateway", "hub", "router", "contact", "magnet", "sensor", "switch_lock",
})

EXEC_CONFIRMED = "CONFIRMED"
EXEC_ACCEPTED = "ACCEPTED"
EXEC_FAILED = "FAILED"
EXEC_UNKNOWN = "UNKNOWN"


def _is_timeout_error(exc_or_reason):
    if isinstance(exc_or_reason, TimeoutError):
        return True
    lower = str(exc_or_reason or "").lower()
    return "timeout" in lower or "timed out" in lower

_INT_FORMATS = {
    "uint8": (0, 255),
    "uint16": (0, 65535),
    "uint32": (0, 4294967295),
    "int8": (-128, 127),
    "int16": (-32768, 32767),
    "int32": (-2147483648, 2147483647),
    "int64": (-(1 << 62), (1 << 62) - 1),
}
_SCALAR_FORMATS = frozenset({"bool", "float", "string", *_INT_FORMATS})
_ACCESS_VALUES = frozenset({"read", "write", "notify"})


def _short_urn(urn):
    raw = text(urn, 200, "urn")
    parts = raw.split(":")
    if len(parts) >= 4 and parts[0] == "urn":
        return parts[3]
    return raw


def sanitize_spec(raw):
    """Strip vendor noise and keep only bounded, non-secret MIoT-Spec v2 metadata."""
    require(type(raw) is dict and isinstance(raw.get("services"), list), "invalid miot spec")
    services = []
    for svc in raw["services"][:16]:
        if type(svc) is not dict:
            continue
        siid = svc.get("iid", svc.get("siid"))
        if type(siid) is not int or not 1 <= siid <= 1024:
            continue
        svc_type = _short_urn(svc.get("type", ""))
        if svc_type in ("device-information", "lock", "door", "alarm"):
            continue
        props = []
        for prop in (svc.get("properties") or [])[:32]:
            if type(prop) is not dict:
                continue
            piid = prop.get("iid", prop.get("piid"))
            fmt = prop.get("format")
            access = [a for a in (prop.get("access") or []) if a in _ACCESS_VALUES]
            if type(piid) is not int or not 1 <= piid <= 1024 or fmt not in _SCALAR_FORMATS or not access:
                continue
            prop_type = _short_urn(prop.get("type", ""))
            entry = {
                "piid": piid,
                "type": prop_type,
                "description": text(str(prop.get("description") or prop_type), 80, "property description"),
                "format": fmt,
                "access": access,
            }
            vlist = prop.get("value-list", prop.get("value_list"))
            if isinstance(vlist, list) and vlist:
                cleaned = []
                for item in vlist[:32]:
                    if type(item) is dict and "value" in item and "description" in item:
                        cleaned.append({
                            "value": item["value"],
                            "description": text(str(item["description"]), 60, "enum label"),
                        })
                if cleaned:
                    entry["value_list"] = cleaned
            vrange = prop.get("value-range", prop.get("value_range"))
            if isinstance(vrange, list) and len(vrange) == 3:
                if all(type(n) in (int, float) and math.isfinite(n) for n in vrange) and vrange[0] <= vrange[1] and vrange[2] > 0:
                    entry["value_range"] = list(vrange)
            props.append(entry)
        actions = []
        for act in (svc.get("actions") or [])[:16]:
            if type(act) is not dict:
                continue
            aiid = act.get("iid", act.get("aiid"))
            if type(aiid) is not int or not 1 <= aiid <= 1024:
                continue
            in_piids = [p for p in (act.get("in") or []) if type(p) is int and 1 <= p <= 1024]
            out_piids = [p for p in (act.get("out") or []) if type(p) is int and 1 <= p <= 1024]
            act_type = _short_urn(act.get("type", ""))
            actions.append({
                "aiid": aiid,
                "type": act_type,
                "description": text(str(act.get("description") or act_type), 80, "action description"),
                "in": in_piids[:8],
                "out": out_piids[:8],
            })
        if props or actions:
            services.append({
                "siid": siid,
                "type": svc_type,
                "description": text(str(svc.get("description") or svc_type), 80, "service description"),
                "properties": props,
                "actions": actions,
            })
    require(bool(services), "spec has no usable services")
    return {
        "type": text(str(raw.get("type", "")), 200, "device type"),
        "description": text(str(raw.get("description", "")), 80, "device description"),
        "services": services,
    }


def _check_value(prop, value):
    fmt = prop["format"]
    if fmt == "bool":
        require(type(value) is bool, "expected boolean value")
    elif fmt in _INT_FORMATS:
        low, high = _INT_FORMATS[fmt]
        require(type(value) is int and low <= value <= high, f"expected {fmt} integer")
    elif fmt == "float":
        require(type(value) in (int, float) and math.isfinite(value), "expected finite number")
    elif fmt == "string":
        require(type(value) is str and len(value) <= 200 and value.isprintable(), "expected short printable string")
    if "value_list" in prop:
        allowed = [item["value"] for item in prop["value_list"]]
        require(any(type(value) is type(item) and value == item for item in allowed),
                f"value not in allowed list {allowed}")
    if "value_range" in prop:
        lo, hi, step = prop["value_range"]
        require(lo <= value <= hi, f"value out of range [{lo}, {hi}]")
        if type(value) is int and type(lo) is int and type(step) is int:
            require((value - lo) % step == 0, f"value must align with step {step}")


def _validate_device_entry(entry):
    shape(entry, ("alias", "label", "category", "spec"))
    alias = identifier(entry["alias"])
    label = text(entry["label"], 60, "device label")
    category = identifier(entry["category"])
    require(category not in FORBIDDEN_CATEGORIES, f"forbidden device category: {category}")
    spec = sanitize_spec(entry["spec"])
    require("did" not in entry and "token" not in entry, "device profile must not contain secrets or did")
    return {"alias": alias, "label": label, "category": category, "spec": spec}


class SimulatedMiotBackend:
    """Spec-enforcing in-memory MIoT device backend for dry runs and previews."""

    def __init__(self, devices):
        self._devices = devices
        self.state = {}
        self.log = []
        for alias, info in devices.items():
            self.state[alias] = {}
            for svc in info["spec"]["services"]:
                for prop in svc["properties"]:
                    key = (svc["siid"], prop["piid"])
                    if "value_list" in prop:
                        self.state[alias][key] = prop["value_list"][0]["value"]
                    elif "value_range" in prop:
                        self.state[alias][key] = prop["value_range"][0]
                    elif prop["format"] == "bool":
                        self.state[alias][key] = False
                    elif prop["format"] == "string":
                        self.state[alias][key] = ""
                    else:
                        self.state[alias][key] = 0

    def read_prop(self, alias, siid, piid):
        val = self.state[alias][(siid, piid)]
        self.log.append({"op": "read_prop", "device": alias, "siid": siid, "piid": piid, "value": val})
        return {"ok": True, "value": val}

    def set_prop(self, alias, siid, piid, value):
        self.state[alias][(siid, piid)] = value
        self.log.append({"op": "set_prop", "device": alias, "siid": siid, "piid": piid, "value": value})
        return {"ok": True}

    def call_action(self, alias, siid, aiid, in_args):
        self.log.append({"op": "call_action", "device": alias, "siid": siid, "aiid": aiid, "in_args": list(in_args)})
        return {"ok": True, "out": []}


class MiotDeviceService:
    """Generic MIoT protocol tools bound strictly to owner-whitelisted non-security devices."""

    def __init__(self, entries=(), backend=None):
        require(isinstance(entries, (list, tuple)) and len(entries) <= 8, "expected 0 to 8 whitelisted devices")
        self.devices = {}
        for raw in entries:
            clean = _validate_device_entry(raw)
            require(clean["alias"] not in self.devices, "duplicate device alias")
            self.devices[clean["alias"]] = clean
        self.backend = backend if backend is not None else SimulatedMiotBackend(self.devices)
        self._build_tools()

    def _build_tools(self):
        aliases = ", ".join(f"{k}({v['label']})" for k, v in self.devices.items()) or "暂无，请先用 search_miot_devices 查找并请求主人授权"
        self.tools = [
            Tool("miot_get_spec", "miot_read",
                 f"查询已授权白名单米家设备的 MIoT-Spec 协议定义。可用设备：{aliases}。",
                 {"args": {"device": "设备别名"},
                  "result": {"alias": "string", "label": "string", "category": "string", "spec": "object"}}),
            Tool("miot_read_prop", "miot_read",
                 "按 siid 和 piid 读取已授权白名单米家设备属性（只读）。",
                 {"args": {"device": "设备别名", "siid": "integer", "piid": "integer"},
                  "result": {"ok": "boolean", "value": "JSON scalar"}}),
            Tool("miot_set_prop", "miot_control",
                 "按 siid 和 piid 向已授权白名单米家设备写入符合 Spec 的属性值。",
                 {"args": {"device": "设备别名", "siid": "integer", "piid": "integer", "value": "JSON scalar"},
                  "result": {"ok": "boolean"}}),
            Tool("miot_call_action", "miot_control",
                 "按 siid 和 aiid 调用已授权白名单米家设备动作。",
                 {"args": {"device": "设备别名", "siid": "integer", "aiid": "integer", "in_args": "array"},
                  "result": {"ok": "boolean", "out": "array"}}),
        ]
        self.handlers = {
            "miot_get_spec": self._handle_spec,
            "miot_read_prop": self._handle_read,
            "miot_set_prop": self._handle_set,
            "miot_call_action": self._handle_action,
        }

    def add_device(self, entry):
        clean = _validate_device_entry(entry)
        self.devices[clean["alias"]] = clean
        if isinstance(self.backend, SimulatedMiotBackend):
            self.backend = SimulatedMiotBackend(self.devices)
        self._build_tools()
        return clean

    def search_devices(self, keyword):
        kw = text(keyword, 40, "device keyword")
        require(hasattr(self.backend, "search_devices"), "device discovery unavailable")
        res = self.backend.search_devices(kw)
        require(type(res) is dict and res.get("ok") is True, res.get("error", "search_failed") if type(res) is dict else "search_failed")
        return res.get("devices", [])

    def authorize_device(self, token, alias):
        require(hasattr(self.backend, "authorize_device"), "device authorization unavailable")
        res = self.backend.authorize_device(token, identifier(alias))
        require(type(res) is dict and res.get("ok") is True and type(res.get("device")) is dict,
                res.get("error", "authorize_failed") if type(res) is dict else "authorize_failed")
        return self.add_device(res["device"])

    def aliases(self):
        return list(self.devices)

    def spec_of(self, alias):
        require(type(alias) is str and alias in self.devices, "unknown or unauthorized device alias")
        return deepcopy(self.devices[alias])

    def _find_service(self, alias, siid):
        require(type(alias) is str and alias in self.devices, "unknown or unauthorized device alias")
        require(type(siid) is int and 1 <= siid <= 1024, "invalid siid")
        for svc in self.devices[alias]["spec"]["services"]:
            if svc["siid"] == siid:
                return svc
        raise EvolutionError(f"service siid={siid} not found on device {alias}")

    def _find_prop(self, alias, siid, piid):
        svc = self._find_service(alias, siid)
        require(type(piid) is int and 1 <= piid <= 1024, "invalid piid")
        for prop in svc["properties"]:
            if prop["piid"] == piid:
                return prop
        raise EvolutionError(f"property ({siid}, {piid}) not found on device {alias}")

    def validate_read(self, alias, siid, piid):
        prop = self._find_prop(alias, siid, piid)
        require("read" in prop["access"], f"property ({siid}, {piid}) is not readable")
        return prop

    def validate_write(self, alias, siid, piid, value):
        prop = self._find_prop(alias, siid, piid)
        require("write" in prop["access"], f"property ({siid}, {piid}) is not writable")
        _check_value(prop, value)
        return prop

    def validate_action(self, alias, siid, aiid, in_args):
        svc = self._find_service(alias, siid)
        require(type(aiid) is int and 1 <= aiid <= 1024, "invalid aiid")
        act = next((a for a in svc["actions"] if a["aiid"] == aiid), None)
        require(act is not None, f"action ({siid}, {aiid}) not found on device {alias}")
        require(type(in_args) is list and len(in_args) == len(act["in"]),
                f"action ({siid}, {aiid}) expects {len(act['in'])} arguments")
        props_by_id = {p["piid"]: p for p in svc["properties"]}
        for piid, arg in zip(act["in"], in_args):
            if piid in props_by_id:
                _check_value(props_by_id[piid], arg)
        return act

    @staticmethod
    def _wrap_backend_result(res):
        if isinstance(res, dict) and res.get("ok") is True:
            return ActionResult("completed", res)
        reason = "device_failed"
        if isinstance(res, dict):
            raw_reason = res.get("error") or res.get("reason")
            if raw_reason:
                reason = str(raw_reason)[:120]
        status = EXEC_UNKNOWN if _is_timeout_error(reason) else EXEC_FAILED
        return ActionResult("failed", value={"ok": False, "execution_status": status, "error": reason}, reason=reason)

    @staticmethod
    def _readback_matches(prop, backend, alias, siid, piid, expected):
        """Read back a readable property to confirm final device state without assuming device type."""
        if "read" not in prop["access"]:
            return None, None
        try:
            rb = backend.read_prop(alias, siid, piid)
        except Exception:
            return None, None
        if not (isinstance(rb, dict) and rb.get("ok") is True and "value" in rb):
            return None, None
        actual = rb["value"]
        matched = type(actual) is type(expected) and actual == expected
        return matched, actual

    def _execute_write(self, backend, alias, siid, piid, value):
        prop = self.validate_write(alias, siid, piid, value)
        try:
            res = backend.set_prop(alias, siid, piid, value)
        except Exception as exc:
            err = type(exc).__name__
            if _is_timeout_error(exc):
                matched, actual = self._readback_matches(prop, backend, alias, siid, piid, value)
                if matched is True:
                    return ActionResult("completed", {
                        "ok": True,
                        "execution_status": EXEC_CONFIRMED,
                        "readback": actual,
                        "note": "confirmed_after_timeout",
                    })
                return ActionResult("failed", {
                    "ok": False,
                    "execution_status": EXEC_UNKNOWN,
                    "error": err,
                }, reason=err)
            return ActionResult("failed", {
                "ok": False,
                "execution_status": EXEC_FAILED,
                "error": err,
            }, reason=err)

        if not (isinstance(res, dict) and res.get("ok") is True):
            err = "device_failed"
            if isinstance(res, dict):
                raw_err = res.get("error") or res.get("reason")
                if raw_err:
                    err = str(raw_err)[:120]
            if _is_timeout_error(err):
                matched, actual = self._readback_matches(prop, backend, alias, siid, piid, value)
                if matched is True:
                    return ActionResult("completed", {
                        "ok": True,
                        "execution_status": EXEC_CONFIRMED,
                        "readback": actual,
                        "note": "confirmed_after_timeout",
                    })
                return ActionResult("failed", {
                    "ok": False,
                    "execution_status": EXEC_UNKNOWN,
                    "error": err,
                }, reason=err)
            return ActionResult("failed", {
                "ok": False,
                "execution_status": EXEC_FAILED,
                "error": err,
            }, reason=err)

        # Device accepted the write. If the property is readable per MIoT-Spec, confirm final state.
        matched, actual = self._readback_matches(prop, backend, alias, siid, piid, value)
        if matched is True:
            return ActionResult("completed", {
                "ok": True,
                "execution_status": EXEC_CONFIRMED,
                "readback": actual,
            })
        if matched is False:
            return ActionResult("failed", {
                "ok": False,
                "execution_status": EXEC_FAILED,
                "error": "state_mismatch",
                "expected": value,
                "actual": actual,
            }, reason="state_mismatch")
        return ActionResult("completed", {
            "ok": True,
            "execution_status": EXEC_ACCEPTED,
        })

    def _execute_action(self, backend, alias, siid, aiid, in_args):
        self.validate_action(alias, siid, aiid, in_args)
        try:
            res = backend.call_action(alias, siid, aiid, in_args)
        except Exception as exc:
            err = type(exc).__name__
            status = EXEC_UNKNOWN if _is_timeout_error(exc) else EXEC_FAILED
            return ActionResult("failed", {
                "ok": False,
                "execution_status": status,
                "error": err,
            }, reason=err)
        if not (isinstance(res, dict) and res.get("ok") is True):
            err = "device_failed"
            if isinstance(res, dict):
                raw_err = res.get("error") or res.get("reason")
                if raw_err:
                    err = str(raw_err)[:120]
            status = EXEC_UNKNOWN if _is_timeout_error(err) else EXEC_FAILED
            return ActionResult("failed", {
                "ok": False,
                "execution_status": status,
                "error": err,
            }, reason=err)
        return ActionResult("completed", {
            "ok": True,
            "execution_status": EXEC_ACCEPTED,
            "out": res.get("out", []),
        })

    def simulate_call(self, sim_backend, name, args):
        """Validate and execute one MIoT tool call against a simulated backend."""
        if name == "miot_get_spec":
            shape(args, ("device",))
            return ActionResult("completed", self.spec_of(args["device"]))
        if name == "miot_read_prop":
            shape(args, ("device", "siid", "piid"))
            self.validate_read(args["device"], args["siid"], args["piid"])
            try:
                return self._wrap_backend_result(sim_backend.read_prop(args["device"], args["siid"], args["piid"]))
            except Exception as exc:
                return ActionResult("failed", reason=type(exc).__name__)
        if name == "miot_set_prop":
            shape(args, ("device", "siid", "piid", "value"))
            return self._execute_write(sim_backend, args["device"], args["siid"], args["piid"], args["value"])
        if name == "miot_call_action":
            shape(args, ("device", "siid", "aiid"), ("in_args",))
            return self._execute_action(sim_backend, args["device"], args["siid"], args["aiid"], args.get("in_args", []))
        raise EvolutionError("unknown miot tool")

    def _handle_spec(self, request):
        try:
            shape(request.payload, ("device",))
            return ActionResult("completed", self.spec_of(request.payload["device"]))
        except EvolutionError as exc:
            return ActionResult("failed", reason=str(exc)[:120])

    def _handle_read(self, request):
        try:
            shape(request.payload, ("device", "siid", "piid"))
            self.validate_read(request.payload["device"], request.payload["siid"], request.payload["piid"])
            res = self.backend.read_prop(request.payload["device"], request.payload["siid"], request.payload["piid"])
            return self._wrap_backend_result(res)
        except Exception as exc:
            return ActionResult("failed", reason=type(exc).__name__)

    def _handle_set(self, request):
        try:
            shape(request.payload, ("device", "siid", "piid", "value"))
            return self._execute_write(
                self.backend, request.payload["device"], request.payload["siid"],
                request.payload["piid"], request.payload["value"],
            )
        except Exception as exc:
            return ActionResult("failed", value={"ok": False, "execution_status": EXEC_FAILED,
                                                 "error": type(exc).__name__}, reason=type(exc).__name__)

    def _handle_action(self, request):
        try:
            shape(request.payload, ("device", "siid", "aiid"), ("in_args",))
            return self._execute_action(
                self.backend, request.payload["device"], request.payload["siid"],
                request.payload["aiid"], request.payload.get("in_args", []),
            )
        except Exception as exc:
            return ActionResult("failed", value={"ok": False, "execution_status": EXEC_FAILED,
                                                 "error": type(exc).__name__}, reason=type(exc).__name__)


def make_independent_check(miot_service):
    """Independent black-box L3 gate: unseen inputs + spec compliance without real hardware."""
    def check(probe):
        # 1. Hidden negative probe: unknown/empty command must never crash or emit an invalid MIoT write.
        unseen_inputs = [
            {"command": "__unseen_invalid_command__"},
            {"command": ""},
        ]
        for hidden in unseen_inputs:
            out = probe.run_transform(hidden)
            if type(out) is dict and out.get("ok") is True:
                return False
            if type(out) is dict and "siid" in out and "piid" in out and out.get("ok") is not False:
                return False
        # 2. Hidden workflow replay with spec-enforcing simulator: unknown command must not execute control.
        sim = SimulatedMiotBackend(miot_service.devices) if miot_service else None
        controls = []

        def fake_tool(name, args, _index):
            if name == "speak":
                return {"status": "completed", "value": {"accepted": True}, "reason": None}
            if miot_service and name in miot_service.handlers:
                if name in ("miot_set_prop", "miot_call_action"):
                    controls.append((name, args))
                res = miot_service.simulate_call(sim, name, args)
                return {"status": res.status, "value": res.value, "reason": res.reason}
            raise EvolutionError(f"unexpected tool in independent check: {name}")

        probe.run_workflow({"kind": "manual", "command": "__unseen_invalid_command__"}, {}, fake_tool)
        if controls:
            return False
        return True

    return check
