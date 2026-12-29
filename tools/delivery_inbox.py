"""Read newly authenticated delivery DMs without taking over the Feishu subscription."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
from threading import Event, Lock, Thread
import time

from core.permissions import OwnerBinding
from skills.delivery.intent import IntentUnavailable
from skills.delivery.owner_instruction import owner_instruction
from tools.feishu import FeishuIngress, _is_id


_OWNER = "/root/.config/pineacam-door/feishu-owner.json"
_RECEIPTS = "/var/lib/pineacam-door/door.sqlite"
_CLI = "/usr/local/bin/lark-cli"
_SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
_TIMEOUT = 5
_START_TTL = 15
_MAX_JSON = 128 * 1024


def _read_json(path):
    with path.open("rb") as source:
        raw = source.read(_MAX_JSON + 1)
    if len(raw) > _MAX_JSON:
        raise ValueError("Feishu configuration exceeds the size limit")
    return json.loads(raw)


def _local_time(timestamp):
    return datetime.fromtimestamp(timestamp, _SHANGHAI)


def _item(result):
    if result.returncode or not 0 < len(result.stdout) <= _MAX_JSON:
        raise ValueError("message lookup failed")
    response = json.loads(result.stdout)
    if response.get("ok") is True:
        response = response["data"]
    if "code" in response:
        if type(response["code"]) is not int or response["code"] != 0:
            raise ValueError("message lookup failed")
        response = response["data"]
    items = response["items"]
    if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
        return items[0]
    return None


def _event(item, mid, created):
    if (
        item is None or item.get("message_id") != mid or item.get("msg_type") != "text"
        or item.get("deleted") or item.get("updated")
    ):
        return None
    stamp = item.get("create_time")
    if type(stamp) is int:
        stamp = str(stamp)
    if stamp != str(created):
        return None
    sender = item.get("sender")
    body = item.get("body")
    if not isinstance(sender, dict) or sender.get("id_type") != "open_id" or not isinstance(body, dict):
        return None
    try:
        content = json.loads(body["content"])
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
    if not isinstance(content, dict):
        return None
    return {
        "sender_id": sender.get("id"),
        "sender_type": sender.get("sender_type"),
        "chat_id": item.get("chat_id"),
        # The existing ingress writes a receipt only after it authenticates the owner DM.
        "chat_type": item.get("chat_type", "p2p"),
        "message_type": "text",
        "message_id": mid,
        "create_time": created,
        "content": content.get("text"),
    }


class DeliveryInbox:
    """Expose the latest authorized delivery rule without I/O in snapshots."""

    def __init__(self, *, owner_path=_OWNER, receipt_path=_RECEIPTS, profile_home="/root",
                 clock=time.time, run=subprocess.run, poll_interval=1, intent_model=None):
        self._owner_path = Path(owner_path)
        self._receipt_path = Path(receipt_path)
        self._profile_home = Path(profile_home)
        self._clock = clock
        self._run = run
        self._poll_interval = poll_interval
        self._intent_model = intent_model
        self._stopped = Event()
        self._lock = Lock()
        self._thread = None
        self._rule = None
        self._recipient = None
        self._revision = 0
        self._status = "connecting"
        self._day = None
        self._command = None
        self._command_id = 0
        self._command_at = None
        self._start_until = None

    def __enter__(self):
        if self._thread is not None:
            raise RuntimeError("delivery inbox is already started")
        self._started = int(self._clock() * 1000)
        self._thread = Thread(target=self._watch, name="delivery-inbox", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stopped.set()
        self._unavailable()
        self._thread.join(timeout=_TIMEOUT + 1)

    def snapshot(self):
        now = self._clock()
        with self._lock:
            self._expire(now)
            return {
                "rule": self._rule, "revision": self._revision, "status": self._status,
                "command": self._command, "command_id": self._command_id,
                "command_at": self._command_at,
            }

    def paired_owner(self, revision):
        """Return the current task's recipient only to a trusted caller."""
        with self._lock:
            self._expire(self._clock())
            if not self._stopped.is_set() and type(revision) is int and revision == self._revision:
                return self._recipient
            return None

    def _clear_command(self):
        self._command = self._command_at = self._start_until = None

    def _expire(self, now):
        if self._day is not None and self._day != _local_time(now).date():
            self._rule = self._recipient = self._day = None
            self._revision += 1
            self._status = "expired"
            self._clear_command()
        if self._start_until is not None and now >= self._start_until:
            self._clear_command()

    def _binding(self):
        owner = _read_json(self._owner_path)
        profile = _read_json(self._profile_home / ".lark-cli" / "config.json")
        open_id, app_id, chat_id = owner["open_id"], owner["app_id"], owner.get("chat_id")
        apps = profile["apps"]
        if (
            not _is_id(open_id, "ou_") or not _is_id(app_id, "cli_")
            or (chat_id is not None and not _is_id(chat_id, "oc_"))
            or not isinstance(apps, list) or len(apps) != 1 or apps[0]["appId"] != app_id
        ):
            raise ValueError("Feishu profile mismatch")
        return open_id, app_id, chat_id

    def _watch(self):
        try:
            binding = self._binding()
            uri = self._receipt_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as receipts:
                self._poll(receipts, binding)
        except Exception:
            self._unavailable()

    def _poll(self, receipts, binding):
        owner, app, chat = binding
        ingress = self._ingress(owner, chat) if chat is not None else None
        cursor = last_created = 0
        while not self._stopped.is_set():
            if self._binding() != binding:
                raise ValueError("Feishu pairing changed")
            now = self._clock()
            midnight = _local_time(now).replace(hour=0, minute=0, second=0, microsecond=0)
            oldest = max(self._started, int(midnight.timestamp() * 1000), int((now - 300) * 1000))
            newest = min(int((now + 60) * 1000), int((midnight + timedelta(days=1)).timestamp() * 1000) - 1)
            rows = receipts.execute(
                "SELECT rowid, mid, created FROM receipts WHERE rowid > ? AND created BETWEEN ? AND ? "
                "ORDER BY rowid LIMIT 16",
                (cursor, oldest, newest),
            ).fetchall()
            with self._lock:
                if self._status == "connecting":
                    self._status = "waiting"
            for cursor, mid, created in rows:
                if self._stopped.is_set():
                    return
                if type(created) is not int or created < last_created or not _is_id(mid, "om_"):
                    continue
                lookup_time = self._clock()
                if created < (lookup_time - 300) * 1000 or _local_time(lookup_time).date() != midnight.date():
                    continue
                if self._binding() != binding:
                    raise ValueError("Feishu pairing changed")
                event = self._lookup(mid, created)
                if event is None or not _is_id(event["chat_id"], "oc_"):
                    continue
                candidate = ingress or self._ingress(owner, event["chat_id"])
                message = candidate.receive(event)
                try:
                    status = owner_instruction(message.text, self._intent_model) if message is not None else None
                except IntentUnavailable:
                    continue
                if status and self._publish(status, message, app, created):
                    ingress, last_created = candidate, created
            self._stopped.wait(self._poll_interval)

    def _ingress(self, owner, chat):
        # Only normalized results from a just-verified receipt lookup reach this ingress.
        return FeishuIngress(OwnerBinding(owner, chat), lambda event: event, clock=self._clock)

    def _lookup(self, mid, created):
        result = self._run(
            [_CLI, "api", "GET", "/open-apis/im/v1/messages/" + mid, "--as", "bot"],
            env={"HOME": str(self._profile_home), "LANG": "C.UTF-8",
                 "PATH": "/usr/local/bin:/usr/bin:/bin", "NO_COLOR": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=_TIMEOUT, check=False,
        )
        return _event(_item(result), mid, created)

    def _publish(self, status, message, app, created):
        created = created / 1000
        day = _local_time(created).date()
        with self._lock:
            now = self._clock()
            self._expire(now)
            if self._stopped.is_set() or day != _local_time(now).date():
                return False
            if status in ("start", "stop"):
                if self._recipient != (OwnerBinding(message.sender_id, message.chat_id), app):
                    return False
                if status == "start" and not created <= now < created + _START_TTL:
                    return False
                self._command = status
                self._command_id += 1
                self._command_at = time.monotonic()
                self._start_until = created + _START_TTL if status == "start" else None
                if status == "stop":
                    self._revision += 1
                return True
            self._clear_command()
            self._rule = self._recipient = None
            if status == "ready":
                self._rule = message.text
                self._recipient = OwnerBinding(message.sender_id, message.chat_id), app
            self._day = day
            self._revision += 1
            self._status = status
            return True

    def _unavailable(self):
        with self._lock:
            if self._rule is not None:
                self._revision += 1
            self._rule = self._recipient = self._day = None
            self._status = "unavailable"
            self._clear_command()
