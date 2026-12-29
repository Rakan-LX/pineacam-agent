"""Headless assembly for one shared camera, microphone and door runtime."""

from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, RLock, Thread, local
import math
import time
from uuid import uuid4

from core.agent import DoorRuntime
from core.loader import DELIVERY
from core.models import MAPDecision
from core.outbox import SendResult
from core.scheduler import ActionResult
from core.storage import session_reason, session_row
from native.audio import Microphone, Speaker
from native.busy import BUSY_PATH, BusyLease
from native.camera import Camera
from native.camera.thumbnail import thumbnail
from native.video import AFTER, Recorder, mux_clip
from tools.video import MediaStore

MAX_DELIVERY_ATTACHMENTS = 8
_SAMPLE_MAX_AGE = 2
_DECISION_MAX_AGE = 5


@dataclass(slots=True)
class _Sample:
    ref: str
    frame: object


@dataclass(slots=True)
class _TaskCapture:
    task: object
    floor: float
    stop: Event = field(default_factory=Event)
    visit: str | None = None
    departing: bool = False
    baseline: _Sample | None = None
    previous: _Sample | None = None
    current: _Sample | None = None
    cover: _Sample | None = None
    event_at: float = 0
    next_sample: float = 0
    speech: str = ""
    recording: str = "disabled"
    recording_until: float | None = None
    media_refs: list = field(default_factory=list)
    media_parts: int = 0
    incomplete_media: bool = False
    thumbnail: bytes | None = None
    next_review: float = 0
    model_backoff: float = 0
    initial_agent_seq: int | None = None


class _DispatchGate:
    """Apply the station pause gate to each Feishu upload and send request."""

    def __init__(self, station):
        self._station = station
        self._outbox = station.runtime.outbox
        self.store = self._outbox.store
        self.attempt = local()

    def get(self, session_id, action_id):
        return self._outbox.get(session_id, action_id)

    def can_send(self, delivery):
        stop = getattr(self.attempt, "stop", None)
        if stop is None or stop.is_set() or not self._outbox.can_send(delivery):
            return False
        scope = self._station.runtime.get_session_scope(delivery.session_id)
        if scope is None or scope[0] not in self._station._watched:
            return False
        if delivery.payload.get("media_refs"):
            return self._station._media_authorized(delivery.session_id, "record", closed=True)
        return not stop.is_set()


class _ActionStop:
    """VoiceIO consults this before each step and while consuming the mic."""

    def __init__(self, station, capture, request):
        self.station = station
        self.capture = capture
        self.request = request
        self.visit = capture.visit

    def is_set(self):
        return (
            self.capture.stop.is_set() or self.capture.visit != self.visit or self.capture.departing
            or not self.station.runtime.can_execute(self.request)
        )


class Station:
    """Run the capture and three DoorRuntime pumps on independent schedules.

    The caller owns the Store. Trusted owner ingress may authorize tasks, or
    enroll previously authorized tasks with watch(). No devices or sender are
    started by construction. Pass the network-dependent adapters explicitly.

    An injected agent_camera receives snapshots from the platform's existing
    AVC stream. One active Station may borrow the endpoint and share it among
    its tasks. The caller closes the endpoint when no longer needed.
    """

    def __init__(
        self, store, binding, *, decide=None, model_client=None, speech_factory=None,
        media_root=None, sender_factory=None, hardware=False, sample_interval=.6,
        media_bytes=128 * 1024 * 1024, retention_seconds=3600, ffmpeg="ffmpeg",
        clock=time.monotonic, busy_path=BUSY_PATH, idle_review=15.0, motion_threshold=5.0,
        agent_camera=None,
    ):
        if agent_camera is not None and media_root is not None:
            raise ValueError("agent_camera cannot be combined with legacy media_root recording")
        if (decide is None) == (model_client is None):
            raise ValueError("configure either a trusted decision adapter or a MAP client")
        if not callable(clock) or not math.isfinite(sample_interval) or sample_interval <= 0:
            raise ValueError("expected a monotonic clock and positive sampling interval")
        if not math.isfinite(idle_review) or idle_review < sample_interval:
            raise ValueError("idle review must be at least the sampling interval")
        if motion_threshold is not None and (not math.isfinite(motion_threshold) or motion_threshold < 0):
            raise ValueError("invalid thumbnail motion threshold")
        self.store = store
        self.clock = clock
        self._interval = sample_interval
        self._idle_review = idle_review
        self._threshold = motion_threshold
        self._thumb_frame = None
        self._thumb = None
        self._hardware = hardware is True
        self._model_busy_path = busy_path if self._hardware and model_client is not None else None
        self._ffmpeg = ffmpeg
        self._state_lock = RLock()
        self._lifecycle = Lock()
        self._shutdown = Event()
        self._epoch = Event()
        self._epoch.set()
        self._wake = Event()
        self._watched = set()
        self._captures = {}
        self._threads = []
        self._failures = {}
        self._record_expiries = ()
        self._device_demand = (False, False)
        self._next_cleanup = 0
        self._recorder = None
        self._media_root = Path(media_root).absolute() if media_root is not None else None
        self._agent_camera = agent_camera
        self.camera = agent_camera if agent_camera is not None else Camera(
            hardware=self._hardware, on_record=self._offer_video if self._media_root else None,
            busy_path=busy_path,
        )
        self.microphone = Microphone(hardware=self._hardware,
                                     on_record=self._offer_audio if self._media_root else None,
                                     busy_path=busy_path)
        self.speaker = Speaker(hardware=self._hardware, busy_path=busy_path)
        self._voice = speech_factory(self.microphone, self.speaker) if speech_factory else None
        self._decide = decide
        if model_client is not None:
            validate = self._validate_agent_request if agent_camera is not None else None
            self._decide = MAPDecision(model_client, self.resolve_frame, validate=validate)
        self.runtime = DoorRuntime(
            store, binding, decide=self._decide_scoped,
            handlers={
                "observe": self._observe, "listen": self._listen,
                "speak": self._speak, "mark_media": self._mark_media,
            },
        )
        self.media = MediaStore(
            self._media_root, authorize=self._allow_media, max_bytes=media_bytes,
            retention_seconds=retention_seconds, clock=store.clock, monotonic=clock,
        ) if self._media_root is not None else None
        self._dispatch = _DispatchGate(self)
        self._sender = sender_factory(self._dispatch, self.resolve_media) if sender_factory else None
        self.runtime.sender = self._send if self._sender is not None else None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.close()

    def start(self):
        with self._lifecycle:
            if self._shutdown.is_set():
                raise RuntimeError("station is closed")
            if not self._epoch.is_set():
                return
            with self._state_lock:
                self._epoch = Event()
            try:
                self._refresh()
            except BaseException:
                self._pause()
                raise
            if not self._threads:
                for name, work, interval in (
                    ("control", self._control, .10), ("events", self._events, .025),
                    ("actions", self._actions, .025), ("outbox", self._outbox, .10),
                    ("media", self._package, .04),
                ):
                    if self._agent_camera is not None and (
                        name == "media" or (name == "outbox" and self._sender is None)
                    ):
                        continue
                    thread = Thread(target=self._run, args=(name, work, interval),
                                    name=f"station-{name}", daemon=True)
                    thread.start()
                    self._threads.append(thread)

    def pause(self):
        """Release the devices, cancel live operations and discard volatile history."""
        with self._lifecycle:
            self._pause()

    def _pause(self):
        with self._state_lock:
            self._epoch.set()
            self._record_expiries = ()
            for capture in self._captures.values():
                capture.stop.set()
            self._captures.clear()
            self._thumb_frame = self._thumb = None
        self._wake.set()
        self._device_demand = (False, False)
        with ExitStack() as cleanup:
            if self._recorder is not None:
                cleanup.callback(self._recorder.reset)
            cleanup.callback(self.speaker.pause)
            cleanup.callback(self.microphone.pause)
            self.camera.pause()

    def close(self):
        """Stop capture first, then wait for the bounded adapter pumps to exit."""
        with self._lifecycle:
            if self._shutdown.is_set():
                return
            self._shutdown.set()
            self._pause()
            if self._agent_camera is None:
                self.camera.close()
            self.microphone.close()
            self.speaker.close()
        for thread in self._threads:
            thread.join()
        if self._recorder is not None:
            self._recorder.close()

    def watch(self, task_id):
        """Enroll a task identifier from an already authenticated source."""
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task identifier is required")
        with self._lifecycle:
            self._watch(task_id)

    def _watch(self, task_id):
        if self._shutdown.is_set():
            raise RuntimeError("station is closed")
        with self._state_lock:
            self._watched.add(task_id)
        self._refresh()

    def authorize(self, message, task_id, *, capabilities, expires_at):
        with self._lifecycle:
            if self._shutdown.is_set():
                raise RuntimeError("station is closed")
            task = self.runtime.authorize(message, task_id, capabilities=capabilities, expires_at=expires_at)
            if task is not None:
                self._watch(task.task_id)
            return task

    def revoke(self, message, task_id):
        with self._lifecycle:
            revoked = self.runtime.revoke(message, task_id)
            if revoked:
                self._refresh()
            return revoked

    def status(self):
        with self._state_lock:
            return {
                "paused": self._epoch.is_set(),
                "camera": self.camera.running, "microphone": self.microphone.running,
                "camera_error": self.camera.error, "microphone_error": self.microphone.error,
                "recording_error": self._recorder.error if self._recorder else None,
                "worker_errors": self._failures.copy(),
            }

    def _run(self, name, work, interval):
        wait = self._wake if name == "events" else self._shutdown
        while not self._shutdown.is_set():
            try:
                work()
            except Exception as exc:
                with self._state_lock:
                    self._failures[name] = type(exc).__name__
            wait.wait(interval)
            if wait is self._wake:
                wait.clear()

    def _control(self):
        with self._lifecycle:
            self._refresh()
        now = self.clock()
        if self.media is not None and now >= self._next_cleanup:
            self._next_cleanup = now + 60
            self.media.cleanup()

    def _refresh(self):
        if self._epoch.is_set() or self._shutdown.is_set():
            return
        tasks = {}
        for task_id in self._watched:
            task = self.runtime.permissions.get(task_id)
            if task and task.skill == DELIVERY.name and "observe" in task.capabilities:
                tasks[task_id] = task
        with self._state_lock:
            for task_id, current in list(self._captures.items()):
                task = tasks.get(task_id)
                if task != current.task:
                    current.stop.set()
                    if current.visit and self._recorder is not None:
                        self._recorder.finish_visit(current.visit, self.clock())
                    del self._captures[task_id]
            for task_id, task in tasks.items():
                if task_id not in self._captures:
                    self._captures[task_id] = _TaskCapture(task, self.clock())
            if self._agent_camera is not None:
                for capture in self._captures.values():
                    self._discard_agent_history(capture)
                if self._thumb_frame is not None and (
                    not tasks or not self._agent_camera.current(self._thumb_frame)
                ):
                    self._thumb_frame = self._thumb = None
            recording = tuple(task.expires_at for task in tasks.values()
                              if self.media is not None and "record" in task.capabilities)
            if recording and self._recorder is None:
                self._recorder = Recorder()
            if self._record_expiries and not recording:
                self._recorder.reset()
            self._record_expiries = recording
        audio = bool(recording) or self._voice is not None and any(
            "listen" in task.capabilities for task in tasks.values()
        )
        demand = (bool(tasks), audio)
        for device, enabled, previous in zip((self.camera, self.microphone), demand, self._device_demand):
            if enabled and not previous:
                device.start()
            elif previous and not enabled:
                device.pause()
        self._device_demand = demand

    def _recording_allowed(self):
        return any(self.store.clock() < expires for expires in self._record_expiries)

    def _offer_video(self, at, rgb):
        if self._recording_allowed():
            self._recorder.offer_video(at, rgb)

    def _offer_audio(self, at, pcm):
        if self._recording_allowed():
            self._recorder.offer_audio(at, pcm)

    def _events(self):
        if self._epoch.is_set():
            return
        self.runtime.process_events(limit=8)
        with self._state_lock:
            captures = tuple(self._captures.values())
        for capture in captures:
            if self._shutdown.is_set():
                return
            self._sample(capture)

    def _discard_agent_history(self, capture):
        sample = capture.current or capture.cover or capture.baseline
        if sample is not None and not self._agent_camera.current(sample.frame):
            capture.baseline = capture.previous = capture.current = capture.cover = None
            capture.thumbnail = None
            capture.next_review = capture.next_sample = 0

    def _fresh_agent_frame(self, capture, frame, max_age):
        now = self.clock()
        return (
            not capture.stop.is_set()
            and capture.floor <= frame.at <= now
            and now - frame.at <= max_age
            and self.runtime.permissions.get(capture.task.task_id) == capture.task
            and self._agent_camera.current(frame)
        )

    def _sample(self, capture):
        state = self.runtime.get_state(capture.task.task_id) if capture.visit else None
        frame = self.camera.latest()
        now = self.clock()
        thumbnail_missing = False
        with self._state_lock:
            if capture.stop.is_set():
                return
            if state and state["sessions"].get(capture.visit, {}).get("closed"):
                capture.visit = None
                capture.departing = False
                capture.baseline = capture.previous = capture.current = capture.cover = None
                capture.recording = "disabled"
                capture.recording_until = None
                capture.media_refs.clear()
                capture.media_parts = 0
                capture.incomplete_media = False
                capture.speech = ""
                capture.thumbnail = None
                capture.next_review = 0
            if self._agent_camera is not None:
                self._discard_agent_history(capture)
            if (frame is None or frame.at < capture.floor or now - frame.at > _SAMPLE_MAX_AGE
                    or now < capture.model_backoff
                    or (now < capture.next_sample and not capture.speech)):
                return
            if self._agent_camera is not None:
                # The native timestamp marks dequeue from a one-frame FIFO.
                if capture.initial_agent_seq is None:
                    if self._fresh_agent_frame(capture, frame, _SAMPLE_MAX_AGE):
                        capture.initial_agent_seq = frame.seq
                    return
                if frame.seq == capture.initial_agent_seq:
                    return
            if capture.current and frame.seq == capture.current.frame.seq and not capture.speech:
                return
            motion_review = capture.visit is None and self._threshold is not None
            thumb = self._thumb if self._thumb_frame is frame else None
            if self._agent_camera is not None and motion_review and thumb is None:
                if (self._failures.get("thumbnail") == "jpeg_thumbnail_unavailable"
                        and now < capture.next_review):
                    return
                if not self._fresh_agent_frame(capture, frame, _SAMPLE_MAX_AGE):
                    return
                capture.next_sample = now + self._interval
        if self._agent_camera is not None and motion_review and thumb is None:
            try:
                thumb = frame.thumbnail()
            except RuntimeError as exc:
                if str(exc) != "jpeg_thumbnail_unavailable":
                    raise
                thumbnail_missing = True
            except ValueError:
                with self._state_lock:
                    if not capture.stop.is_set() and self._agent_camera.current(frame):
                        self._failures["thumbnail"] = "jpeg_thumbnail_decode_failed"
                return
        with self._state_lock:
            if capture.stop.is_set() or (
                self._agent_camera is not None
                and not self._fresh_agent_frame(capture, frame, _SAMPLE_MAX_AGE)
            ):
                return
            if self._agent_camera is not None:
                now = self.clock()
            if motion_review:
                capture.next_sample = now + self._interval
                if thumbnail_missing:
                    self._failures["thumbnail"] = "jpeg_thumbnail_unavailable"
                    if now < capture.next_review:
                        return
                else:
                    if thumb is None:
                        thumb = thumbnail(frame.rgb).tobytes()
                    self._thumb_frame, self._thumb = frame, thumb
                    self._failures.pop("thumbnail", None)
                    prior = capture.thumbnail
                    if prior and now < capture.next_review:
                        delta = sum(abs(a - b) for a, b in zip(prior, thumb)) / len(prior)
                        if delta < self._threshold:
                            return
                    capture.thumbnail = thumb
                capture.next_review = now + self._idle_review
            if capture.current is None or capture.current.frame.seq != frame.seq:
                capture.previous = capture.current
                capture.current = _Sample(f"frame:{uuid4().hex}", frame)
            now_wall = self.store.clock()
            capture.event_at = min(now_wall, max(capture.event_at, now_wall - (now - frame.at)))
            data = {
                "kind": "observation", "event_id": f"station:{uuid4().hex}",
                "at": capture.event_at, "frame_ref": capture.current.ref,
                "observation": {
                    "recording": capture.recording, "saved_parts": capture.media_parts,
                    "included_parts": len(capture.media_refs), "incomplete_media": capture.incomplete_media,
                },
            }
            if capture.previous:
                data["previous_frame_ref"] = capture.previous.ref
            if capture.baseline:
                data["baseline_ref"] = capture.baseline.ref
            if capture.visit:
                data["session_id"] = capture.visit
                if capture.media_refs and capture.recording in ("ready", "failed"):
                    data["media_refs"] = list(capture.media_refs)
            if capture.speech:
                data["speech"] = capture.speech
                data["at"] = capture.event_at = max(capture.event_at, now_wall)
            if self.runtime.publish_observation(capture.task.task_id, data):
                capture.speech = ""
            capture.next_sample = now + self._interval

    def resolve_frame(self, request, role, reference):
        if role not in ("baseline", "previous", "current"):
            return None
        task = request.get("task", {})
        with self._state_lock:
            capture = self._captures.get(task.get("task_id"))
            if capture is None or capture.stop.is_set() or capture.task.version != task.get("revision"):
                return None
            if capture.visit != request.get("session_id") or not reference:
                return None
            sample = getattr(capture, role)
            if sample is None or sample.ref != reference:
                return None
            if self._agent_camera is not None:
                if (capture.current is None
                        or not self._fresh_agent_frame(capture, capture.current.frame, _SAMPLE_MAX_AGE)
                        or not self._agent_camera.current(sample.frame)):
                    return None
                return sample.frame.jpeg()
        jpeg = sample.frame.jpeg()
        return None if capture.stop.is_set() else jpeg

    def _validate_agent_request(self, request, refs):
        task = request["task"]
        with self._state_lock:
            capture = self._captures.get(task["task_id"])
            if (capture is None or capture.task.version != task["revision"]
                    or capture.visit != request.get("session_id")
                    or capture.current is None or capture.current.ref != refs["current"]):
                return False
            if capture.visit is not None:
                with self.store.transaction() as db:
                    row = session_row(db, capture.visit)
                    if session_reason(row, self.store.clock(), capability="observe") is not None:
                        return False
            for role, reference in refs.items():
                if reference is None:
                    continue
                sample = getattr(capture, role)
                if (sample is None or sample.ref != reference
                        or not self._agent_camera.current(sample.frame)):
                    return False
            return self._fresh_agent_frame(capture, capture.current.frame, _SAMPLE_MAX_AGE)

    def _decide_scoped(self, request):
        task = request["task"]
        with self._state_lock:
            capture = self._captures.get(task["task_id"])
            current = capture.current if capture is not None else None
            event = request["event"]
            observation = event["kind"] == "observation"
            if (capture is None or capture.stop.is_set() or capture.task.version != task["revision"]
                    or capture.visit != request.get("session_id") or current is None):
                return {"presence": "uncertain"}
            if observation and (
                event.get("frame_ref") != current.ref
                or event.get("observation", {}).get("recording") != capture.recording
            ):
                return {"presence": "uncertain"}
            if capture.recording == "tail":
                return {"presence": "uncertain"}
            if not observation and capture.visit is None:
                return {"presence": "uncertain"}
            if self._agent_camera is not None and not self._fresh_agent_frame(
                capture, current.frame, _SAMPLE_MAX_AGE,
            ):
                return {"presence": "uncertain"}
        try:
            if self._model_busy_path is None:
                decision = self._decide(request)
            else:
                with BusyLease(self._model_busy_path):
                    if capture.stop.is_set():
                        return {"presence": "uncertain"}
                    decision = self._decide(request)
        except Exception:
            with self._state_lock:
                capture.model_backoff = self.clock() + (self._idle_review if capture.visit is None else 2)
            raise
        if not isinstance(decision, dict):
            return decision
        with self._state_lock:
            if self._agent_camera is not None:
                if not self._fresh_agent_frame(capture, current.frame, _DECISION_MAX_AGE):
                    return {"presence": "uncertain"}
            elif capture.stop.is_set() or self.runtime.permissions.get(task["task_id"]) != capture.task:
                return {"presence": "uncertain"}
            if observation and event["observation"]["recording"] != capture.recording:
                return {"presence": "uncertain"}
            presence = decision.get("presence")
            if observation and capture.visit is None:
                if presence == "present" and self.clock() - current.frame.at <= _DECISION_MAX_AGE:
                    self._arrival(capture, current)
                elif presence == "uncertain":
                    capture.baseline = current
            if observation and request.get("session_id"):
                if presence == "present":
                    capture.departing = False
                elif presence == "departed" and request["memory"].get("seen_present"):
                    capture.departing = True
                    if capture.recording == "active":
                        finished = self._recorder.finish_visit(capture.visit, current.frame.at)
                        capture.recording = "tail" if finished else "failed"
                        capture.recording_until = current.frame.at + AFTER + 35 if finished else None
                        if finished:
                            return {"presence": "uncertain"}
            summary = decision.get("summary")
            if presence == "departed" and isinstance(summary, str):
                note = ""
                if capture.incomplete_media:
                    note += "录像有缺段。"
                if capture.media_parts > len(capture.media_refs):
                    note += "部分录像受单次附件上限限制，仍在本机留存期内。"
                if note:
                    decision = {**decision, "summary": note + summary}
            return decision

    def _arrival(self, capture, sample):
        visit = self.runtime.open_session(capture.task.task_id)
        if visit.task_version != capture.task.version:
            return
        capture.visit = visit.session_id
        capture.cover = sample
        capture.current = capture.previous = None
        capture.next_sample = 0
        if self.media is not None and "record" in capture.task.capabilities:
            capture.recording = "active" if self._recorder.start_visit(capture.visit, sample.frame.at) else "failed"

    def _request_scope(self, request):
        scope = self.runtime.get_session_scope(request.session_id)
        with self._state_lock:
            capture = self._captures.get(scope[0]) if scope is not None else None
            if (capture is None or capture.stop.is_set() or capture.task.version != request.task_version
                    or scope[1] != capture.visit):
                return None
            return capture

    def _observe(self, request):
        capture = self._request_scope(request)
        if capture is None or not self.runtime.can_execute(request):
            return ActionResult("failed", reason="observation_not_authorized")
        with self._state_lock:
            capture.next_sample = 0
        self._wake.set()
        return ActionResult("completed", {"detail": "snapshot_requested"})

    def _listen(self, request):
        capture = self._request_scope(request)
        if self._voice is None or capture is None or capture.departing:
            return ActionResult("failed", reason="voice_unavailable")
        stop = _ActionStop(self, capture, request)
        if stop.is_set():
            return ActionResult("failed", reason="listen_cancelled")
        text = self._voice.listen(stop=stop)
        if stop.is_set() or not isinstance(text, str) or not text.strip():
            return ActionResult("failed", reason="no_authorized_transcription")
        with self._state_lock:
            if stop.is_set() or capture.speech:
                return ActionResult("failed", reason="speech_window_closed")
            capture.speech = text.strip()[:4000]
        self._wake.set()
        return ActionResult("completed", {"detail": "speech_captured"})

    def _speak(self, request):
        capture = self._request_scope(request)
        if self._voice is None or capture is None or capture.departing:
            return ActionResult("failed", reason="voice_unavailable")
        stop = _ActionStop(self, capture, request)
        if stop.is_set() or not self._voice.speak(request.payload["text"], stop=stop):
            return ActionResult("failed", reason="playback_incomplete")
        return ActionResult("completed")

    def _mark_media(self, request):
        capture = self._request_scope(request)
        if capture is None or not self.runtime.can_execute(request):
            return ActionResult("failed", reason="recording_not_authorized")
        with self._state_lock:
            if capture.recording in ("disabled", "failed"):
                return ActionResult("failed", reason="recording_unavailable")
            return ActionResult("completed", {"detail": "visit_recording_marked"})

    def _actions(self):
        if not self._epoch.is_set():
            self.runtime.process_actions(limit=8)

    def _outbox(self):
        stop = self._epoch
        if self._sender is not None and not stop.is_set():
            self._dispatch.attempt.stop = stop
            try:
                self.runtime.drain_outbox(limit=1)
            finally:
                del self._dispatch.attempt.stop

    def _send(self, delivery):
        if not self._dispatch.can_send(delivery):
            return SendResult("retry", retry_at=self.store.clock() + .25)
        return self._sender(delivery)

    def _media_authorized(self, session_id, capability, *, closed=False):
        if self._epoch.is_set():
            return False
        with self.store.transaction() as db:
            row = session_row(db, session_id)
            return session_reason(row, self.store.clock(), allow_closed=closed, capability=capability) is None

    def _allow_media(self, authorization_id, visit_id, operation):
        if self._epoch.is_set() or authorization_id != visit_id:
            return False
        if not self._media_authorized(visit_id, "record", closed=operation == "read"):
            return False
        scope = self.runtime.get_session_scope(visit_id)
        if not scope or scope[0] not in self._watched or scope[1] != visit_id:
            return False
        if operation == "read":
            return not self._epoch.is_set()
        with self._state_lock:
            capture = self._captures.get(scope[0])
            return bool(capture and capture.visit == visit_id and not capture.stop.is_set())

    def resolve_media(self, delivery, ref):
        if (self.media is None or not self._dispatch.can_send(delivery)
                or ref not in delivery.payload.get("media_refs", [])):
            return None
        scope = self.runtime.get_session_scope(delivery.session_id)
        if not scope or not scope[1]:
            return None
        return self.media.attachment(scope[1], scope[1], ref)

    def _package(self):
        if self._epoch.is_set() or self._recorder is None:
            return
        now = self.clock()
        with self._state_lock:
            for capture in self._captures.values():
                if capture.recording == "tail" and (
                    self._recorder.error or now >= capture.recording_until
                ):
                    capture.recording = "failed"
                    capture.incomplete_media = True
            clip = self._recorder.take_ready(now)
            if clip is None:
                return
            capture = next((item for item in self._captures.values() if item.visit == clip.visit_id), None)
            if capture is None or capture.stop.is_set():
                return
            cover = capture.cover
            keep = (capture.recording in ("active", "tail") and clip.video and cover is not None
                    and clip.start >= capture.floor - .001)
        ref = self._save_clip(capture, clip, cover) if keep else None
        with self._state_lock:
            if capture.stop.is_set() or capture.visit != clip.visit_id:
                return
            if ref:
                capture.media_parts += 1
                if len(capture.media_refs) < MAX_DELIVERY_ATTACHMENTS:
                    capture.media_refs.append(ref)
                else:
                    capture.media_refs[-1] = ref
            capture.incomplete_media |= clip.incomplete or bool(clip.video and not ref)
            if clip.final:
                complete = ref or (capture.media_refs and not clip.video and not clip.incomplete)
                capture.recording = "ready" if complete else "failed"
                capture.recording_until = None

    def _save_clip(self, capture, clip, cover):
        try:
            with TemporaryDirectory(dir=self._media_root, prefix=".clip-") as directory:
                video, jpeg = Path(directory) / "clip.mp4", Path(directory) / "cover.jpg"
                mux_clip(clip, video, capture.stop, ffmpeg=self._ffmpeg)
                if capture.stop.is_set():
                    return None
                jpeg.write_bytes(cover.frame.jpeg())
                return self.media.put_clip(
                    clip.visit_id, clip, video, jpeg, expires_at=capture.task.expires_at,
                ).ref
        except (OSError, RuntimeError, ValueError) as exc:
            with self._state_lock:
                self._failures["mux"] = type(exc).__name__
            return None
