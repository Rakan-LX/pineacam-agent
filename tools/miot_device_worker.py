"""Isolated MIoT device worker. Only whitelisted non-security aliases are reachable."""

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tools.entry_source import access_token
from tools.miot_device import FORBIDDEN_CATEGORIES, sanitize_spec


_STATE = Path("/var/lib/pineacam-mijia")
_BINDINGS = _STATE / "device_bindings.json"
_PENDING = _STATE / "pending_devices.json"
_FORBIDDEN_WORDS = tuple(FORBIDDEN_CATEGORIES) + ("door", "guard", "monitor", "ipc", "cam")


def _atomic_write(path, data):
    with TemporaryDirectory(dir=_STATE) as folder:
        tmp = Path(folder) / path.name
        with tmp.open("x", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def load_bindings():
    if not _BINDINGS.exists():
        return {}
    raw = json.loads(_BINDINGS.read_text(encoding="utf-8"))
    if type(raw) is not dict:
        raise ValueError("invalid device bindings")
    result = {}
    for alias, entry in raw.items():
        if (type(entry) is not dict or entry.get("category") in FORBIDDEN_CATEGORIES
                or type(entry.get("did")) is not str or not entry["did"].strip()):
            raise ValueError("forbidden or invalid device binding")
        result[alias] = entry["did"]
    return result


def _is_forbidden(name, model, spec_type):
    blob = f"{name} {model} {spec_type}".lower()
    if any(word in blob for word in _FORBIDDEN_WORDS):
        return True
    if any(word in name for word in ("门锁", "摄像头", "摄像机", "门磁", "网关", "监控", "报警")):
        return True
    return False


def _infer_category(model, spec_type):
    parts = str(spec_type).split(":")
    if len(parts) >= 4 and parts[0] == "urn":
        cat = re.sub(r"[^a-z0-9_]", "_", parts[3].lower()).strip("_")
        if cat and cat not in FORBIDDEN_CATEGORIES:
            return cat[:32]
    m_parts = str(model).split(".")
    if len(m_parts) >= 2:
        cat = re.sub(r"[^a-z0-9_]", "_", m_parts[1].lower()).strip("_")
        if cat and cat not in FORBIDDEN_CATEGORIES:
            return cat[:32]
    return "appliance"


def _fetch_spec(spec_type, model):
    if not spec_type:
        req = Request("https://miot-spec.org/miot-spec-v2/instances?status=released",
                      headers={"User-Agent": "pineacam-l3/1.0"})
        with urlopen(req, timeout=15) as resp:
            catalog = json.loads(resp.read().decode("utf-8"))
        hits = [x for x in catalog.get("instances", []) if x.get("model") == model]
        if not hits:
            raise ValueError("spec not found")
        spec_type = hits[-1]["type"]
    req = Request("https://miot-spec.org/miot-spec-v2/instance?" + urlencode({"type": spec_type}),
                  headers={"User-Agent": "pineacam-l3/1.0"})
    with urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    return sanitize_spec(raw)


async def run_one(request):
    from miot.cloud import MIoTActionParam, MIoTGetPropertyParam, MIoTHttpClient, MIoTSetPropertyParam

    op = request.get("op")
    if op == "search_devices":
        keyword = str(request.get("keyword", "")).strip().lower()
        if not 1 <= len(keyword) <= 40:
            return {"ok": False, "error": "invalid_keyword"}
        client = MIoTHttpClient("cn", await access_token(600))
        try:
            devices = await asyncio.wait_for(client.get_devices_async(), timeout=15)
        finally:
            await client.deinit_async()
        items = list(devices.values()) if isinstance(devices, dict) else list(devices or [])
        pending = {}
        results = []
        for idx, dev in enumerate(items, 1):
            name = str(getattr(dev, "name", "") or "")
            model = str(getattr(dev, "model", "") or "")
            spec_type = str(getattr(dev, "spec_type", "") or getattr(dev, "urn", "") or "")
            did = str(getattr(dev, "did", "") or "")
            if not did or _is_forbidden(name, model, spec_type):
                continue
            if keyword in name.lower() or keyword in model.lower() or keyword in spec_type.lower():
                token = f"cand_{len(results) + 1}"
                category = _infer_category(model, spec_type)
                pending[token] = {"did": did, "name": name, "model": model,
                                  "spec_type": spec_type, "category": category}
                results.append({"token": token, "label": name, "model": model,
                                "category": category, "online": bool(getattr(dev, "online", False))})
                if len(results) >= 5:
                    break
        _atomic_write(_PENDING, pending)
        return {"ok": True, "devices": results}

    if op == "authorize_device":
        token = str(request.get("token", ""))
        alias = str(request.get("alias", ""))
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", alias) or not _PENDING.exists():
            return {"ok": False, "error": "invalid_request"}
        pending = json.loads(_PENDING.read_text(encoding="utf-8"))
        chosen = pending.get(token)
        if not chosen or _is_forbidden(chosen["name"], chosen["model"], chosen["spec_type"]):
            return {"ok": False, "error": "candidate_not_found"}
        spec = _fetch_spec(chosen["spec_type"], chosen["model"])
        bindings = json.loads(_BINDINGS.read_text(encoding="utf-8")) if _BINDINGS.exists() else {}
        bindings[alias] = {"did": chosen["did"], "model": chosen["model"], "category": chosen["category"]}
        _atomic_write(_BINDINGS, bindings)
        return {"ok": True, "device": {"alias": alias, "label": chosen["name"],
                                       "category": chosen["category"], "spec": spec}}

    bindings = load_bindings()
    alias = request.get("device")
    if alias not in bindings:
        return {"ok": False, "error": "unauthorized_device"}
    did = bindings[alias]
    client = MIoTHttpClient("cn", await access_token(600))
    try:
        if op == "read_prop":
            param = MIoTGetPropertyParam(did=did, siid=request["siid"], piid=request["piid"])
            rows = await asyncio.wait_for(client.get_props_async(params=[param]), timeout=8)
            if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("code") != 0:
                return {"ok": False, "value": None}
            return {"ok": True, "value": rows[0].get("value")}
        if op == "set_prop":
            param = MIoTSetPropertyParam(did=did, siid=request["siid"], piid=request["piid"],
                                         value=request["value"])
            rows = await asyncio.wait_for(client.set_props_async(params=[param]), timeout=8)
            ok = isinstance(rows, list) and len(rows) == 1 and rows[0].get("code") == 0
            return {"ok": ok}
        if op == "call_action":
            param = MIoTActionParam(did=did, siid=request["siid"], aiid=request["aiid"],
                                    in_=request.get("in_args", []))
            res = await asyncio.wait_for(client.action_async(param=param), timeout=8)
            ok = isinstance(res, dict) and res.get("code") == 0
            return {"ok": ok, "out": res.get("out", []) if ok else []}
        return {"ok": False, "error": "unknown_op"}
    finally:
        await client.deinit_async()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        if os.geteuid() == 0:
            raise PermissionError
        raw = sys.stdin.buffer.read(16 * 1024 + 1)
        if not 0 < len(raw) <= 16 * 1024:
            raise ValueError("invalid payload")
        reply = asyncio.run(run_one(json.loads(raw.decode("utf-8"))))
        print(json.dumps(reply, ensure_ascii=False), flush=True)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
