"""Send one verified delivery clip through the paired owner's notification outbox."""

from collections import deque
import logging
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Condition, Event, Lock, Thread
import time

from core.loader import SkillRegistry
from core.outbox import Outbox
from core.permissions import OwnerMessage, Permissions
from core.scheduler import ActionRequest, Scheduler
from core.storage import Store
from tools.feishu import FeishuSender, MediaAttachment, _binding_valid, _is_id


_LOG = logging.getLogger(__name__)
_TASK = "delivery-clip"
_SUMMARY = "接待时已观察到快递放在指定位置。"
_PICKUP_SUMMARY = "上门取件现场视频保留原声，可能录到访客报出的手机尾号和设备播报的取件码。核实结果请查看本次值守汇报。"
_TAIL_TIMEOUT = 15
_SYSTEM_RESERVE = 80 * 1024 * 1024
_FEISHU_STAGES = {
    "attachment_unavailable": "stage_media", "insufficient_memory": "memory",
    "upload_rejected": "upload", "upload_unconfirmed": "upload", "upload_timeout": "upload",
    "rejected": "send", "send_unconfirmed": "send", "send_timeout": "send",
    "blocked": "outbox", "partial_blocked": "outbox", "profile_mismatch": "profile",
    "invalid_payload": "outbox", "unbound_delivery": "outbox", "disabled": "outbox",
    "invalid_reconciliation": "receipt",
}


def _log_feishu_failure(outcome, batch_no, count, started):
    # Never log a raw receipt, CLI output, recipient, or idempotency key.
    receipt = outcome.receipt if isinstance(outcome.receipt, dict) else {}
    reason = receipt.get("reason") or outcome.reason
    if not isinstance(reason, str) or reason not in _FEISHU_STAGES:
        reason = "unclassified"
    part = receipt.get("part")
    number = next((i + 1 for i in range(count) if part == f"media:{i}"), None)
    label = f"{number}/{count}" if number else "text" if part == "text" else "-"
    resource = receipt.get("resource")
    elapsed = receipt.get("elapsed_ms")
    _LOG.error(
        "delivery_video stage=%s batch=%d part=%s resource=%s elapsed_ms=%d reason=%s",
        _FEISHU_STAGES.get(reason, "outbox"), batch_no, label,
        resource if resource in ("video", "image") else "-",
        elapsed if type(elapsed) is int else round((time.monotonic() - started) * 1000), reason,
    )


def _can_stage(files):
    if sys.platform != "linux":
        return True
    # Completed parts move into the sender's tmpfs directory. Only one file
    # at a time needs CLI input and multipart buffers on top of the reserve.
    largest = max(path.stat().st_size for pair in files for path in pair)
    with Path("/proc/meminfo").open(encoding="ascii") as information:
        for line in information:
            fields = line.split()
            if len(fields) == 3 and fields[0] == "MemAvailable:" and fields[2] == "kB":
                available = int(fields[1]) * 1024
                _LOG.info("delivery_video stage=memory available_kib=%d largest_kib=%d",
                          available // 1024, largest // 1024)
                return available >= _SYSTEM_RESERVE + 2 * largest
    return False


class _ReceptionOutbox(Outbox):
    def __init__(self, store, reception):
        super().__init__(store)
        self._reception = reception

    def can_send(self, delivery):
        return super().can_send(delivery) and not self._reception.is_set()


class DeliveryPush:
    """Own one reception's audio and marks on the borrowed preview ring."""

    def __init__(self, source, revision, clip, *, audio=None, runner=None, timeout=180, poll_interval=.05,
                 pickup=False, summary=None):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("delivery push requires a finite positive timeout")
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("delivery push requires a finite positive poll interval")
        if summary is not None and not isinstance(summary, str) and not callable(summary):
            raise TypeError("delivery push summary must be a string, callable, or None")
        self._source = source
        self._revision = revision
        self._clip = clip
        self._audio = audio
        self._pickup = pickup
        self._summary_override = summary
        self.on_audio = self._offer_audio if audio is not None else None
        self._runner = runner
        self._timeout = timeout
        self._poll = min(poll_interval, timeout)
        self._halt = Event()
        self._lock = Lock()
        self._queue_cond = Condition(self._lock)
        self._batches = deque()
        self._batch_count = 0
        self._final_queued = False
        self._batch_failed = False
        self._owner = None
        self._rule = None
        self._thread = None
        self._deadline = None
        self._owns_marks = False
        self._status = "not_sent"

    def _offer_audio(self, at, raw_pcm):
        try:
            self._audio.offer(at, raw_pcm)
        except Exception:
            with self._lock:
                self._end_locked("failed")

    def _resolve_owner_locked(self):
        if self._owner is not None and self._rule is not None:
            return True
        snapshot = self._source.snapshot()
        owner = self._source.paired_owner(self._revision)
        rule = snapshot["rule"]
        if (
            snapshot["revision"] != self._revision or owner is None
            or not _binding_valid(owner[0]) or not _is_id(owner[1], "cli_")
            or not isinstance(rule, str) or not rule.strip() or self._clip is None
        ):
            return False
        self._owner, self._rule = owner, rule
        return True

    def _ensure_worker_locked(self):
        if self._thread is None:
            self._thread = Thread(target=self._worker, name="delivery-push", daemon=True)
            self._thread.start()

    def flush_batch(self, start, end):
        """Immediately snapshot a 120s mid-session clip and queue it for background Feishu push."""
        with self._lock:
            if self._halt.is_set() or self._final_queued or self._stopped_locked():
                return False
            try:
                if not self._resolve_owner_locked():
                    return False
                if self._audio is None:
                    clip = self._clip.extract_range(start, end)
                else:
                    clip = self._clip.extract_range(start, end, audio=self._audio)
                self._batch_count += 1
                batch_no = self._batch_count
                self._batches.append(("batch", batch_no, clip, None))
                if self._status == "not_sent":
                    self._status = "preparing"
                self._ensure_worker_locked()
                self._queue_cond.notify_all()
                return True
            except Exception:
                self._batch_failed = True
                return False

    def start(self, at=None):
        """Mark the frame from the first actual interaction, once per reception."""
        with self._lock:
            if self._halt.is_set() or self._owns_marks or self._final_queued:
                return False
            try:
                if not self._resolve_owner_locked():
                    self._end_locked("not_sent")
                    return False
                if not self._clip.mark_start(at):
                    self._end_locked("failed")
                    return False
            except Exception:
                self._end_locked("failed")
                return False
            self._owns_marks = True
            if self._status == "not_sent":
                self._status = "buffering"
            return True

    def confirm(self, at=None):
        """Mark verified placement and queue the final clip for background delivery."""
        with self._lock:
            if not self._owns_marks or self._final_queued or self._stopped_locked():
                return False
            try:
                # Both delivery modes hand off after playback and local post-roll.
                if not self._clip.mark_end(at, include_latest=True):
                    self._end_locked("failed")
                    return False
                now = time.monotonic()
                self._final_queued = True
                self._batch_count += 1
                batch_no = self._batch_count
                self._deadline = now + self._timeout
                self._batches.append(("final", batch_no, None, now + _TAIL_TIMEOUT))
                self._ensure_worker_locked()
                self._queue_cond.notify_all()
            except Exception:
                self._end_locked("failed")
                return False
            return True

    def finish(self):
        """Release an unconfirmed reception or let a confirmed one finish."""
        with self._lock:
            if not self._final_queued:
                if self._batches or self._thread is not None:
                    self._final_queued = True
                    self._queue_cond.notify_all()
                else:
                    self._end_locked("not_sent")

    def cancel(self):
        """Release our marks and prevent any subsequent external step."""
        with self._lock:
            self._end_locked("cancelled")

    def status(self):
        with self._lock:
            self._stopped_locked()
            return self._status

    def busy(self):
        """Report outstanding work, including cleanup after cancellation."""
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def is_set(self):
        """Cancellation check for clip writing and each Outbox operation."""
        with self._lock:
            return self._stopped_locked()

    def wait(self, timeout):
        return self._halt.wait(timeout) or self.is_set()

    def _stopped_locked(self):
        if self._halt.is_set():
            return True
        if self._owner is not None:
            try:
                owner = self._source.paired_owner(self._revision)
            except Exception:
                owner = None
            if owner != self._owner:
                self._end_locked("cancelled")
                return True
        if self._deadline is not None and time.monotonic() >= self._deadline:
            _LOG.error("delivery_video stage=%s reason=task_timeout elapsed_ms=%.0f",
                       self._status, (time.monotonic() - self._deadline + self._timeout) * 1000)
            self._end_locked("unknown" if self._status == "sending" else "failed")
            return True
        return False

    def _end_locked(self, status):
        if not self._halt.is_set():
            self._halt.set()
            self._status = status
            self._owner = self._rule = None
            if self._audio is not None:
                self._audio.close()
            if self._owns_marks:
                self._owns_marks = False
                self._clip.reset_marks()
            while self._batches:
                _, _, clip, _ = self._batches.popleft()
                if clip is not None:
                    try:
                        clip.close()
                    except Exception:
                        pass
            self._queue_cond.notify_all()

    def _extract(self, tail_deadline):
        while True:
            with self._lock:
                if self._stopped_locked():
                    return None
                if self._clip.ready():
                    self._status = "preparing"
                    if self._audio is None:
                        clip = self._clip.extract()
                    else:
                        clip = self._clip.extract(audio=self._audio)
                        self._audio.close()
                    self._owns_marks = False
                    return clip
                remaining = tail_deadline - time.monotonic()
                if remaining <= 0:
                    _LOG.error("delivery_video stage=extract reason=tail_timeout elapsed_ms=%.0f",
                               (_TAIL_TIMEOUT - remaining) * 1000)
                    self._end_locked("failed")
                    return None
            self._halt.wait(min(self._poll, remaining))

    def _worker(self):
        final_result = None
        batch_no = 0
        started = time.monotonic()
        try:
            while True:
                with self._lock:
                    while not self._batches and not self._final_queued and not self._stopped_locked():
                        self._queue_cond.wait(timeout=0.5)
                    if self._stopped_locked():
                        return
                    if not self._batches:
                        if self._final_queued:
                            break
                        continue
                    kind, batch_no, clip, tail_deadline = self._batches.popleft()
                    owner, rule = self._owner, self._rule
                    total_batches = self._batch_count
                    started = time.monotonic()
                    deadline = started + self._timeout
                    self._deadline = deadline
                result = self._process_batch(owner, rule, kind, batch_no, total_batches, clip, tail_deadline, deadline)
                if kind == "final":
                    final_result = result
                    break
                with self._lock:
                    if result != "sent":
                        self._batch_failed = True
                    if not self._batches and not self._final_queued and not self._stopped_locked():
                        self._status = "buffering"
                        self._deadline = None
            with self._lock:
                if not self._stopped_locked():
                    if final_result is None:
                        final_result = "failed" if self._batch_failed else "sent"
                    elif final_result == "sent" and self._batch_failed:
                        final_result = "unknown"
                    self._end_locked(final_result)
        except Exception as exc:
            with self._lock:
                if not self._stopped_locked():
                    _LOG.error("delivery_video stage=%s batch=%d elapsed_ms=%.0f error=%s",
                               self._status, batch_no, (time.monotonic() - started) * 1000,
                               type(exc).__name__)
                    self._end_locked("unknown" if self._status == "sending" else "failed")

    def _process_batch(self, owner, rule, kind, batch_no, total_batches, clip, tail_deadline, deadline):
        with TemporaryDirectory(prefix="pineacam-delivery-") as directory:
            if clip is None:
                clip = self._extract(tail_deadline)
                if clip is None:
                    return "failed"
            else:
                with self._lock:
                    if not self._stopped_locked():
                        self._status = "preparing"
            try:
                if self.is_set():
                    return "cancelled"
                files = clip.write_parts(Path(directory), self)
            finally:
                clip.close()
            if self.is_set():
                return "cancelled"
            if not files:
                _LOG.error("delivery_video stage=package batch=%d reason=no_parts", batch_no)
                return "failed"
            if not _can_stage(files):
                _LOG.error("delivery_video stage=memory batch=%d parts=%d reason=insufficient_memory "
                           "elapsed_ms=%.0f", batch_no, len(files),
                           (time.monotonic() - deadline + self._timeout) * 1000)
                return "failed"
            summary = self._summary_text(kind, batch_no, total_batches)
            return self._deliver(owner, rule, files, deadline, batch_no=batch_no, summary=summary)

    def _summary_text(self, kind, batch_no, total_batches):
        if callable(self._summary_override):
            return self._summary_override(kind, batch_no, total_batches)
        if isinstance(self._summary_override, str):
            if kind == "batch":
                return f"{self._summary_override}（第 {batch_no} 段，120 秒分段推送，值守仍在进行中）。"
            if batch_no > 1 or total_batches > 1:
                return f"{self._summary_override}（第 {batch_no} 段，完结片段）。"
            return self._summary_override
        if not self._pickup:
            return _SUMMARY
        if kind == "batch":
            return f"上门取件现场视频（第 {batch_no} 段，120 秒分段推送，值守仍在进行中）。"
        if batch_no > 1 or total_batches > 1:
            return f"上门取件现场视频（第 {batch_no} 段，完结片段）。核实结果请查看本次值守汇报。"
        return _PICKUP_SUMMARY

    def _deliver(self, owner, rule, files, deadline, *, batch_no, summary=None):
        binding, app_id = owner
        attachments = {
            f"clip-{index}": MediaAttachment(video, "video", cover)
            for index, (video, cover) in enumerate(files)
        }
        # This isolated store lives entirely on the attempt's monotonic timeline.
        with Store(":memory:", clock=time.monotonic) as store:
            with store.transaction() as db:
                db.execute("PRAGMA temp_store = MEMORY")
            if self.is_set():
                return "cancelled"
            permissions = Permissions(store, binding)
            message = OwnerMessage("delivery-clip", binding.sender_id, binding.chat_id, "p2p", rule)
            task = permissions.authorize(
                message, _TASK, capabilities=["record", "notify"], expires_at=deadline,
            )
            if task is None:
                _LOG.error("delivery_video stage=authorize batch=%d reason=denied", batch_no)
                return "failed"
            scheduler = Scheduler(store, SkillRegistry(store))
            session = scheduler.open_session(_TASK)
            outbox = _ReceptionOutbox(store, self)
            if self.is_set():
                return "cancelled"
            request = ActionRequest(
                session.session_id, session.task_version, session.skill_version, "send-clip", "notify",
                deadline, {"text": summary or (_PICKUP_SUMMARY if self._pickup else _SUMMARY),
                           "media_refs": list(attachments)},
            )
            if outbox.enqueue(request).status != "pending":
                _LOG.error("delivery_video stage=outbox batch=%d reason=enqueue_failed", batch_no)
                return "failed"
            sender = FeishuSender(
                outbox, binding, enabled=True, app_id=app_id, runner=self._runner,
                resolve_media=lambda delivery, ref: attachments.get(ref), consume_media=True,
            )
            with self._lock:
                if self._stopped_locked():
                    return "cancelled"
                self._status = "sending"
            started = time.monotonic()
            outcomes = outbox.drain(sender, limit=1)
            if not outcomes:
                _LOG.error("delivery_video stage=outbox batch=%d reason=no_outcome", batch_no)
                return "failed"
            outcome = outcomes[0]
            if outcome.status != "sent":
                if not self.is_set():
                    _log_feishu_failure(outcome, batch_no, len(files), started)
                return "unknown" if outcome.status == "unknown" else "failed"
            parts = outcome.receipt.get("parts", []) if isinstance(outcome.receipt, dict) else []
            confirmed = {part["part"] for part in parts if _is_id(part.get("message_id"), "om_")}
            for index in range(len(attachments)):
                if f"media:{index}" not in confirmed:
                    _LOG.error("delivery_video stage=receipt batch=%d part=%d/%d reason=missing_receipt "
                               "elapsed_ms=%.0f", batch_no, index + 1, len(files),
                               (time.monotonic() - started) * 1000)
                    return "unknown"
            return "sent"
