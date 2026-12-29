"""Durable timer events for one authorized platform session."""

from datetime import datetime, timedelta
import json
import math
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.scheduler import ActionResult, request_reason
from core.storage import session_reason, session_row, timestamp
from evolution.planner import Tool
from evolution.workflow import encode


TIMER_EVENT = "timer_due"
_CAPABILITY = "timer"
_MAX_TIMERS = 256
_MAX_PAYLOAD_BYTES = 8 * 1024
TIMER_TOOLS = (
    Tool(
        "timer_schedule",
        _CAPABILITY,
        "Persist a scoped one-off or recurring timer for this authorized session.",
        {
            "args": {
                "key": "idempotency key, 1–128 characters within this session",
                "at": "first scheduled time as Unix seconds",
                "expires_at": "exclusive plan expiry as Unix seconds",
                "payload": "optional JSON data to return on each event",
                "repeat_seconds": "optional fixed recurrence in whole seconds",
                "repeat_days": "optional recurrence in whole local calendar days",
                "timezone": "IANA timezone, required only with repeat_days",
                "window_seconds": "optional finite delivery window after each due time",
            },
            "result": {"status": "scheduled, completed, cancelled or expired", "timer_id": "opaque ID"},
            "event": TIMER_EVENT,
        },
    ),
    Tool(
        "timer_cancel",
        _CAPABILITY,
        "Cancel the timer with this key in this authorized session.",
        {
            "args": {"key": "existing idempotency key"},
            "result": {"status": "completed, cancelled, expired or missing", "timer_id": "opaque ID or null"},
        },
    ),
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS timer_plans (
    timer_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    timer_key TEXT NOT NULL,
    spec TEXT NOT NULL,
    expires_at REAL NOT NULL,
    cancelled INTEGER NOT NULL DEFAULT 0,
    ack_index INTEGER NOT NULL DEFAULT -1,
    PRIMARY KEY (session_id, timer_key)
)
"""


def _key(value):
    if type(value) is not str or not 0 < len(value) <= 128 or not value.strip() or "\0" in value:
        raise ValueError("invalid timer key")
    value.encode("utf-8")
    return value


def _instant(value):
    # Leave enough headroom to represent all timezone offsets at the datetime range boundaries.
    if type(value) not in (int, float) or not -62135424000 <= value < 253402214400:
        raise ValueError("invalid timer instant")
    return float(timestamp(value))


def _seconds(value):
    if type(value) not in (int, float) or not 0 < value <= 253402214400:
        raise ValueError("invalid timer duration")
    return timestamp(value)


def _normalize(args):
    required = {"key", "at", "expires_at"}
    optional = {"payload", "repeat_seconds", "repeat_days", "timezone", "window_seconds"}
    if type(args) is not dict or not required <= args.keys() <= required | optional:
        raise ValueError("invalid timer arguments")
    key = _key(args["key"])
    at = _instant(args["at"])
    expires_at = _instant(args["expires_at"])
    if expires_at <= at:
        raise ValueError("timer expiry must follow schedule")
    repeat_seconds = args.get("repeat_seconds")
    repeat_days = args.get("repeat_days")
    timezone = args.get("timezone")
    if "repeat_seconds" in args and (type(repeat_seconds) is not int or not 1 <= repeat_seconds <= 253402214400):
        raise ValueError("invalid repeat_seconds")
    if "repeat_days" in args:
        if type(repeat_days) is not int or not 1 <= repeat_days <= 3660000 or repeat_seconds is not None:
            raise ValueError("invalid repeat_days or multiple recurrence rules")
        if type(timezone) is not str or not 0 < len(timezone) <= 120:
            raise ValueError("calendar recurrence requires an IANA timezone")
        ZoneInfo(timezone)
    elif "timezone" in args:
        raise ValueError("timezone requires calendar recurrence")
    window = float(_seconds(args["window_seconds"])) if "window_seconds" in args else None
    spec = encode({
        "at": at,
        "expires_at": expires_at,
        "repeat_seconds": repeat_seconds,
        "repeat_days": repeat_days,
        "timezone": timezone,
        "window_seconds": window,
        "payload": args.get("payload"),
    })
    if len(spec.encode("utf-8")) > _MAX_PAYLOAD_BYTES:
        raise ValueError("timer specification exceeds byte budget")
    return key, spec, at, expires_at


def _calendar_due(anchor, days, index):
    if index == 0:
        return anchor.timestamp()
    try:
        local = (anchor + timedelta(days=days * index)).replace(fold=anchor.fold)
        round_trip = datetime.fromtimestamp(local.timestamp(), anchor.tzinfo)
        if round_trip.replace(tzinfo=None) != local.replace(tzinfo=None):
            # Resolve skipped wall times forward by the UTC offset change.
            local = local.replace(fold=0)
        return local.timestamp()
    except (OverflowError, ValueError):
        return math.inf


def _occurrence(spec, now):
    """Give the latest due occurrence and next boundary before window checks."""
    at = spec["at"]
    if now < at:
        return None
    seconds, days = spec["repeat_seconds"], spec["repeat_days"]
    if seconds is not None:
        index = math.floor((now - at) / seconds)
        due = at + index * seconds
        return index, due, due + seconds
    if days is None:
        return 0, at, math.inf

    zone = ZoneInfo(spec["timezone"])
    anchor = datetime.fromtimestamp(at, zone)
    local_now = datetime.fromtimestamp(now, zone)
    index = max(0, (local_now.date() - anchor.date()).days // days)
    due = _calendar_due(anchor, days, index)
    if index > 0 and due > now:
        index -= 1
        due = _calendar_due(anchor, days, index)
    return index, due, _calendar_due(anchor, days, index + 1)


def _status(plan, spec, now):
    if plan["cancelled"]:
        return "cancelled"
    if spec["repeat_seconds"] is None and spec["repeat_days"] is None:
        if plan["ack_index"] >= 0:
            return "completed"
        if spec["window_seconds"] is not None and now >= spec["at"] + spec["window_seconds"]:
            return "expired"
    return "expired" if now >= plan["expires_at"] else "scheduled"


def _event(plan, now):
    spec = json.loads(plan["spec"])
    if _status(plan, spec, now) != "scheduled":
        return None
    occurrence = _occurrence(spec, now)
    if occurrence is None:
        return None
    index, due, following = occurrence
    end = min(plan["expires_at"], following)
    if spec["window_seconds"] is not None:
        end = min(end, due + spec["window_seconds"])
    if index <= plan["ack_index"] or now >= end:
        return None
    return index, {
        "kind": TIMER_EVENT,
        "event_id": f'{plan["timer_id"]}:{index}',
        "timer_id": plan["timer_id"],
        "key": plan["timer_key"],
        "sequence": index,
        "scheduled_at": due,
        "expires_at": end,
        "payload": spec["payload"],
    }


class TimerService:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.execute(_SCHEMA)

    @staticmethod
    def _require(request, db, now):
        if request.capability != _CAPABILITY:
            return "capability_denied"
        return request_reason(session_row(db, request.session_id), request, now)

    @staticmethod
    def _find(db, session_id, key):
        return db.execute(
            "SELECT * FROM timer_plans WHERE session_id = ? AND timer_key = ?", (session_id, key)
        ).fetchone()

    @staticmethod
    def _result(plan, now):
        if plan is None:
            return ActionResult("completed", {"status": "missing", "timer_id": None})
        return ActionResult("completed", {
            "status": _status(plan, json.loads(plan["spec"]), now),
            "timer_id": plan["timer_id"],
            "expires_at": plan["expires_at"],
        })

    def schedule(self, request):
        """Catalog adapter. Repeated keys replay exactly the persisted plan."""
        try:
            key, spec, at, expires_at = _normalize(request.payload)
        except (ValueError, ZoneInfoNotFoundError):
            return ActionResult("failed", reason="invalid_timer")
        with self.store.transaction() as db:
            now = self.store.clock()
            reason = self._require(request, db, now)
            if reason:
                return ActionResult("failed", reason=reason)
            plan = self._find(db, request.session_id, key)
            if plan is not None:
                if plan["spec"] != spec:
                    return ActionResult("failed", reason="timer_key_conflict")
                return self._result(plan, now)

            row = session_row(db, request.session_id)
            expiry = min(expires_at, row["expires_at"])
            if expiry <= max(at, now):
                return ActionResult("failed", reason="expired_timer")
            count = db.execute(
                "SELECT count(*) FROM timer_plans WHERE session_id = ?", (request.session_id,)
            ).fetchone()[0]
            if count >= _MAX_TIMERS:
                return ActionResult("failed", reason="timer_limit")
            db.execute(
                """INSERT INTO timer_plans (timer_id, session_id, timer_key, spec, expires_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (uuid4().hex, request.session_id, key, spec, expiry),
            )
            return self._result(self._find(db, request.session_id, key), now)

    def cancel(self, request):
        """Catalog adapter. Cancellation retires the key for this session."""
        args = request.payload
        try:
            if type(args) is not dict or args.keys() != {"key"}:
                raise ValueError("invalid timer arguments")
            key = _key(args["key"])
        except ValueError:
            return ActionResult("failed", reason="invalid_timer")
        with self.store.transaction() as db:
            now = self.store.clock()
            reason = self._require(request, db, now)
            if reason:
                return ActionResult("failed", reason=reason)
            plan = self._find(db, request.session_id, key)
            result = self._result(plan, now)
            if result.value["status"] != "scheduled":
                return result
            db.execute("UPDATE timer_plans SET cancelled = 1 WHERE timer_id = ?", (plan["timer_id"],))
            return self._result(self._find(db, request.session_id, key), now)

    def pending(self, session_id, *, limit=32):
        """Read this session's due events without removing them from durable state."""
        if type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError("invalid timer delivery batch size")
        with self.store.transaction() as db:
            now = self.store.clock()
            if session_reason(session_row(db, session_id), now, capability=_CAPABILITY):
                return []
            rows = db.execute(
                """SELECT * FROM timer_plans
                   WHERE session_id = ? AND cancelled = 0 AND expires_at > ?""",
                (session_id, now),
            )
            due = [item[1] for plan in rows if (item := _event(plan, now)) is not None]
            return sorted(due, key=lambda item: (item["scheduled_at"], item["event_id"]))[:limit]

    def acknowledge(self, session_id, event_id):
        """Confirm the current occurrence after the platform accepts its stable ID."""
        if type(event_id) is not str or not 1 <= len(event_id) <= 64:
            return False
        timer_id, separator, sequence = event_id.partition(":")
        if not separator or not sequence.isascii() or not sequence.isdecimal() or len(sequence) > 12:
            return False
        index = int(sequence)
        if str(index) != sequence:
            return False
        with self.store.transaction() as db:
            now = self.store.clock()
            if session_reason(session_row(db, session_id), now, capability=_CAPABILITY):
                return False
            plan = db.execute(
                "SELECT * FROM timer_plans WHERE timer_id = ? AND session_id = ?", (timer_id, session_id)
            ).fetchone()
            if plan is None or plan["cancelled"]:
                return False
            if plan["ack_index"] == index:
                return True
            current = _event(plan, now)
            if current is None or current[0] != index:
                return False
            db.execute("UPDATE timer_plans SET ack_index = ? WHERE timer_id = ?", (index, timer_id))
            return True
