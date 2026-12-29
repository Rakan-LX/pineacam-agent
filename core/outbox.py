"""Durable notifications, quiet deferral, and delivery reconciliation."""

from dataclasses import dataclass
import json

from core.scheduler import request_reason
from core.storage import json_value, session_reason, session_row, timestamp


@dataclass(frozen=True, slots=True)
class SendResult:
    status: str
    receipt: object = None
    retry_at: float | None = None


@dataclass(frozen=True, slots=True)
class Delivery:
    session_id: str
    action_id: str
    recipient: str | None
    payload: object
    status: str
    receipt: object = None
    retry_at: float | None = None
    reason: str | None = None
    held_at: float | None = None
    attempt: int = 0


def _delivery(row):
    if row is None:
        return None
    return Delivery(
        row["session_id"], row["action_id"], row["recipient"], json.loads(row["payload"]),
        row["status"], json.loads(row["receipt"]) if row["receipt"] is not None else None,
        row["retry_at"], row["reason"], row["held_at"], row["attempt"],
    )


def _quiet(db, now):
    return db.execute(
        "SELECT 1 FROM quiet_windows WHERE start <= ? AND end > ? LIMIT 1", (now, now)
    ).fetchone() is not None


def _quiet_since(db, start, now):
    if start is None:
        return now if _quiet(db, now) else None
    return db.execute(
        "SELECT MIN(MAX(start, ?)) FROM quiet_windows WHERE start <= ? AND end > ?",
        (start, now, start),
    ).fetchone()[0]


def _lookup(db, session_id, action_id):
    return db.execute(
        "SELECT * FROM outbox WHERE session_id = ? AND action_id = ?", (session_id, action_id)
    ).fetchone()


def _reject(request, reason):
    return Delivery(request.session_id, request.action_id, None, request.payload, "rejected", reason=reason)


def _notification_reason(db, row, now, *, check_deadline=True):
    reason = session_reason(
        session_row(db, row["session_id"]), now, allow_closed=True, capability="notify"
    )
    if reason:
        return reason
    if check_deadline and row["deadline"] <= now:
        return "expired_action"
    return None


class Outbox:
    def __init__(self, store):
        self.store = store

    def add_quiet_window(self, start, end):
        start, end = timestamp(start), timestamp(end)
        if start >= end:
            raise ValueError("quiet window end must be later than start")
        with self.store.transaction() as db:
            db.execute("INSERT OR IGNORE INTO quiet_windows VALUES (?, ?)", (start, end))
            now = self.store.clock()
            if start <= now < end:
                self._hold_pending(db, now)

    def enqueue(self, request):
        with self.store.transaction() as db:
            return self._enqueue(db, request, self.store.clock())

    def get(self, session_id, action_id):
        with self.store.transaction() as db:
            return _delivery(_lookup(db, session_id, action_id))

    def can_send(self, delivery):
        """Recheck the current claimed attempt just before each external step."""
        if delivery.status != "sending":
            return False
        with self.store.transaction() as db:
            row = _lookup(db, delivery.session_id, delivery.action_id)
            now = self.store.clock()
            return (
                row is not None
                and row["status"] == "sending"
                and row["attempt"] == delivery.attempt
                and row["recipient"] == delivery.recipient
                and _quiet_since(db, row["started_at"], now) is None
                and self._dispatch_reason(db, row, now) is None
            )

    def held(self, *, start=None, end=None):
        """List held intents by the time each first encountered a quiet window."""
        with self.store.transaction() as db:
            now = self.store.clock()
            rows = db.execute(
                """SELECT * FROM outbox WHERE status = 'held'
                   AND (? IS NULL OR held_at >= ?) AND (? IS NULL OR held_at < ?)
                   ORDER BY sequence""",
                (start, start, end, end),
            ).fetchall()
            return tuple(
                _delivery(row) for row in rows
                if not self._dispatch_reason(db, row, now, check_deadline=False)
            )

    def replace_held(self, deliveries, replacement_request):
        """Atomically move held delivery intents into one authorized successor."""
        keys = {(item.session_id, item.action_id) for item in deliveries}
        if not keys:
            raise ValueError("at least one held delivery is required")
        with self.store.transaction() as db:
            now = self.store.clock()
            request = replacement_request
            previous = _lookup(db, request.session_id, request.action_id)
            if previous is not None:
                registered = db.execute(
                    """SELECT o.session_id, o.action_id FROM outbox_sources s
                       JOIN outbox o ON o.sequence = s.source WHERE s.replacement = ?""",
                    (previous["sequence"],),
                ).fetchall()
                if keys == {tuple(row) for row in registered}:
                    return self._enqueue(db, request, now)
                return _reject(request, "action_id_conflict")
            if _quiet(db, now):
                return _reject(request, "quiet_window_active")
            sources = [_lookup(db, *key) for key in keys]
            for source in sources:
                if source is None or source["status"] != "held":
                    return _reject(request, "source_not_held")
                if self._dispatch_reason(db, source, now, check_deadline=False):
                    return _reject(request, "source_unauthorized")
            replacement = self._enqueue(db, request, now)
            if replacement.status != "pending":
                return replacement
            registered = _lookup(db, replacement.session_id, replacement.action_id)
            for source in sources:
                db.execute(
                    "INSERT INTO outbox_sources VALUES (?, ?)",
                    (registered["sequence"], source["sequence"]),
                )
                db.execute("UPDATE outbox SET status = 'consumed' WHERE sequence = ?", (source["sequence"],))
            return replacement

    def drain(self, sender, *, limit=32):
        """Send due entries once this turn. Sender receives a Delivery marked sending."""
        if type(limit) is not int or limit < 1:
            raise ValueError("send limit must be a positive integer")
        with self.store.transaction() as db:
            now = self.store.clock()
            if _quiet(db, now):
                self._hold_pending(db, now)
                return []
            due = db.execute(
                """SELECT sequence FROM outbox WHERE status IN ('pending', 'retry')
                   AND (retry_at IS NULL OR retry_at <= ?) ORDER BY sequence LIMIT ?""",
                (now, limit),
            ).fetchall()
        outcomes = []
        for entry in due:
            with self.store.transaction() as db:
                now = self.store.clock()
                row = db.execute("SELECT * FROM outbox WHERE sequence = ?", (entry["sequence"],)).fetchone()
                if row["status"] not in ("pending", "retry"):
                    continue
                if row["retry_at"] is not None and row["retry_at"] > now:
                    continue
                if _quiet(db, now):
                    self._hold_pending(db, now)
                    break
                reason = self._dispatch_reason(db, row, now)
                if reason:
                    db.execute(
                        "UPDATE outbox SET status = 'cancelled', reason = ?, retry_at = NULL WHERE sequence = ?",
                        (reason, row["sequence"]),
                    )
                    outcomes.append(_delivery(_lookup(db, row["session_id"], row["action_id"])))
                    continue
                db.execute(
                    """UPDATE outbox SET status = 'sending', retry_at = NULL, reason = NULL,
                                         attempt = attempt + 1, started_at = ?
                       WHERE sequence = ?""",
                    (now, row["sequence"]),
                )
                delivery = _delivery(_lookup(db, row["session_id"], row["action_id"]))
            try:
                if self.can_send(delivery):
                    result = sender(delivery)
                else:
                    result = SendResult("retry", retry_at=self.store.clock())
                encoded, retry_at = self._prepare_result(result)
                reason = None
            except Exception:
                result, encoded, retry_at = SendResult("unknown"), None, None
                reason = "send_unconfirmed"
            with self.store.transaction() as db:
                outcomes.append(self._finish(db, delivery, result, encoded, retry_at, reason))
        return outcomes

    def reconcile(self, session_id, action_id, result):
        """Apply an independently verified outcome for an unknown send."""
        encoded, retry_at = self._prepare_result(result)
        with self.store.transaction() as db:
            delivery = _delivery(_lookup(db, session_id, action_id))
            if delivery is None or delivery.status != "unknown":
                return delivery
            return self._finish(db, delivery, result, encoded, retry_at, None)

    @staticmethod
    def _prepare_result(result):
        if not isinstance(result, SendResult) or result.status not in ("sent", "retry", "failed", "unknown"):
            raise ValueError("sender must provide a supported SendResult")
        if result.status == "retry":
            retry_at = timestamp(result.retry_at)
        elif result.retry_at is None:
            retry_at = None
        else:
            raise ValueError("only a retry result accepts retry_at")
        encoded = json_value(result.receipt) if result.receipt is not None else None
        return encoded, retry_at

    def _finish(self, db, delivery, result, encoded, retry_at, reason):
        row = _lookup(db, delivery.session_id, delivery.action_id)
        if row["status"] != delivery.status or row["attempt"] != delivery.attempt:
            return _delivery(row)
        status = result.status
        held_at = delivery.held_at
        now = self.store.clock()
        if status == "retry":
            held_at = _quiet_since(db, row["started_at"], now)
            reason = self._dispatch_reason(db, row, now, check_deadline=held_at is None)
            if reason:
                status, retry_at = "cancelled", None
            elif held_at is not None:
                status, retry_at = "held", None
        db.execute(
            """UPDATE outbox SET status = ?, receipt = ?, retry_at = ?, reason = ?, held_at = ?
               WHERE session_id = ? AND action_id = ?""",
            (status, encoded, retry_at, reason, held_at, delivery.session_id, delivery.action_id),
        )
        return _delivery(_lookup(db, delivery.session_id, delivery.action_id))

    @staticmethod
    def _hold_pending(db, now):
        db.execute(
            """UPDATE outbox SET status = 'held', held_at = ?, retry_at = NULL
               WHERE status IN ('pending', 'retry')""",
            (now,),
        )

    @staticmethod
    def _enqueue(db, request, now):
        if request.capability != "notify":
            return _reject(request, "notify_required")
        session = session_row(db, request.session_id)
        previous = _lookup(db, request.session_id, request.action_id)
        reason = request_reason(session, request, now, allow_closed=previous is not None)
        if reason:
            return _reject(request, reason)
        payload = json_value(request.payload)
        if previous is not None:
            if previous["payload"] != payload or previous["deadline"] != request.deadline:
                return _reject(request, "action_id_conflict")
            return _delivery(previous)
        status = "held" if _quiet(db, now) else "pending"
        db.execute(
            """INSERT INTO outbox (session_id, action_id, recipient, payload, deadline, status, held_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                request.session_id, request.action_id, session["recipient"], payload,
                request.deadline, status, now if status == "held" else None,
            ),
        )
        return _delivery(_lookup(db, request.session_id, request.action_id))

    @staticmethod
    def _dispatch_reason(db, row, now, *, check_deadline=True):
        reason = _notification_reason(db, row, now, check_deadline=check_deadline)
        if reason:
            return reason
        sources = db.execute(
            """WITH RECURSIVE sources(id) AS (
                   SELECT source FROM outbox_sources WHERE replacement = ?
                   UNION
                   SELECT s.source FROM outbox_sources s JOIN sources ON s.replacement = sources.id
               )
               SELECT o.* FROM outbox o JOIN sources ON o.sequence = sources.id""",
            (row["sequence"],),
        )
        if any(_notification_reason(db, item, now, check_deadline=False) for item in sources):
            return "source_unauthorized"
        return None
