"""ModelBest JSON and authorized frame requests for the platform."""

import base64
from copy import deepcopy
from hashlib import sha256
import http.client
import json
import math
import os
import queue
import re
import stat
import threading
import time


VISION_MODEL = "MiniCPM-V-4.7-35B-A3B"
_TEXT_JSON_MODELS = frozenset({"MiniCPM5-15B-A2.5B", "MiniCPM5-2B"})
MAP_URL = "https://api.modelbest.cn/v1/chat/completions"
_MAX_JSON = 512 * 1024
_MAX_FRAME = 2 * 1024 * 1024
_MAX_REQUEST = 9 * 1024 * 1024
_PRESENCE = ("present", "departed", "uncertain")
_FRAME_ROLES = ("baseline", "previous", "current")
_FRAME_FIELDS = {"frame_ref": "current", "previous_frame_ref": "previous", "baseline_ref": "baseline"}


class MAPError(RuntimeError):
    """Expose only a bounded error category and, when relevant, an HTTP status."""

    def __init__(self, kind, status=None, *, detail=None):
        self.kind = kind
        self.status = status
        self.detail = detail
        super().__init__(f"MAP {kind}" if status is None else f"MAP HTTP {status}")


def _read_key(path):
    # Refuse links and special files before any key bytes are read.
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise MAPError("key_permissions")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                or info.st_nlink != 1
                or not 0 < info.st_size <= 4096
            ):
                raise MAPError("key_permissions")
            key = source.read(4097).strip()
    except (OSError, ValueError, TypeError):
        raise MAPError("key_unavailable") from None
    if not re.fullmatch(rb"[\x21-\x7e]{1,4096}", key):
        raise MAPError("key_format")
    return key.decode("ascii")


def _post(url, *, headers, body, timeout):
    if url != MAP_URL:
        raise MAPError("endpoint")
    # HTTPSConnection verifies the server and does not follow redirects.
    connection = http.client.HTTPSConnection("api.modelbest.cn", timeout=timeout)
    try:
        connection.request("POST", "/v1/chat/completions", body, headers)
        with connection.getresponse() as response:
            status = response.status
            return status, response.read(_MAX_JSON + 1) if status == 200 else b""
    finally:
        connection.close()


def _unique_object(pairs):
    decoded = {}
    for key, value in pairs:
        if key in decoded:
            raise ValueError("duplicate key")
        decoded[key] = value
    return decoded


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _json_object(raw):
    decoded = json.loads(
        raw, object_pairs_hook=_unique_object, parse_constant=_finite, parse_float=_finite,
    )
    if not isinstance(decoded, dict):
        raise ValueError("expected an object")
    return decoded


def _encode(data):
    try:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise MAPError("request_format") from None


class MAPClient:
    """A bounded ModelBest client with an injectable HTTP transport."""

    def __init__(
        self, key_file=None, *, model=VISION_MODEL, allowed_models=None, transport=None,
        timeout=12.0, max_concurrent=1, min_interval=0.25,
    ):
        if (
            type(max_concurrent) is not int or max_concurrent < 1
            or not math.isfinite(timeout) or timeout <= 0
            or not math.isfinite(min_interval) or min_interval < 0
        ):
            raise ValueError("invalid MAP limits")
        models = frozenset(allowed_models) if allowed_models is not None else frozenset({model})
        if model not in models or not all(isinstance(name, str) and name.strip() for name in models):
            raise ValueError("invalid MAP model configuration")
        if transport is not None and not callable(transport):
            raise TypeError("MAP transport must be callable")
        if key_file is None and transport is None:
            raise MAPError("key_required")
        self._key = _read_key(key_file) if key_file is not None else None
        self._model = model
        self._models = models
        self._transport = transport if transport is not None else _post
        self._timeout = timeout
        self._interval = min_interval
        self._capacity = threading.BoundedSemaphore(max_concurrent)
        self._lock = threading.Lock()
        self._next_request = 0.0

    def complete_json(self, system_prompt, data, *, model=None):
        """Pass structured input as untrusted user data and decode one object."""
        return self._complete(system_prompt, _encode(data), model=model, json_request=True)

    def _complete(self, system_prompt, content, *, model=None, json_request=False, authorize=None):
        model = self._model if model is None else model
        if not isinstance(model, str) or model not in self._models:
            raise MAPError("model_not_allowed")
        if not isinstance(system_prompt, str) or not system_prompt.strip():
            raise MAPError("request_format")
        text_json = json_request and model in _TEXT_JSON_MODELS
        try:
            request = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
                "stream": False,
                "temperature": 0,
                "max_tokens": 4096 if text_json else 1024,
            }
            if text_json:
                request["chat_template_kwargs"] = {"enable_thinking": False}
            body = _encode(request).encode("utf-8")
        except UnicodeError:
            raise MAPError("request_format") from None
        if len(body) > _MAX_REQUEST:
            raise MAPError("request_too_large")
        status, raw = self._request(body) if authorize is None else self._request(body, authorize=authorize)
        if type(status) is not int or not 100 <= status <= 599:
            raise MAPError("response_format")
        if status != 200:
            raise MAPError("http_status", status)
        if not isinstance(raw, bytes) or len(raw) > _MAX_JSON:
            raise MAPError("response_format")
        issue = "response_envelope"
        try:
            response = _json_object(raw)
            choices = response["choices"]
            if not isinstance(choices, list) or len(choices) != 1:
                raise ValueError("invalid choices")
            choice = choices[0]
            finish_reason = choice.get("finish_reason", None if text_json else "stop")
            if finish_reason != "stop":
                issue = "token_limit" if finish_reason == "length" else "unfinished_response"
                raise ValueError("unfinished response")
            issue = "response_message"
            message = choice["message"]
            if (
                message.get("role", "assistant") != "assistant" or message.get("tool_calls")
                or message.get("function_call")
            ):
                raise ValueError("invalid response message")
            content = message["content"].strip()
            if text_json and content.startswith("<think>"):
                issue = "thinking_wrapper"
                reasoning, closing, content = content[len("<think>"):].partition("</think>")
                if not closing or "<think>" in reasoning:
                    raise ValueError("invalid opening thinking block")
                content = content.lstrip()
            issue = "answer_json"
            fence = chr(96) * 3
            if content.startswith(fence + "json\n") and content.endswith("\n" + fence):
                content = content[8:-4].strip()
            return _json_object(content)
        except (AttributeError, KeyError, ValueError, TypeError, UnicodeError, RecursionError):
            raise MAPError("response_format", detail=issue) from None

    def _request(self, body, *, authorize=None):
        if not self._capacity.acquire(blocking=False):
            raise MAPError("busy")
        with self._lock:
            now = time.monotonic()
            if now < self._next_request:
                self._capacity.release()
                raise MAPError("rate_limited")
            self._next_request = now + self._interval
        result = queue.Queue(maxsize=1)
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self._key is not None:
            headers["Authorization"] = "Bearer " + self._key

        def exchange():
            try:
                try:
                    allowed = authorize is None or authorize() is True
                except Exception:
                    allowed = False
                if allowed:
                    status, response = self._transport(
                        MAP_URL, headers=headers, body=body, timeout=self._timeout,
                    )
                    outcome = (status, response)
                else:
                    outcome = MAPError("observation_not_authorized")
            except TimeoutError:
                outcome = MAPError("timeout")
            except Exception:
                outcome = MAPError("transport")
            finally:
                self._capacity.release()
            result.put(outcome)

        worker = threading.Thread(target=exchange, name="map-request", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self._capacity.release()
            raise MAPError("transport") from None
        try:
            outcome = result.get(timeout=self._timeout)
        except queue.Empty:
            # A stalled worker holds its slot until the transport returns.
            raise MAPError("timeout") from None
        if isinstance(outcome, MAPError):
            raise outcome
        return outcome


def _remove_unavailable(data, available, *, roles=None):
    if isinstance(data, dict):
        for key, value in list(data.items()):
            if key in _FRAME_FIELDS:
                if (
                    not isinstance(value, str) or value not in available
                    or (roles is not None and roles[_FRAME_FIELDS[key]] != value)
                ):
                    del data[key]
            else:
                _remove_unavailable(value, available, roles=roles)
    elif isinstance(data, list):
        for value in data:
            _remove_unavailable(value, available, roles=roles)


class MAPDecision:
    """Bind only platform-authorized JPEGs to an injected decision request."""

    def __init__(self, client, resolve_frame=None, *, diagnostics=None, validate=None):
        self._client = client
        self._resolve_frame = resolve_frame
        self._diagnostics = diagnostics
        self._validate = validate

    def __call__(self, request):
        data = deepcopy({
            key: request.get(key) for key in ("task", "task_revisions", "session_id", "event", "memory")
        })
        task = data["task"]
        permissions = task.get("permissions") if isinstance(task, dict) else None
        granted = isinstance(permissions, (list, tuple)) and "observe" in permissions
        frames = request.get("frames")
        images = {}
        refs = {}
        missing = []
        fingerprints = {}
        for role in _FRAME_ROLES:
            reference = frames.get(role) if isinstance(frames, dict) else None
            refs[role] = None
            if not isinstance(reference, str) or not reference:
                continue
            jpeg = self._frame(request, role, reference) if granted else None
            if jpeg is None:
                missing.append(role)
                continue
            refs[role] = reference
            fingerprint = sha256(jpeg).digest()
            fingerprints[reference] = fingerprint
            # Keep the image of the latest role last, even when its bytes repeat.
            if fingerprint in images:
                labels, _ = images.pop(fingerprint)
                labels[role] = reference
            else:
                labels = {role: reference}
            images[fingerprint] = (labels, jpeg)
        available = set(fingerprints)
        _remove_unavailable(data["event"], available, roles=refs)
        _remove_unavailable(data["memory"], available)
        data["frames"] = refs
        data["unavailable_frame_roles"] = missing
        parts = [{"type": "text", "text": _encode(data)}]
        for labels, jpeg in images.values():
            parts.append({"type": "text", "text": _encode({"frame_roles": labels})})
            url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": url}})
        content = parts if images else parts[0]["text"]
        if self._validate is None:
            decision = self._client._complete(request.get("system_prompt"), content)
        else:
            decision = self._client._complete(
                request.get("system_prompt"), content, authorize=lambda: self._validate(request, refs),
            )
        raw_presence = decision.get("presence")
        reason = self._presence_gate(decision, refs["current"], data["memory"])
        self._bind_evidence(decision, refs["current"], fingerprints)
        if self._diagnostics is not None:
            try:
                self._diagnostics({
                    "raw_presence": raw_presence if raw_presence in _PRESENCE else None,
                    "presence": decision.get("presence") if decision.get("presence") in _PRESENCE else None,
                    "reason": reason,
                })
            except Exception:
                pass
        return decision

    @staticmethod
    def _presence_gate(decision, current, memory):
        presence = decision.get("presence")
        prior = memory if isinstance(memory, dict) else {}
        departure = prior.get("departure_event_id")
        was_present = (
            prior.get("seen_present") is True
            or prior.get("presence") == "present"
            or (
                prior.get("presence") == "departed"
                and isinstance(departure, str) and bool(departure.strip())
            )
        )
        reason = None
        if current is None:
            reason = "current_frame_unavailable"
        elif presence == "departed" and not was_present:
            reason = "departure_without_presence"
        if reason is not None:
            if presence in ("present", "departed"):
                decision["presence"] = "uncertain"
            decision.pop("summary", None)
            decision.pop("verification", None)
        return reason

    @staticmethod
    def _bind_evidence(decision, current, fingerprints):
        verification = decision.get("verification")
        if not isinstance(verification, dict):
            return
        claimed = verification.get("evidence_refs")
        if not isinstance(claimed, list):
            verification["evidence_refs"] = []
            return
        accepted = [current] if current is not None and current in claimed else []
        seen = {fingerprints[current]} if current is not None else set()
        for ref in claimed:
            if isinstance(ref, str) and ref in fingerprints and fingerprints[ref] not in seen:
                accepted.append(ref)
                seen.add(fingerprints[ref])
        verification["evidence_refs"] = accepted

    def _frame(self, request, role, reference):
        if self._resolve_frame is None:
            return None
        try:
            jpeg = self._resolve_frame(request, role, reference)
        except Exception:
            return None
        if (
            isinstance(jpeg, bytes) and 4 < len(jpeg) <= _MAX_FRAME
            and jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")
        ):
            return jpeg
        return None
