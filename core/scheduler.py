"""Bounded session events and the platform action gate."""

from collections import deque
from dataclasses import dataclass
import json
import uuid

from core.storage import _SESSION, json_value, session_reason, session_row, timestamp


_FOREGROUND = {"speak", "listen"}
_FOREGROUND_BUSY = """
    SELECT 1 FROM actions WHERE session_id = ? AND status = 'in_progress'
    AND capability IN ('speak', 'listen')
"""


@dataclass(frozen=True, slots=True)
class Session:
    session_id: str
    task_id: str
    task_version: int
    skill: str
    skill_version: str


@dataclass(frozen=True, slots=True)
class Event:
    name: str
    payload: object
    at: float


@dataclass(frozen=True, slots=True)
class ActionRequest:
    session_id: str
    task_version: int
    skill_version: str
    action_id: str
    capability: str
    deadline: float
    payload: object


@dataclass(frozen=True, slots=True)
class ActionResult:
    status: str
    value: object = None
    reason: str | None = None


def request_reason(row, request, now, *, allow_closed=False):
    if not request.action_id or not request.capability:
        return "invalid_action"
    if timestamp(request.deadline) <= now:
        return "expired_action"
    reason = session_reason(row, now, allow_closed=allow_closed, capability=request.capability)
    if reason:
        return reason
    if request.task_version != row["task_version"] or request.skill_version != row["skill_version"]:
        return "version_mismatch"
    return None


def _session(row):
    return Session(
        row["session_id"], row["task_id"], row["task_version"], row["skill"], row["skill_version"]
    )


class Scheduler:
    def __init__(self, store, registry, *, queue_size=32):
        if type(queue_size) is not int or queue_size < 1:
            raise ValueError("queue size must be a positive integer")
        if registry.store is not store:
            raise ValueError("registry and scheduler must share the same store")
        self.store = store
        self.queue_size = queue_size
        self._queues = {}

    def open_session(self, task_id, events=()):
        if isinstance(events, str):
            raise ValueError("events must be a collection of event names")
        subscriptions = sorted(set(events))
        if any(not isinstance(name, str) or not name for name in subscriptions):
            raise ValueError("event names must be nonempty strings")
        with self.store.transaction() as db:
            task = db.execute(
                """SELECT r.*, k.version AS skill_version
                   FROM tasks t JOIN task_revisions r USING (task_id, version)
                   JOIN skills k ON k.name = r.skill
                   WHERE t.task_id = ? AND t.revoked = 0 AND r.expires_at > ?""",
                (task_id, self.store.clock()),
            ).fetchone()
            if task is None:
                raise PermissionError("task is inactive")
            session_id = uuid.uuid4().hex
            db.execute(
                """INSERT INTO sessions (session_id, task_id, task_version, skill_version, events)
                   VALUES (?, ?, ?, ?, ?)""",
                (session_id, task_id, task["version"], task["skill_version"], json_value(subscriptions)),
            )
            return _session(session_row(db, session_id))

    def get_session(self, session_id):
        with self.store.transaction() as db:
            row = session_row(db, session_id)
            return _session(row) if row is not None else None

    def active_sessions(self, task_id=None):
        with self.store.transaction() as db:
            rows = db.execute(
                f"{_SESSION} WHERE s.closed = 0 AND (? IS NULL OR s.task_id = ?) ORDER BY s.rowid",
                (task_id, task_id),
            ).fetchall()
            now = self.store.clock()
            return tuple(_session(row) for row in rows if session_reason(row, now) is None)

    def load_state(self, session_id):
        with self.store.transaction() as db:
            row = session_row(db, session_id)
            if session_reason(row, self.store.clock()) is not None or row["state"] is None:
                return None
            return json.loads(row["state"])

    def save_state(self, session_id, state):
        if not isinstance(state, dict):
            raise ValueError("session state must be a JSON object")
        encoded = json_value(state)
        with self.store.transaction() as db:
            if session_reason(session_row(db, session_id), self.store.clock()) is not None:
                return False
            db.execute("UPDATE sessions SET state = ? WHERE session_id = ?", (encoded, session_id))
            return True

    def publish(self, event, payload, *, capability="observe", session_id=None):
        if not isinstance(capability, str) or not capability:
            raise ValueError("event capability must be a nonempty string")
        with self.store.transaction() as db:
            now = self.store.clock()
            rows = db.execute(
                f"{_SESSION} WHERE s.closed = 0 AND (? IS NULL OR s.session_id = ?)",
                (session_id, session_id),
            ).fetchall()
            eligible = {row["session_id"] for row in rows if session_reason(row, now) is None}
            if session_id is None:
                for stale_id in self._queues.keys() - eligible:
                    del self._queues[stale_id]
            delivered = 0
            for row in rows:
                if (
                    session_reason(row, now, capability=capability) is None
                    and event in json.loads(row["events"])
                ):
                    queue = self._queues.setdefault(row["session_id"], deque(maxlen=self.queue_size))
                    queue.append((Event(event, payload, now), capability))
                    delivered += 1
            return delivered

    def poll(self, session_id):
        with self.store.transaction() as db:
            now = self.store.clock()
            row = session_row(db, session_id)
            if session_reason(row, now) is not None:
                self._queues.pop(session_id, None)
                return None
            queue = self._queues.get(session_id)
            while queue:
                event, capability = queue.popleft()
                if session_reason(row, now, capability=capability) is None:
                    return event
            return None

    def acquire_foreground(self, session_id):
        with self.store.transaction() as db:
            now = self.store.clock()
            row = session_row(db, session_id)
            if all(session_reason(row, now, capability=cap) is not None for cap in _FOREGROUND):
                return False
            holder = db.execute("SELECT session_id FROM foreground").fetchone()
            if holder:
                holder_id = holder["session_id"]
                if holder_id == session_id:
                    return True
                if (
                    session_reason(session_row(db, holder_id), now) is None
                    or db.execute(_FOREGROUND_BUSY, (holder_id,)).fetchone()
                ):
                    return False
                db.execute("DELETE FROM foreground")
            db.execute("INSERT INTO foreground VALUES (1, ?)", (session_id,))
            return True

    def release_foreground(self, session_id):
        with self.store.transaction() as db:
            return self._release(db, session_id)

    def close_session(self, session_id):
        with self.store.transaction() as db:
            closed = db.execute(
                "UPDATE sessions SET closed = 1 WHERE session_id = ? AND closed = 0", (session_id,)
            ).rowcount
            self._release(db, session_id)
            self._queues.pop(session_id, None)
            return bool(closed)

    @staticmethod
    def _release(db, session_id):
        if db.execute(_FOREGROUND_BUSY, (session_id,)).fetchone():
            return False
        return bool(db.execute("DELETE FROM foreground WHERE session_id = ?", (session_id,)).rowcount)

    def execute(self, request, handler):
        if request.capability == "notify":
            return ActionResult("rejected", reason="use_outbox")
        key = (request.session_id, request.action_id)
        with self.store.transaction() as db:
            row = session_row(db, request.session_id)
            reason = request_reason(row, request, self.store.clock())
            if reason:
                return ActionResult("rejected", reason=reason)
            prior = db.execute(
                "SELECT capability, status FROM actions WHERE session_id = ? AND action_id = ?", key
            ).fetchone()
            if prior:
                if prior["capability"] != request.capability:
                    return ActionResult("rejected", reason="action_id_conflict")
                return ActionResult(prior["status"], reason="duplicate_action")
            if request.capability in _FOREGROUND:
                holder = db.execute("SELECT session_id FROM foreground").fetchone()
                if holder is None or holder["session_id"] != request.session_id:
                    return ActionResult("rejected", reason="foreground_required")
                if db.execute(_FOREGROUND_BUSY, (request.session_id,)).fetchone():
                    return ActionResult("rejected", reason="foreground_busy")
            db.execute("INSERT INTO actions VALUES (?, ?, ?, 'in_progress')", (*key, request.capability))

        try:
            result = handler(request)
        except Exception:
            result = ActionResult("unknown", reason="handler_interrupted")
        if not isinstance(result, ActionResult):
            result = ActionResult("completed", value=result)
        if result.status not in ("completed", "failed", "unknown"):
            result = ActionResult("unknown", reason="invalid_handler_result")

        with self.store.transaction() as db:
            db.execute(
                "UPDATE actions SET status = ? WHERE session_id = ? AND action_id = ?",
                (result.status, *key),
            )
            row = session_row(db, request.session_id)
            now = self.store.clock()
            if session_reason(row, now) is not None:
                self._release(db, request.session_id)
            reason = request_reason(row, request, now)
            if reason:
                return ActionResult("rejected", reason=reason)
        return result
