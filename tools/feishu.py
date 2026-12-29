"""Authenticated Feishu owner ingress and the Outbox-only notification sender."""

from dataclasses import dataclass
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
from uuid import NAMESPACE_URL, uuid5

from core.outbox import Delivery, SendResult
from core.permissions import OwnerBinding, OwnerMessage


_LOG = logging.getLogger(__name__)
_CLI = "/usr/local/bin/lark-cli"
_MAX_TEXT = 8000
_MAX_ATTACHMENTS = 8
_MAX_VIDEO = 28 * 1024 * 1024
_MAX_IMAGE = 8 * 1024 * 1024
_ID_SUFFIX = r"[A-Za-z0-9_-]{1,128}"
_REJECTIONS = {"400", "401", "403", "413", "415", "422", "234001", "99991672"}
_ERROR_TYPES = {"network", "api", "auth", "config", "validation", "permission", "rate_limit", "internal"}


def _is_id(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + _ID_SUFFIX, value) is not None


def _binding_valid(binding):
    return (
        isinstance(binding, OwnerBinding)
        and _is_id(binding.sender_id, "ou_")
        and _is_id(binding.chat_id, "oc_")
    )


class FeishuIngress:
    """Accept normalized events solely through a trusted transport authenticator."""

    def __init__(self, binding, authenticate, *, clock=time.time):
        if not _binding_valid(binding) or not callable(authenticate):
            raise ValueError("expected a paired Feishu owner and trusted authenticator")
        self._binding = binding
        self._authenticate = authenticate
        self._clock = clock
        self._seen = {}
        self._lock = threading.Lock()

    def receive(self, raw):
        try:
            event = self._authenticate(raw)
        except Exception:
            return None
        if not isinstance(event, dict):
            return None
        if (
            event.get("sender_id") != self._binding.sender_id
            or event.get("chat_id") != self._binding.chat_id
            or event.get("sender_type") != "user"
            or event.get("chat_type") != "p2p"
            or event.get("message_type") != "text"
        ):
            return None
        message_id = event.get("message_id")
        text = event.get("content")
        stamp = event.get("create_time")
        if (
            not _is_id(message_id, "om_")
            or not isinstance(text, str)
            or not 0 < len(text) <= _MAX_TEXT or not text.strip() or "\x00" in text
        ):
            return None
        if isinstance(stamp, str) and re.fullmatch(r"[0-9]{1,16}", stamp):
            stamp = int(stamp)
        if type(stamp) is not int or not 0 <= stamp <= 10**16:
            return None
        created = stamp / 1000
        now = self._clock()
        if not math.isfinite(now) or not now - 300 <= created <= now + 60:
            return None
        with self._lock:
            self._seen = {key: expiry for key, expiry in self._seen.items() if expiry >= now}
            if message_id in self._seen or len(self._seen) >= 4096:
                return None
            self._seen[message_id] = created + 300
        return OwnerMessage(message_id, self._binding.sender_id, self._binding.chat_id, "p2p", text)


@dataclass(frozen=True, slots=True)
class MediaAttachment:
    """Files selected by the platform for one authorized media reference."""

    path: Path
    kind: str
    cover: Path | None = None


def _stage_media(source, folder, name, kind, *, consume=False):
    source = Path(source)
    if not source.is_absolute() or not stat.S_ISREG(source.lstat().st_mode):
        raise ValueError("invalid source")
    if os.name == "posix":
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        opened = os.fdopen(fd, "rb")
    else:
        opened = source.open("rb")
    limit = _MAX_VIDEO if kind == "video" else _MAX_IMAGE
    with opened:
        info = os.fstat(opened.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ValueError("invalid source")
        header = opened.read(12)
        if kind == "video" and header[4:8] == b"ftyp":
            extension = ".mp4"
        elif kind == "image" and header.startswith(b"\xff\xd8\xff"):
            extension = ".jpg"
        elif kind == "image" and header.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = ".png"
        else:
            raise ValueError("invalid media format")
        name += extension
        if consume and os.name == "posix":
            # Only the delivery worker opts in. Both directories are private on
            # the same tmpfs and the completed files have no other consumers.
            staged = source.rename(folder / name)
            current = staged.lstat()
            if not os.path.samestat(info, current) or current.st_size != info.st_size:
                raise ValueError("media changed during staging")
            return "./" + name
        size = len(header)
        with (folder / name).open("xb") as target:
            target.write(header)
            while chunk := opened.read(128 * 1024):
                size += len(chunk)
                if size > limit:
                    raise ValueError("media grew beyond limit")
                target.write(chunk)
        if size != info.st_size:
            raise ValueError("media changed during copy")
    return "./" + name


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _part_key(delivery, part):
    identity = _json([delivery.recipient, delivery.session_id, delivery.action_id, part])
    return str(uuid5(NAMESPACE_URL, "pineacam-door/feishu/" + identity))


def _cli_response(result):
    diagnostic = {}
    if result.returncode == 0:
        streams = (result.stdout,)
    else:
        streams = (result.stderr, result.stdout)
    for stream in streams:
        if not isinstance(stream, (bytes, str)) or len(stream) > 256 * 1024:
            continue
        try:
            parsed = json.loads(stream)
        except (ValueError, UnicodeError, RecursionError):
            continue
        if isinstance(parsed, dict) and parsed.get("ok") is True and result.returncode == 0:
            data = parsed.get("data")
            return "accepted", data if isinstance(data, dict) else {}
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            error = parsed.get("error")
            code = str(error.get("code", "")) if isinstance(error, dict) else ""
            category = error.get("type") if isinstance(error, dict) else None
            if isinstance(category, str) and category in _ERROR_TYPES:
                diagnostic["category"] = category
            if code.isascii() and code.isdecimal() and len(code) <= 9:
                diagnostic["code"] = code
            if code in _REJECTIONS:
                return "rejected", diagnostic
    return "unconfirmed", diagnostic


class FeishuSender:
    """Send small, independently staged batches solely from a claimed Outbox entry."""

    def __init__(
        self, outbox, binding, *, runner=None, resolve_media=None, enabled=False,
        cli=_CLI, profile_home="/root", app_id=None, consume_media=False,
    ):
        if not _binding_valid(binding):
            raise ValueError("expected a paired Feishu owner")
        self._outbox = outbox
        self._binding = binding
        self._enabled = enabled is True
        self._runner = self._run if runner is None else runner
        self._verify_profile = runner is None
        self._resolve_media = resolve_media
        self._consume_media = consume_media
        self._cli = Path(cli)
        self._profile_home = Path(profile_home)
        self._app_id = app_id

    def __call__(self, delivery):
        if not self._enabled:
            return SendResult("failed", {"reason": "disabled"})
        if (
            not isinstance(delivery, Delivery) or delivery.recipient != self._binding.chat_id
            or self._outbox.get(delivery.session_id, delivery.action_id) != delivery
        ):
            return SendResult("failed", {"reason": "unbound_delivery"})
        if not self._outbox.can_send(delivery):
            return self._blocked([])
        if self._verify_profile and not self._matches_profile():
            return SendResult("failed", {"reason": "profile_mismatch"})

        payload = delivery.payload
        if not isinstance(payload, dict):
            return SendResult("failed", {"reason": "invalid_payload"})
        text = payload.get("text")
        refs = payload.get("media_refs", [])
        if (
            not isinstance(text, str) or not text.strip() or len(text) > _MAX_TEXT or "\x00" in text
            or not isinstance(refs, list) or len(refs) > _MAX_ATTACHMENTS
            or not all(isinstance(ref, str) and 0 < len(ref) <= 256 for ref in refs)
        ):
            return SendResult("failed", {"reason": "invalid_payload"})
        try:
            text.encode("utf-8")
        except UnicodeError:
            return SendResult("failed", {"reason": "invalid_payload"})
        refs = list(dict.fromkeys(refs))
        parts = ["text", *(f"media:{index}" for index in range(len(refs)))]
        confirmed = self._prior_parts(delivery, parts)
        if confirmed is None:
            return SendResult("unknown", {"reason": "invalid_reconciliation"})
        if len(confirmed) == len(parts):
            return SendResult("sent", {"parts": confirmed})
        with tempfile.TemporaryDirectory(prefix="pineacam-feishu-") as temp:
            folder = Path(temp)
            commands = self._prepare(delivery, text, refs, parts, confirmed, folder)
            if isinstance(commands, SendResult):
                return commands
            send = [str(self._cli), "im", "+messages-send", "--as", "bot",
                    "--user-id", self._binding.sender_id]
            for number, (part, args) in enumerate(commands, start=len(confirmed)):
                key = _part_key(delivery, part)
                started = time.monotonic()
                status, data = self._invoke(
                    delivery, send + ["--idempotency-key", key, *args], folder, timeout=18,
                )
                if status == "blocked":
                    return self._blocked(confirmed)
                if status == "rejected":
                    return self._incomplete("rejected", confirmed, part, key, started, known_failure=True)
                if (
                    status != "accepted" or not _is_id(data.get("message_id"), "om_")
                    or data.get("chat_id", delivery.recipient) != delivery.recipient
                ):
                    reason = "send_timeout" if status == "timeout" else "send_unconfirmed"
                    return self._incomplete(reason, confirmed, part, key, started)
                confirmed.append({"part": part, "key": key, "message_id": data["message_id"]})
                if self._consume_media:
                    _LOG.info("delivery_video stage=send part=%s elapsed_ms=%.0f",
                              number or "text", (time.monotonic() - started) * 1000)
        return SendResult("sent", {"parts": confirmed})

    def _prepare(self, delivery, text, refs, parts, confirmed, folder):
        # Stage every unsent attachment locally before initiating any communication.
        commands = []
        if not confirmed:
            commands.append(("text", ["--content", _json({"text": text})]))
        attachments = []
        try:
            for index, ref in enumerate(refs):
                if index + 1 < len(confirmed):
                    continue
                part = parts[index + 1]
                started = time.monotonic()
                if not self._outbox.can_send(delivery):
                    return self._blocked(confirmed)
                attachment = self._resolve_media(delivery, ref) if self._resolve_media else None
                if not isinstance(attachment, MediaAttachment) or attachment.kind not in ("image", "video"):
                    raise ValueError("reference unavailable")
                name = f"media-{index}"
                path = _stage_media(attachment.path, folder, name, attachment.kind, consume=self._consume_media)
                cover = None
                if attachment.kind == "video":
                    cover = _stage_media(attachment.cover, folder, name + "-cover", "image",
                                         consume=self._consume_media)
                attachments.append((part, path, cover))
        except Exception as exc:
            reason = "insufficient_memory" if isinstance(exc, MemoryError) else "attachment_unavailable"
            return self._incomplete(
                reason, confirmed, part, _part_key(delivery, part), started, known_failure=True,
            )

        # Upload and send are distinct requests. A pause can take effect between them.
        for part, path, cover in attachments:
            uploads = [(path, "image")] if cover is None else [(path, "video"), (cover, "image")]
            keys = []
            for filename, kind in uploads:
                started = time.monotonic()
                status, key = self._upload(delivery, filename, kind, folder)
                if status == "blocked":
                    return self._blocked(confirmed)
                if status != "accepted":
                    return self._incomplete(
                        "upload_" + status, confirmed, part, _part_key(delivery, part), started,
                        known_failure=True, resource=kind,
                    )
                keys.append(key)
                if self._consume_media:
                    _LOG.info("delivery_video stage=upload part=%d resource=%s elapsed_ms=%.0f",
                              int(part.split(":")[1]) + 1, kind, (time.monotonic() - started) * 1000)
                    (folder / filename).unlink(missing_ok=True)
            args = ["--image", keys[0]] if cover is None else [
                "--video", keys[0], "--video-cover", keys[1],
            ]
            commands.append((part, args))
        return commands

    def _upload(self, delivery, path, kind, folder):
        if kind == "video":
            resource, key_type = "files", "file"
            data = {"file_type": "mp4", "file_name": Path(path).name}
        else:
            resource, key_type = "images", "image"
            data = {"image_type": "message"}
        argv = [str(self._cli), "im", resource, "create", "--as", "bot",
                "--data", _json(data), "--file", path]
        status, result = self._invoke(delivery, argv, folder, timeout=90)
        key = result.get(f"{key_type}_key")
        if status == "accepted" and not _is_id(key, "file_" if kind == "video" else "img_"):
            status = "unconfirmed"
        return status, key

    def _invoke(self, delivery, argv, folder, *, timeout):
        if self._verify_profile and not self._matches_profile():
            return "rejected", {}
        if not self._outbox.can_send(delivery):
            return "blocked", {}
        try:
            result = self._runner(argv, cwd=folder, timeout=timeout)
            status, data = _cli_response(result)
            if self._consume_media and status != "accepted":
                _LOG.error("delivery_video stage=cli exit=%d result=%s category=%s code=%s",
                           result.returncode, status, data.get("category", "-"), data.get("code", "-"))
            return status, data
        except (subprocess.TimeoutExpired, TimeoutError):
            return "timeout", {}
        except Exception as exc:
            if self._consume_media:
                _LOG.error("delivery_video stage=cli error=%s", type(exc).__name__)
            return "unconfirmed", {}

    def _blocked(self, confirmed):
        if confirmed:
            return SendResult("unknown", {"parts": confirmed, "reason": "partial_blocked"})
        return SendResult("retry", {"reason": "blocked"}, retry_at=self._outbox.store.clock())

    @staticmethod
    def _incomplete(reason, confirmed, part, key, started, *, known_failure=False, resource=None):
        status = "failed" if known_failure and not confirmed else "unknown"
        receipt = {"reason": reason, "parts": confirmed, "part": part, "key": key,
                   "elapsed_ms": round((time.monotonic() - started) * 1000)}
        if resource is not None:
            receipt["resource"] = resource
        return SendResult(status, receipt)

    @staticmethod
    def _prior_parts(delivery, parts):
        if delivery.receipt is None:
            return []
        if not isinstance(delivery.receipt, dict):
            return None
        confirmed = delivery.receipt.get("parts", [])
        if not isinstance(confirmed, list) or len(confirmed) > len(parts):
            return None
        if any(
            not isinstance(entry, dict) or entry.get("part") != part
            or entry.get("key") != _part_key(delivery, part)
            or not _is_id(entry.get("message_id"), "om_")
            for part, entry in zip(parts, confirmed)
        ):
            return None
        return [{field: entry[field] for field in ("part", "key", "message_id")} for entry in confirmed]

    def _matches_profile(self):
        if (
            not self._cli.is_absolute() or not self._profile_home.is_absolute()
            or not _is_id(self._app_id, "cli_")
        ):
            return False
        try:
            config = self._profile_home / ".lark-cli" / "config.json"
            with config.open("rb") as source:
                profile = json.loads(source.read(128 * 1024))
            apps = profile.get("apps") if isinstance(profile, dict) else None
            return (
                isinstance(apps, list) and len(apps) == 1 and isinstance(apps[0], dict)
                and apps[0].get("appId") == self._app_id
            )
        except (OSError, ValueError, UnicodeError, RecursionError):
            return False

    def _run(self, argv, *, cwd, timeout):
        options = {
            "cwd": cwd,
            "env": {
                "HOME": str(self._profile_home), "LANG": "C.UTF-8",
                "PATH": "/usr/local/bin:/usr/bin:/bin", "NO_COLOR": "1",
            },
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "posix":
            options["start_new_session"] = True
        if self._consume_media and "--file" in argv:
            # Keep one CPU free for the camera and collect multipart buffers promptly.
            options["env"].update(GOMAXPROCS="1", GOMEMLIMIT="40MiB", GOGC="40")
        with subprocess.Popen(argv, **options) as process:
            if self._consume_media and "--file" in argv and hasattr(os, "setpriority"):
                try:
                    os.setpriority(os.PRIO_PROCESS, process.pid, 8)
                except OSError:
                    pass  # The CLI may already have exited. Always collect the result.
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                process.communicate()
                raise
            return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
