"""Read-only door/window contacts. Only the trusted platform supplies observations."""

from threading import RLock

from core.scheduler import ActionResult, request_reason
from core.storage import session_row, timestamp
from core.windows import DailyWindow
from evolution.planner import Tool
from evolution.workflow import identifier


class ContactService:
    """One independently authorized contact. Keep only its latest observation."""

    def __init__(self, scheduler, alias, *, max_age=180, event_window=None):
        if not 0 < timestamp(max_age) <= 86400:
            raise ValueError("invalid contact lifetime")
        if event_window is not None and not isinstance(event_window, DailyWindow):
            raise ValueError("expected a DailyWindow")
        self.event_window = event_window
        self.scheduler = scheduler
        self.alias = identifier(alias)
        self.max_age = max_age
        self.capability = identifier(f"contact_{alias}")
        self.opened = identifier(f"{self.capability}_opened")
        self.closed = identifier(f"{self.capability}_closed")
        self.events = {self.opened: self.capability, self.closed: self.capability}
        self.tool = Tool(
            f"{self.capability}_state", self.capability,
            f"Read the {alias} door/window contact. A contact cannot identify a person or direction.",
            {
                "args": {},
                "result": {
                    "sensor": alias, "state": "open, closed or unknown",
                    "observed_at": "Unix seconds at observation, or null",
                    "valid_until": "exclusive Unix seconds, or null",
                    "reason": "null, unavailable or stale",
                },
                "events": {
                    "opened": self.opened, "closed": self.closed,
                    "payload": "same fields as result, plus kind and event_id",
                },
            },
        )
        if event_window:
            self.tool.contract["events"]["window"] = {
                "start": event_window.start, "end_exclusive": event_window.end,
                "timezone": event_window.timezone,
            }
        self._lock = RLock()
        self._observed_at = None
        self._state = None

    def _reading(self, now):
        at = self._observed_at
        until = None if self._state is None else at + self.max_age
        reason = None
        if self._state is None:
            reason = "unavailable"
        elif not at <= now < until:
            reason = "stale"
        return {
            "sensor": self.alias, "state": "unknown" if reason else self._state,
            "observed_at": at, "valid_until": until, "reason": reason,
        }

    def handle(self, request):
        """Catalog handler. Neither the target nor the reading is model-supplied."""
        if request.capability != self.capability:
            return ActionResult("failed", reason="capability_denied")
        if type(request.payload) is not dict or request.payload:
            return ActionResult("failed", reason="invalid_contact_arguments")
        store = self.scheduler.store
        with self._lock, store.transaction() as db:
            now = store.clock()
            reason = request_reason(session_row(db, request.session_id), request, now)
            if reason:
                return ActionResult("failed", reason=reason)
            return ActionResult("completed", self._reading(now))

    def disconnect(self):
        """Do not infer a transition over a gap, including a provider restart."""
        with self._lock:
            self._state = None

    def observe(self, state, *, observed_at, snapshot=False):
        """Accept a report (None for unreadable) and return the event delivery count."""
        if state not in (None, "open", "closed") or type(snapshot) is not bool:
            raise ValueError("invalid contact report")
        at = timestamp(observed_at)
        with self._lock:
            now = self.scheduler.store.clock()
            if not at <= now < at + self.max_age:
                return 0
            if self._observed_at is not None and at <= self._observed_at:
                return 0
            previous = self._reading(now)["state"]
            self._state, self._observed_at = state, at
            if snapshot or state is None or previous in ("unknown", state):
                return 0
            kind = self.opened if state == "open" else self.closed
            payload = dict(self._reading(now), kind=kind, event_id=f"{kind}:{at}")
            if self.event_window is not None:
                end = self.event_window.deadline(at)
                if end is None or now >= end:
                    return 0
                payload["valid_until"] = min(payload["valid_until"], end)
            return self.scheduler.publish(kind, payload, capability=self.capability)
