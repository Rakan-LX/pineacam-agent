"""Trusted event pumps for the factory delivery skill."""

from collections.abc import Mapping
from datetime import datetime, timezone
import json
from threading import Lock
from uuid import uuid4

from core.loader import DELIVERY, SkillRegistry
from core.outbox import Outbox, SendResult
from core.permissions import Permissions
from core.scheduler import ActionRequest, ActionResult, Scheduler, _session, request_reason
from core.storage import json_value, session_reason, session_row, timestamp
from skills.delivery.main import ACTION_PERMISSIONS, VERSION, DeliverySkill


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS agent_state (
        task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
        state TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS agent_visits (
        visit_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        closed INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS agent_leases (
        session_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        visit_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        skill_version TEXT NOT NULL,
        UNIQUE (task_id, visit_id, revision, skill_version)
    )""",
    """CREATE TABLE IF NOT EXISTS agent_events (
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        event_id TEXT NOT NULL,
        PRIMARY KEY (task_id, event_id)
    )""",
    """CREATE TABLE IF NOT EXISTS agent_actions (
        sequence INTEGER PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        visit_id TEXT NOT NULL,
        action_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        deadline REAL NOT NULL,
        payload TEXT NOT NULL,
        result TEXT,
        result_event TEXT,
        reported INTEGER NOT NULL DEFAULT 0,
        UNIQUE (task_id, action_id)
    )""",
    """CREATE INDEX IF NOT EXISTS agent_pending ON agent_actions(sequence)
       WHERE result IS NULL AND kind != 'submit_summary'""",
    """CREATE INDEX IF NOT EXISTS agent_receipts ON agent_actions(sequence)
       WHERE reported = 0 AND result_event IS NOT NULL""",
)
_CURRENT = """
    SELECT r.*, k.version AS skill_version, k.capabilities AS skill_capabilities
    FROM tasks t JOIN task_revisions r USING (task_id, version)
    JOIN skills k ON r.skill = k.name
    WHERE t.task_id = ? AND t.revoked = 0 AND r.expires_at > ?
"""
_FOREGROUND = {"speak", "listen"}
_DELIVERED = {
    "sent": "succeeded",
    "failed": "failed",
    "cancelled": "failed",
    "consumed": "failed",
    "unknown": "unknown",
}
_OBSERVATION_FIELDS = {
    "event_id", "kind", "at", "session_id", "frame_ref", "previous_frame_ref",
    "baseline_ref", "speech", "observation", "media_refs",
}


def _iso(value):
    if isinstance(value, str):
        instant = datetime.fromisoformat(value)
        if instant.utcoffset() is None:
            raise ValueError("event time must include a time zone")
        return instant.isoformat()
    return datetime.fromtimestamp(timestamp(value), timezone.utc).isoformat()


def _limit(value):
    if type(value) is not int or value < 1:
        raise ValueError("limit must be a positive integer")
    return value


def _task_version(row):
    return (row["version"], row["skill_version"]) if row is not None else None


def _request(row, session):
    return ActionRequest(
        row["session_id"], session["task_version"], session["skill_version"], row["action_id"],
        ACTION_PERMISSIONS[row["kind"]], row["deadline"], json.loads(row["payload"]),
    )


def _result_event(db, action, now, status, detail=None, media_refs=()):
    result = {"status": status, "detail": detail, "media_refs": list(media_refs)}
    encoded = json_value(result)
    if action["result"] == encoded:
        return
    event = {
        **result,
        "event_id": f"runtime:{uuid4().hex}",
        "kind": "action_result",
        "at": _iso(now),
        "action_id": action["action_id"],
    }
    if action["visit_id"]:
        event["session_id"] = action["visit_id"]
    db.execute(
        """UPDATE agent_actions SET result = ?, result_event = ?, reported = 0
           WHERE sequence = ?""",
        (encoded, json_value(event), action["sequence"]),
    )


class DoorRuntime:
    """Wire the existing platform to one factory skill and trusted adapters.

    Run the event, action and outbox pumps independently. Adapters execute on their
    pump's caller, never on publish_observation or under the database transaction.
    """

    def __init__(
        self, store, binding, *, decide, handlers=None, sender=None, queue_size=32,
        interaction_ttl=15.0,
    ):
        if not callable(decide) or sender is not None and not callable(sender):
            raise TypeError("decide and any configured sender must be callable")
        if timestamp(interaction_ttl) <= 0:
            raise ValueError("interaction_ttl must be positive")
        self.interaction_ttl = interaction_ttl
        self.store = store
        self.registry = SkillRegistry(store)
        self.permissions = Permissions(store, binding)
        self.scheduler = Scheduler(store, self.registry, queue_size=queue_size)
        self.outbox = Outbox(store)
        self.handlers = dict(handlers or {})
        if any(
            kind not in ACTION_PERMISSIONS or kind == "submit_summary" or not callable(handler)
            for kind, handler in self.handlers.items()
        ):
            raise ValueError("handlers must map trusted delivery tool kinds to callables")
        self.sender = sender
        self._decide = decide
        self._owner = Lock()
        self._events = Lock()
        self._actions = Lock()
        self._sending = Lock()
        self._next_session = 0
        with store.transaction() as db:
            for statement in _SCHEMA:
                db.execute(statement)
            now = self.store.clock()
            retired = db.execute(
                """SELECT v.visit_id FROM agent_visits v JOIN tasks t USING (task_id)
                   JOIN task_revisions r USING (task_id, version)
                   WHERE v.closed = 0 AND (t.revoked OR r.expires_at <= ?)""",
                (now,),
            ).fetchall()
            for visit in retired:
                self._close_visit(db, visit["visit_id"])
            self._cancel_stale(db, now)
            self._copy_delivery_results(db, now)

    def authorize(self, message, task_id, *, capabilities, expires_at):
        with self._owner:
            previous = self.permissions.get(task_id)
            task = self.permissions.authorize(
                message, task_id, capabilities=capabilities, expires_at=expires_at,
            )
            if task is not None:
                with self.store.transaction() as db:
                    if previous is None:
                        self._close_task_visits(db, task_id, before_revision=task.version)
                    self._cancel_stale(db, self.store.clock(), task_id=task_id)
            return task

    def revoke(self, message, task_id):
        with self._owner:
            if not self.permissions.revoke(message, task_id):
                return False
            with self.store.transaction() as db:
                self._close_task_visits(db, task_id)
                self._cancel_stale(db, self.store.clock(), task_id=task_id)
            return True

    def open_session(self, task_id):
        """Allocate a stable visit ID, distinct from the internal monitoring lease."""
        with self.store.transaction() as db:
            task = self._active_task(db, task_id, self.store.clock())
            if task is None:
                raise PermissionError("delivery task is inactive")
            visit_id = uuid4().hex
            return _session(self._lease(db, task, visit_id, new_visit=True))

    def publish_observation(self, task_id, event):
        """Queue one trusted capture event without running inference or external I/O."""
        if not isinstance(event, dict) or event.get("kind") != "observation":
            raise ValueError("expected an observation event")
        event_id = event.get("event_id")
        visit_id = event.get("session_id")
        if not isinstance(event_id, str) or not event_id or event_id.startswith("runtime:"):
            raise ValueError("observation event_id must be nonempty and outside the runtime namespace")
        if visit_id is not None and (not isinstance(visit_id, str) or not visit_id):
            raise ValueError("session_id must be a nonempty visit ID")
        data = {name: value for name, value in event.items() if name in _OBSERVATION_FIELDS}
        data["at"] = _iso(data["at"])
        data = json.loads(json_value(data))
        with self.store.transaction() as db:
            now = self.store.clock()
            task = self._active_task(db, task_id, now)
            if task is None or "observe" not in self._permissions(task):
                return False
            if visit_id and not self._visit_open(db, task_id, visit_id):
                return False
            if self._seen(db, task_id, event_id):
                return False
            lease = self._lease(db, task, visit_id or "")
            session_id = lease["session_id"]
        return bool(self.scheduler.publish("observation", data, session_id=session_id))

    def process_events(self, *, limit=32):
        """Apply capture events and durable action receipts to the skill."""
        _limit(limit)
        if not self._events.acquire(blocking=False):
            return 0
        try:
            with self.store.transaction() as db:
                self._copy_delivery_results(db, self.store.clock())
                receipts = db.execute(
                    """SELECT * FROM agent_actions WHERE reported = 0 AND result_event IS NOT NULL
                       ORDER BY sequence LIMIT ?""",
                    (limit,),
                ).fetchall()
                leases = {row[0] for row in db.execute(
                    """SELECT a.session_id FROM agent_leases a JOIN sessions s USING (session_id)
                       JOIN tasks t ON a.task_id = t.task_id AND a.revision = t.version
                       WHERE s.closed = 0 AND t.revoked = 0"""
                )}
                now = self.store.clock()
                for session_id in tuple(self.scheduler._queues):
                    if session_reason(session_row(db, session_id), now) is not None:
                        self.scheduler._queues.pop(session_id, None)
            processed = 0
            for action in receipts:
                self._step(action["task_id"], json.loads(action["result_event"]), action["session_id"],
                           receipt=action)
                processed += 1
            sessions = [item for item in self.scheduler.active_sessions() if item.session_id in leases]
            empty = 0
            while processed < limit and empty < len(sessions):
                position = self._next_session % len(sessions)
                session = sessions[position]
                self._next_session = position + 1
                item = self.scheduler.poll(session.session_id)
                if item is None:
                    empty += 1
                    continue
                empty = 0
                self._step(session.task_id, item.payload, session.session_id)
                processed += 1
            return processed
        finally:
            self._events.release()

    def process_actions(self, *, limit=32):
        """Run authorized tool requests. Interrupted side effects remain unknown."""
        _limit(limit)
        if not self._actions.acquire(blocking=False):
            return 0
        try:
            with self.store.transaction() as db:
                self._cancel_stale(db, self.store.clock())
                pending = db.execute(
                    """SELECT * FROM agent_actions WHERE kind != 'submit_summary' AND result IS NULL
                       ORDER BY sequence LIMIT ?""",
                    (limit,),
                ).fetchall()
            return sum(self._execute(row) for row in pending)
        finally:
            self._actions.release()

    def drain_outbox(self, *, limit=32):
        """Deliver due messages through the globally authorized outbox."""
        _limit(limit)
        sender = self.sender
        if not self._sending.acquire(blocking=False):
            return []
        try:
            with self.store.transaction() as db:
                self._cancel_stale(db, self.store.clock())
            outcomes = (
                self.outbox.drain(lambda delivery: self._send(delivery, sender), limit=limit)
                if sender is not None else []
            )
            with self.store.transaction() as db:
                self._copy_delivery_results(db, self.store.clock())
            return outcomes
        finally:
            self._sending.release()

    def reconcile_delivery(self, session_id, action_id, result):
        """Record a verified outcome for an earlier unknown send."""
        physical_id = self._delivery_lease(session_id, action_id)
        if physical_id is None:
            return None
        delivery = self.outbox.reconcile(physical_id, action_id, result)
        with self.store.transaction() as db:
            self._copy_delivery_results(db, self.store.clock())
        return delivery

    def get_delivery(self, session_id, action_id):
        physical_id = self._delivery_lease(session_id, action_id)
        return self.outbox.get(physical_id, action_id) if physical_id else None

    def get_session_scope(self, session_id):
        """Return the task ID and stable visit ID for a trusted execution or delivery adapter."""
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT task_id, visit_id FROM agent_leases WHERE session_id = ?", (session_id,)
            ).fetchone()
            return (row["task_id"], row["visit_id"] or None) if row else None

    def can_execute(self, request):
        """Recheck a claimed tool request before another device operation."""
        with self.store.transaction() as db:
            row = session_row(db, request.session_id)
            if request_reason(row, request, self.store.clock()):
                return False
            claimed = db.execute(
                """SELECT 1 FROM actions x JOIN agent_actions a USING (session_id, action_id)
                   WHERE x.session_id = ? AND x.action_id = ? AND x.capability = ?
                     AND x.status = 'in_progress' AND a.deadline = ? AND a.payload = ?""",
                (
                    request.session_id, request.action_id, request.capability, request.deadline,
                    json_value(request.payload),
                ),
            ).fetchone()
            return claimed is not None

    def get_state(self, task_id):
        with self.store.transaction() as db:
            return self._state(db, task_id)

    def add_quiet_window(self, start, end):
        self.outbox.add_quiet_window(start, end)

    @staticmethod
    def _active_task(db, task_id, now):
        row = db.execute(_CURRENT, (task_id, now)).fetchone()
        if row is None or row["skill"] != DELIVERY.name or row["skill_version"] != VERSION:
            return None
        return row

    @staticmethod
    def _permissions(task):
        return sorted(set(json.loads(task["capabilities"])) & set(json.loads(task["skill_capabilities"])))

    @staticmethod
    def _visit_open(db, task_id, visit_id):
        return db.execute(
            "SELECT 1 FROM agent_visits WHERE task_id = ? AND visit_id = ? AND closed = 0",
            (task_id, visit_id),
        ).fetchone() is not None

    @staticmethod
    def _lease(db, task, visit_id, *, new_visit=False):
        key = (task["task_id"], visit_id, task["version"], task["skill_version"])
        existing = db.execute(
            """SELECT session_id FROM agent_leases
               WHERE task_id = ? AND visit_id = ? AND revision = ? AND skill_version = ?""",
            key,
        ).fetchone()
        if existing:
            return session_row(db, existing["session_id"])
        session_id = visit_id if new_visit else uuid4().hex
        db.execute(
            """INSERT INTO sessions (session_id, task_id, task_version, skill_version, events)
               VALUES (?, ?, ?, ?, ?)""",
            (session_id, task["task_id"], task["version"], task["skill_version"], '["observation"]'),
        )
        db.execute("INSERT INTO agent_leases VALUES (?, ?, ?, ?, ?)", (session_id, *key))
        if new_visit:
            db.execute(
                "INSERT INTO agent_visits (visit_id, task_id) VALUES (?, ?)", (visit_id, task["task_id"])
            )
        return session_row(db, session_id)

    @staticmethod
    def _state(db, task_id):
        row = db.execute("SELECT state FROM agent_state WHERE task_id = ?", (task_id,)).fetchone()
        return json.loads(row["state"]) if row else None

    @staticmethod
    def _seen(db, task_id, event_id):
        return db.execute(
            "SELECT 1 FROM agent_events WHERE task_id = ? AND event_id = ?", (task_id, event_id)
        ).fetchone() is not None

    def _step(self, task_id, event, source_id, *, receipt=None):
        visit_id = event.get("session_id") or ""
        with self.store.transaction() as db:
            now = self.store.clock()
            task = self._active_task(db, task_id, now)
            source = session_row(db, source_id)
            if task is None or (
                receipt is None and (
                    session_reason(source, now, capability="observe") is not None
                    or (visit_id and not self._visit_open(db, task_id, visit_id))
                )
            ):
                self._mark_reported(db, receipt)
                return
            if self._seen(db, task_id, event["event_id"]):
                self._mark_reported(db, receipt)
                return
            revisions = db.execute(
                """SELECT * FROM task_revisions WHERE task_id = ? AND version <= ? ORDER BY version""",
                (task_id, task["version"]),
            ).fetchall()
            if receipt is not None and (
                source["task_version"] != task["version"] or source["skill_version"] != task["skill_version"]
            ):
                event = {**event, "media_refs": []}
            state = self._state(db, task_id)
            expected = _task_version(task)
            allowed = self._permissions(task)
        history = [
            {
                "task_id": task_id,
                "original_text": revisions[0]["text"],
                "revision": revision["version"],
                "revision_text": revision["text"],
                "expires_at": _iso(revision["expires_at"]),
                "permissions": json.loads(revision["capabilities"]),
            }
            for revision in revisions
        ]
        skill_task = {**history[-1], "permissions": allowed}
        history[-1] = skill_task

        def decide(request):
            with self.store.transaction() as db:
                now = self.store.clock()
                current = self._active_task(db, task_id, now)
                if (
                    _task_version(current) != expected
                    or session_reason(session_row(db, source_id), now, capability="observe") is not None
                    or self._permissions(current) != allowed
                ):
                    raise PermissionError("observation authority changed")
            return self._decide({**request, "task_revisions": json.loads(json_value(history))})

        output = DeliverySkill(decide).step(skill_task, state, event)
        output["state"]["task_revisions"] = history
        with self.store.transaction() as db:
            now = self.store.clock()
            current = self._active_task(db, task_id, now)
            if _task_version(current) != expected or self._permissions(current) != allowed:
                return
            db.execute("INSERT INTO agent_events VALUES (?, ?)", (task_id, event["event_id"]))
            db.execute(
                """INSERT INTO agent_state VALUES (?, ?)
                   ON CONFLICT(task_id) DO UPDATE SET state = excluded.state""",
                (task_id, json_value(output["state"])),
            )
            self._mark_reported(db, receipt)
            visit = output["state"]["sessions"].get(visit_id, {})
            if output["actions"]:
                last_seen = datetime.fromisoformat(visit.get("last_observation_at") or event["at"]).timestamp()
                lease = self._lease(db, current, visit_id)
                for proposal in output["actions"]:
                    self._queue_action(db, current, lease, visit_id, proposal, now, last_seen)
            if visit.get("closed"):
                self._close_visit(db, visit_id)

    @staticmethod
    def _mark_reported(db, receipt):
        if receipt is not None:
            db.execute(
                """UPDATE agent_actions SET reported = 1
                   WHERE sequence = ? AND result_event = ?""",
                (receipt["sequence"], receipt["result_event"]),
            )

    def _queue_action(self, db, task, lease, visit_id, proposal, now, last_seen):
        kind = proposal["kind"]
        if (
            kind not in ACTION_PERMISSIONS or proposal["task_id"] != task["task_id"]
            or proposal["revision"] != task["version"] or (proposal.get("session_id") or "") != visit_id
            or (not visit_id and kind != "observe")
        ):
            raise ValueError("factory skill returned an invalid action scope")
        deadline = task["expires_at"]
        if ACTION_PERMISSIONS[kind] in _FOREGROUND:
            deadline = min(deadline, min(now, last_seen) + self.interaction_ttl)
        cursor = db.execute(
            """INSERT OR IGNORE INTO agent_actions
               (session_id, task_id, visit_id, action_id, kind, deadline, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                lease["session_id"], task["task_id"], visit_id, proposal["action_id"], kind,
                deadline, json_value(proposal["payload"]),
            ),
        )
        if not cursor.rowcount or kind != "submit_summary":
            return
        row = db.execute("SELECT * FROM agent_actions WHERE sequence = ?", (cursor.lastrowid,)).fetchone()
        delivery = self.outbox._enqueue(db, _request(row, lease), now)
        if delivery.status == "rejected":
            _result_event(db, row, now, "failed", delivery.reason)

    def _close_task_visits(self, db, task_id, *, before_revision=None):
        visits = db.execute(
            """SELECT v.visit_id FROM agent_visits v JOIN sessions s ON s.session_id = v.visit_id
               WHERE v.task_id = ? AND v.closed = 0 AND (? IS NULL OR s.task_version < ?)""",
            (task_id, before_revision, before_revision),
        ).fetchall()
        for visit in visits:
            self._close_visit(db, visit["visit_id"])

    def _close_visit(self, db, visit_id):
        db.execute("UPDATE agent_visits SET closed = 1 WHERE visit_id = ?", (visit_id,))
        for row in db.execute("SELECT session_id FROM agent_leases WHERE visit_id = ?", (visit_id,)):
            session_id = row["session_id"]
            db.execute("UPDATE sessions SET closed = 1 WHERE session_id = ?", (session_id,))
            self.scheduler._release(db, session_id)
            self.scheduler._queues.pop(session_id, None)

    def _execute(self, action):
        key = (action["session_id"], action["action_id"])
        with self.store.transaction() as db:
            action = db.execute(
                "SELECT * FROM agent_actions WHERE sequence = ?", (action["sequence"],)
            ).fetchone()
            if action["result"] is not None:
                return False
            now = self.store.clock()
            row = session_row(db, action["session_id"])
            request = _request(action, row)
            prior = db.execute(
                "SELECT status FROM actions WHERE session_id = ? AND action_id = ?", key
            ).fetchone()
            if prior is not None:
                # Store converts interrupted claims to unknown during restart.
                status = {"completed": "succeeded", "failed": "failed"}.get(prior["status"], "unknown")
                _result_event(db, action, now, status, "recovered_tool_result")
                return True
            reason = request_reason(row, request, now)
            if reason:
                _result_event(db, action, now, "failed", reason)
                return True
        foreground = request.capability in _FOREGROUND
        if foreground and not self.scheduler.acquire_foreground(request.session_id):
            return False
        try:
            result = self.scheduler.execute(request, lambda req: self._invoke(action, req))
        finally:
            if foreground:
                self.scheduler.release_foreground(request.session_id)
        if result.reason in {"foreground_required", "foreground_busy"}:
            return False
        with self.store.transaction() as db:
            latest = db.execute(
                "SELECT * FROM agent_actions WHERE sequence = ?", (action["sequence"],)
            ).fetchone()
            if latest["result"] is None:
                status = "unknown" if result.status == "unknown" else "failed"
                _result_event(db, latest, self.store.clock(), status, result.reason)
        return True

    def _invoke(self, action, request):
        handler = self.handlers.get(action["kind"])
        if handler is None:
            result = ActionResult("failed", reason="tool_unavailable")
        elif not self.can_execute(request):
            result = ActionResult("failed", reason="dispatch_authority_changed")
        else:
            try:
                result = handler(request)
            except Exception:
                result = ActionResult("unknown", reason="handler_interrupted")
            if not isinstance(result, ActionResult) or result.status not in {"completed", "failed", "unknown"}:
                result = ActionResult("unknown", reason="invalid_handler_result")
        value = result.value if isinstance(result.value, Mapping) else {}
        detail = value.get("detail", result.reason)
        refs = value.get("media_refs")
        refs = (
            list(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and ref))
            if isinstance(refs, (list, tuple)) and action["kind"] == "mark_media"
            and result.status == "completed" else []
        )
        status = "succeeded" if result.status == "completed" else result.status
        with self.store.transaction() as db:
            _result_event(
                db, action, self.store.clock(), status, detail[:1500] if isinstance(detail, str) else None, refs,
            )
        return result

    def _cancel_stale(self, db, now, *, task_id=None):
        rows = db.execute(
            """SELECT a.* FROM agent_actions a
               LEFT JOIN actions x ON x.session_id = a.session_id AND x.action_id = a.action_id
               WHERE a.result IS NULL AND a.kind != 'submit_summary' AND x.action_id IS NULL
                 AND (? IS NULL OR a.task_id = ?)""",
            (task_id, task_id),
        ).fetchall()
        for action in rows:
            row = session_row(db, action["session_id"])
            reason = request_reason(row, _request(action, row), now)
            if reason:
                _result_event(db, action, now, "failed", reason)
        pending = db.execute(
            """SELECT o.* FROM outbox o JOIN agent_actions a USING (session_id, action_id)
               WHERE o.status IN ('pending', 'retry', 'held') AND (? IS NULL OR a.task_id = ?)""",
            (task_id, task_id),
        ).fetchall()
        for row in pending:
            reason = self.outbox._dispatch_reason(db, row, now, check_deadline=row["status"] != "held")
            if reason:
                db.execute(
                    "UPDATE outbox SET status = 'cancelled', reason = ?, retry_at = NULL WHERE sequence = ?",
                    (reason, row["sequence"]),
                )

    @staticmethod
    def _copy_delivery_results(db, now):
        rows = db.execute(
            """SELECT a.*, o.status AS delivery_status, o.reason AS delivery_reason
               FROM outbox o JOIN agent_actions a USING (session_id, action_id)
               WHERE o.status IN ('sent', 'failed', 'cancelled', 'consumed', 'unknown')
                 AND (a.result IS NULL OR
                      json_extract(a.result, '$.detail') IS NOT COALESCE(o.reason, o.status))"""
        ).fetchall()
        for row in rows:
            status = row["delivery_status"]
            _result_event(db, row, now, _DELIVERED[status], row["delivery_reason"] or status)

    def _delivery_lease(self, session_id, action_id):
        with self.store.transaction() as db:
            row = db.execute(
                """SELECT session_id FROM agent_actions WHERE kind = 'submit_summary'
                   AND (visit_id = ? OR session_id = ?) AND action_id = ?""",
                (session_id, session_id, action_id),
            ).fetchone()
            return row["session_id"] if row else None

    def _send(self, delivery, sender):
        if not self.outbox.can_send(delivery):
            return SendResult("retry", retry_at=self.store.clock())
        if isinstance(delivery.payload, dict) and delivery.payload.get("media_refs"):
            with self.store.transaction() as db:
                reason = session_reason(
                    session_row(db, delivery.session_id), self.store.clock(),
                    allow_closed=True, capability="record",
                )
            if reason:
                return SendResult("failed")
        return sender(delivery)
