"""Run approved workflows with platform sessions, action arbitration and durable state."""

from datetime import datetime
from hashlib import sha256
from zoneinfo import ZoneInfo
import json

from core.outbox import Outbox
from core.scheduler import ActionRequest
from core.storage import session_reason, session_row, timestamp
from core.windows import DailyWindow
from evolution.validator import event_allowed, transform
from evolution.workflow import EvolutionError, clone, encode, execute, require, shape, text


_MAX_EVENTS = 10000


class WorkflowRuntime:
    def __init__(self, evolution, scheduler, outbox=None, *, media_policy=None, timeout=10.0):
        self.evolution = evolution
        self.store = evolution.store
        self.scheduler = scheduler
        self.outbox = Outbox(self.store) if outbox is None else outbox
        if scheduler.store is not self.store or self.outbox.store is not self.store:
            raise ValueError("runtime and action gates must share the same Store")
        if media_policy is not None and not callable(media_policy):
            raise TypeError("media policy must be callable")
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise ValueError("invalid workflow timeout")
        self.timeout = timeout
        self.media_policy = media_policy
        with self.store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS evolution_daily (
                task_id TEXT PRIMARY KEY, local_date TEXT NOT NULL)""")
            db.execute(
                """CREATE TABLE IF NOT EXISTS evolution_events (
                   session_id TEXT NOT NULL REFERENCES sessions(session_id),
                   event_id TEXT NOT NULL, status TEXT NOT NULL,
                   PRIMARY KEY (session_id, event_id)
                )"""
            )

    def open_session(self, task_id):
        """Bind a task to its active workflow and register the approved subscriptions."""
        task = self.evolution.permissions.get(task_id)
        if task is None:
            raise PermissionError("task is inactive")
        release = self.evolution.load(task.skill)
        if not release.capabilities <= task.capabilities:
            raise PermissionError("task lacks approved workflow capabilities")
        session = self.scheduler.open_session(task_id, events=release.bundle["workflow"]["events"])
        if (session.skill, session.skill_version, session.task_version) != (
            task.skill, release.version, task.version
        ):
            self.scheduler.close_session(session.session_id)
            raise PermissionError("task or skill changed while opening the session")
        return session

    def current_session(self, task_id):
        """Find the active subscription after a version switch or process restart."""
        with self.store.transaction() as db:
            link = db.execute("SELECT session_id FROM evolution_follows WHERE task_id = ?",
                              (task_id,)).fetchone()
            if not link or session_reason(session_row(db, link[0]), self.store.clock()):
                return None
        return self.scheduler.get_session(link[0])

    def follow(self, task_id):
        """Opt one authorized task into automatic rebinding at release boundaries."""
        with self.evolution._boundary():
            existing = self.current_session(task_id)
            if existing:
                return existing
            session = self.open_session(task_id)
            sid = session.session_id
            try:
                with self.store.transaction() as db:
                    self._require_session(session_row(db, sid))
                    db.execute("INSERT OR REPLACE INTO evolution_follows VALUES (?, ?, ?)",
                               (task_id, sid, sid))
            except BaseException:
                self.scheduler.close_session(sid)
                raise
            return session

    def dispatch_next(self, task_id, *, context=None):
        """Poll only after acquiring the execution slot. Context comes from the trusted host."""
        if not self.evolution._runtime.acquire(blocking=False):
            return {"status": "busy"}
        try:
            session = self.current_session(task_id)
            if session is None:
                return {"status": "inactive"}
            event = self.scheduler.poll(session.session_id)
            if event is None:
                return {"status": "idle"}
            data = clone(event.payload)
            require(type(data) is dict and data.get("kind") == event.name, "invalid platform event")
            event_id = text(data.get("event_id"), 128, "event ID")
            if context is not None:
                require(type(context) is dict and not data.keys() & context.keys(),
                        "context must not replace event fields")
                data.update(clone(context))
            return self._run(session.session_id, event_id, data)
        finally:
            self.evolution._runtime.release()

    def run(self, session_id, event_id, data):
        """Accept a trusted platform event with only this session's authorized data."""
        text(event_id, 128, "event ID")
        data = clone(data)
        if not self.evolution._runtime.acquire(blocking=False):
            return {"status": "busy"}
        try:
            return self._run(session_id, event_id, data)
        finally:
            self.evolution._runtime.release()

    def _run(self, session_id, event_id, data):
        with self.store.transaction() as db:
            row = session_row(db, session_id)
            self._require_session(row)
            skill_name = row["skill"]
        release = self.evolution.load(skill_name)
        workflow = release.bundle["workflow"]
        require(event_allowed(workflow, data), "event does not match workflow subscriptions")
        if type(data) is dict and type(data.get("kind")) is str:
            capability = self.evolution.catalog.events.get(data["kind"])
            if capability is not None and capability not in release.capabilities:
                raise PermissionError("event capability was not approved")
        now = self.store.clock()
        deadline = min(now + self.timeout, row["expires_at"])
        if "window" in workflow:
            at = timestamp(data.get("observed_at", now)) if type(data) is dict else now
            end = DailyWindow(**workflow["window"]).deadline(at)
            if end is None or at > now or end <= now:
                return {"status": "outside_window"}
            deadline = min(deadline, end)
        if type(data) is dict and type(data.get("valid_until")) in (float, int):
            deadline = min(deadline, timestamp(data["valid_until"]))
            if deadline <= now:
                return {"status": "expired_event"}
        local_day = None
        if workflow.get("once_per_day"):
            zone = ZoneInfo(workflow["window"]["timezone"])
            local_day = datetime.fromtimestamp(at, zone).date().isoformat()
            if datetime.fromtimestamp(now, zone).date().isoformat() != local_day:
                return {"status": "expired_event"}
        found = self._claim(session_id, event_id, release, local_day)
        if found is None:
            return {"status": "duplicate"}
        row, prior, stream_id = found

        miot_controls = []
        raw_cmd = data.get("command", "") if isinstance(data, dict) else ""
        cmd_label = raw_cmd.strip() if isinstance(raw_cmd, str) and len(raw_cmd.strip()) <= 24 else ""

        def _classify_control(reply):
            val = reply.get("value")
            if isinstance(val, dict) and val.get("execution_status") in ("CONFIRMED", "ACCEPTED", "FAILED", "UNKNOWN"):
                return val["execution_status"]
            if reply.get("status") == "completed" and isinstance(val, dict) and val.get("ok") is True:
                return "ACCEPTED"
            lower = str(reply.get("reason") or "").lower()
            if "timeout" in lower or "timed out" in lower:
                return "UNKNOWN"
            return "FAILED"

        def _canonical_speech(exec_status, fallback_speech=None):
            if exec_status == "CONFIRMED":
                return fallback_speech or "设备控制已完成。"
            if exec_status == "ACCEPTED":
                return f"已发送{cmd_label}指令，设备已受理。" if cmd_label else "已发送控制指令，设备已受理。"
            if exec_status == "UNKNOWN":
                return "设备响应超时，当前状态未确认，请先查看设备状态，避免重复操作。"
            return "设备控制失败，请稍后再试。"

        def _summarize_controls(controls):
            # Aggregate across ALL MIoT control steps (FAILED > UNKNOWN > ACCEPTED > CONFIRMED)
            # so a later step can never mask an earlier failure or uncertain timeout.
            steps_info = []
            for item in controls:
                entry = {
                    "tool": item["tool"],
                    "execution_status": item["execution_status"],
                }
                if item.get("reason"):
                    entry["error"] = str(item["reason"])
                if "readback" in item:
                    entry["readback"] = item["readback"]
                steps_info.append(entry)
            first_failed = next((c for c in controls if c["execution_status"] == "FAILED"), None)
            if first_failed is not None:
                return "FAILED", str(first_failed.get("reason") or "device_failed"), None, steps_info
            first_unknown = next((c for c in controls if c["execution_status"] == "UNKNOWN"), None)
            if first_unknown is not None:
                return "UNKNOWN", str(first_unknown.get("reason") or "TimeoutError"), None, steps_info
            if any(c["execution_status"] == "ACCEPTED" for c in controls):
                return "ACCEPTED", None, None, steps_info
            last_readback = controls[-1].get("readback") if "readback" in controls[-1] else None
            return "CONFIRMED", None, last_readback, steps_info

        def tool(name, args, index):
            action = self.evolution.catalog.tools[name]
            effective_args = args
            # Runtime unconditionally governs speech after any MIoT control call so legacy v1,
            # intermediate revisions, multi-step skills and v2 skills all follow exact 4-state semantics.
            if action.capability == "speak" and miot_controls:
                agg_status, _, _, _ = _summarize_controls(miot_controls)
                raw_text = args.get("text") if isinstance(args, dict) else None
                effective_args = {"text": _canonical_speech(agg_status, raw_text)}
            event_key = sha256(event_id.encode("utf-8")).hexdigest()
            request = ActionRequest(
                session_id, row["task_version"], release.version, f"workflow:{event_key}:{index}",
                action.capability, deadline, effective_args,
            )
            reply = self._call(action, request)
            if action.capability == "miot_control":
                st = _classify_control(reply)
                record = {"tool": name, "execution_status": st, "reason": reply.get("reason")}
                if isinstance(reply.get("value"), dict) and "readback" in reply["value"]:
                    record["readback"] = reply["value"]["readback"]
                miot_controls.append(record)
            return reply

        try:
            source = release.bundle.get("source")
            if source is not None:
                probe = release.bundle["transform_tests"][0]
                require(encode(transform(source, probe["input"])) == encode(probe["expected"]),
                        "pure computation health check failed")
            outcome = execute(workflow, data, prior, tool, lambda value: transform(source, value),
                              timeout=self.timeout)
        except (EvolutionError, PermissionError):
            with self.store.transaction() as db:
                self._record(db, stream_id, event_id, "failed")
            raise

        # Unified runtime verification across all entry points (Feishu, VoiceHub, single & multi-step, v1 & v2).
        if miot_controls:
            agg_status, agg_err, agg_readback, step_summaries = _summarize_controls(miot_controls)
            if agg_status in ("FAILED", "UNKNOWN"):
                res_obj = {
                    "ok": False,
                    "execution_status": agg_status,
                    "error": agg_err,
                    "speech": _canonical_speech(agg_status),
                }
                if len(step_summaries) > 1:
                    res_obj["steps"] = step_summaries
                outcome["result"] = res_obj
            elif isinstance(outcome.get("result"), dict):
                result_copy = dict(outcome["result"])
                result_copy["ok"] = True
                result_copy["execution_status"] = agg_status
                if agg_status == "CONFIRMED":
                    if agg_readback is not None:
                        result_copy["readback"] = agg_readback
                else:
                    result_copy.pop("readback", None)
                    result_copy["speech"] = _canonical_speech(agg_status, result_copy.get("speech"))
                if len(step_summaries) > 1:
                    result_copy["steps"] = step_summaries
                outcome["result"] = result_copy

        with self.store.transaction() as db:
            row = session_row(db, session_id)
            reason = session_reason(row, self.store.clock())
            if reason is not None:
                self._record(db, stream_id, event_id, "superseded")
                return {"status": "superseded", "reason": reason}
            db.execute("UPDATE sessions SET state = ? WHERE session_id = ?",
                       (encode(outcome["state"]), session_id))
            self._record(db, stream_id, event_id, "completed")
        return {"status": "completed", **outcome}

    def _require_session(self, row):
        reason = session_reason(row, self.store.clock())
        if reason is not None:
            raise PermissionError(reason)

    def _claim(self, session_id, event_id, release, local_day=None):
        with self.store.transaction() as db:
            row = session_row(db, session_id)
            self._require_session(row)
            if row["skill_version"] != release.version or not release.capabilities <= set(
                json.loads(row["capabilities"])
            ):
                raise PermissionError("session lacks the approved version or workflow capabilities")
            link = db.execute("SELECT stream_id FROM evolution_follows WHERE session_id = ?",
                              (session_id,)).fetchone()
            stream_id = link[0] if link else session_id
            prior = db.execute(
                "SELECT 1 FROM evolution_events WHERE session_id = ? AND event_id = ?",
                (stream_id, event_id),
            ).fetchone()
            if prior is not None:
                return None
            if local_day is not None:
                # Claim before effects, in the same transaction as event deduplication.
                # A crash or uncertain speaker result must never cause a second playback.
                changed = db.execute("""INSERT INTO evolution_daily(task_id,local_date) VALUES(?,?)
                    ON CONFLICT(task_id) DO UPDATE SET local_date=excluded.local_date
                    WHERE evolution_daily.local_date < excluded.local_date""",
                    (row["task_id"], local_day)).rowcount
                if not changed:
                    return None
            count = db.execute("SELECT count(*) FROM evolution_events WHERE session_id = ?",
                               (stream_id,)).fetchone()[0]
            require(count < _MAX_EVENTS, "session event budget exceeded")
            db.execute("INSERT INTO evolution_events VALUES (?, ?, 'started')", (stream_id, event_id))
            return row, json.loads(row["state"]) if row["state"] is not None else {}, stream_id

    @staticmethod
    def _record(db, session_id, event_id, status):
        db.execute("UPDATE evolution_events SET status = ? WHERE session_id = ? AND event_id = ?",
                   (status, session_id, event_id))

    def _notify(self, request):
        args = shape(request.payload, ("text",), ("media_refs",))
        text(args["text"], 4000, "notification")
        refs = args.get("media_refs", [])
        require(type(refs) is list and len(refs) <= 8, "invalid notification media references")
        for ref in refs:
            text(ref, 200, "media reference")
        if refs and (self.media_policy is None or self.media_policy(request) is not True):
            return {"status": "rejected", "value": None, "reason": "media_not_authorized"}
        reply = self.outbox.enqueue(request)
        return {"status": reply.status, "value": None, "reason": reply.reason}

    def _call(self, action, request):
        if action.capability == "notify":
            return self._notify(request)
        handler = self.evolution.catalog.handlers.get(action.name)
        if handler is None:
            return {"status": "rejected", "value": None, "reason": "handler_unavailable"}

        foreground = action.capability in ("speak", "listen")
        if foreground and not self.scheduler.acquire_foreground(request.session_id):
            return {"status": "rejected", "value": None, "reason": "foreground_unavailable"}
        try:
            reply = self.scheduler.execute(request, handler)
        finally:
            if foreground:
                self.scheduler.release_foreground(request.session_id)
        return {"status": reply.status, "value": reply.value, "reason": reply.reason}
