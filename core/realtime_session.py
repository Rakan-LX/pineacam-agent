"""Generic, scenario-agnostic realtime audio-video duty engine over MiniCPM-o."""

from collections import deque
from contextlib import ExitStack, nullcontext
from datetime import datetime, time as local_time, timedelta
import json
from threading import Event, Lock, Thread
import time

from core.loader import SkillRegistry
from core.models import MAPError
from core.permissions import OwnerBinding, OwnerMessage, Permissions
from core.scheduler import Scheduler
from core.storage import Store, session_reason, session_row, timestamp
from native.audio import FRAME_BYTES, Microphone, echo, pcm
from native.busy import BUSY_PATH, BusyLease
from native.camera.agent import AgentCamera
from native.video.maix_avc import JPEG_UNAVAILABLE_CODES


MAX_DURATION = 300
_OWNER = OwnerBinding("local-supervisor", "local-private-session")
_DEFAULT_CAPABILITIES = frozenset({"observe", "listen", "speak"})
_FRAMES_PER_UNIT = 50
_MODEL_PCM_BYTES_PER_UNIT = 32_000
_ZERO = bytes(FRAME_BYTES)
_MAX_FRAME_AGE = 2.0
_MAX_REPORT_AGE = 5.0
_MAX_PLAYBACK_AGE = 25.0
_CAPTURE_STALL = 8.0
_CLIP_PREROLL = 5.0
_CLIP_BATCH_SECONDS = 120.0
_CONFIRMED_TAIL = 5.1
_FINAL_SPEECH_TIMEOUT = 4.0
_LATE_AUDIO_GRACE = 1.5
_RECONNECT_MAX = 30.0
_PREROLL_WAIT_TIMEOUT = 8.0
_MODEL_ERRORS = frozenset({
    "audio_format", "busy", "endpoint", "key_permissions", "key_unavailable", "key_format",
    "omni_audio_format", "omni_closed", "omni_http", "omni_init_format", "omni_protocol",
    "omni_rejected", "omni_tool_format", "omni_transport", "omni_unit_format",
    "omni_unit_pending", "omni_unit_protocol", "timeout",
})
_SPEAKER_ERRORS = frozenset({"speaker_busy", "playback_unavailable", "playback_timeout", "playback_failed"})


class _SessionError(RuntimeError):
    def __init__(self, stage, code):
        super().__init__(code)
        self.stage = stage
        self.code = code


class _RawRecordMicrophone(Microphone):
    @staticmethod
    def _record_frame(frame):
        # Local clips preserve raw captured PCM before cloud resampling and echo gating.
        return frame.pcm


class SessionContext:
    """Controlled interface passed to scenario hooks during a live duty loop."""

    def __init__(self, loop):
        self._loop = loop

    @property
    def session(self):
        return self._loop.owner

    @property
    def client(self):
        return self._loop.client

    @property
    def dialogue_at(self):
        return self._loop.dialogue_at

    @property
    def confirmed_at(self):
        return self._loop.confirmed_at

    @property
    def clip_cursor(self):
        return self._loop.clip_cursor

    @property
    def batches_flushed(self):
        return self._loop.batches_flushed

    def clock(self):
        return self._loop.owner._clock()

    def now(self):
        return self._loop.owner._now()

    def is_stopped(self):
        return self._loop.owner.is_set()

    def allows(self, capability):
        return self._loop.owner._allows(capability)

    def recent_frame_at(self, unit_index):
        """Return a captured timestamp only for a recent frame in this session."""
        indexed = self._loop._model_frame(unit_index, _MAX_REPORT_AGE)
        return indexed[1].at if indexed is not None else None

    def note_dialogue(self, at=None):
        """Anchor the clip start & visit count on the first interaction."""
        self._loop.note_dialogue(self.clock() if at is None else at)

    def complete(self, at=None, **status_updates):
        """Mark the duty complete; the engine records the tail, flushes the clip, and finishes."""
        when = self.clock() if at is None else at
        self._loop.note_dialogue(when)
        if self._loop.confirmed_at is None:
            self._loop.confirmed_at = when
        if status_updates:
            self._loop.owner._set(**status_updates)

    def flush_segment(self, start=None, end=None):
        """Manually emit an arbitrary [start, end] clip batch (useful for per-visitor recording)."""
        on_batch = self._loop.on_batch
        if on_batch is None:
            return False
        seg_end = self.clock() if end is None else end
        seg_start = self._loop.clip_cursor if start is None else start
        if seg_start is None or seg_end <= seg_start:
            return False
        try:
            if on_batch(seg_start, seg_end):
                self._loop.clip_cursor = seg_end
                self._loop.batches_flushed += 1
                return True
        except Exception:
            self._loop.owner._error("clip", "batch_failed")
        return False

    def interrupt_speaker(self):
        self._loop.speaker.interrupt()

    def set_status(self, **updates):
        self._loop.owner._set(**updates)

    def get_status(self, field):
        return self._loop.owner._get(field)

    def count(self, field):
        self._loop.owner._count(field)

    def error(self, stage, code):
        self._loop.owner._error(stage, code)

    def finish(self, end):
        self._loop.owner._finish(end)


class RealtimeScenario:
    """Pluggable scenario adapter for RealtimeDutySession."""

    task_name = "live-duty"
    capabilities = _DEFAULT_CAPABILITIES
    reconnect = False
    mute_uplink_during_playback = True
    clip_batch_seconds = _CLIP_BATCH_SECONDS
    clip_preroll_seconds = _CLIP_PREROLL
    confirmed_tail_seconds = _CONFIRMED_TAIL
    strict_unit_order = True
    max_tool_calls = 128

    def initial_status(self):
        return {}

    def before_start(self, session):
        return True

    def instructions(self, rule, *, until_event=False, reconnected=False):
        return rule

    def tools(self):
        return ()

    def on_local_ready(self, session, at):
        pass

    def on_connect_start(self, session):
        pass

    def on_connect(self, session, *, reconnected=False):
        pass

    def on_preroll_ready(self, session):
        pass

    def on_first_unit(self, session, at):
        pass

    def on_first_spoken(self, ctx, at):
        pass

    def on_tool_call(self, ctx, call_id, name, arguments, *, unit_index, frame_at):
        return {"ok": False, "error": "unknown_tool"}

    def on_tool_limit(self, ctx):
        ctx.error("session", "tool_limit")
        ctx.finish("session_error")

    def on_tick(self, ctx, now):
        pass

    def on_connection_lost(self, ctx, error):
        return False

    def should_finish_early(self, ctx):
        return False

    def on_session_ended(self, session, loop):
        pass

    def on_close(self, session):
        pass


class SimpleDutyScenario(RealtimeScenario):
    """Declarative scenario adapter for custom doorway reception, L2 workflows, and L3 skills."""

    def __init__(
        self,
        *,
        prompt=None,
        tools=(),
        tool_handlers=None,
        task_name="live-duty",
        capabilities=_DEFAULT_CAPABILITIES,
        reconnect=True,
        mute_uplink_during_playback=True,
        clip_batch_seconds=_CLIP_BATCH_SECONDS,
        max_tool_calls=128,
        on_connect=None,
        on_close=None,
    ):
        if prompt is not None and not isinstance(prompt, str) and not callable(prompt):
            raise TypeError("prompt must be a string, callable, or None")
        if tool_handlers is not None and not isinstance(tool_handlers, dict):
            raise TypeError("tool_handlers must be a dict mapping tool names to callables")
        self._prompt = prompt
        self._tools = tuple(tools)
        self._tool_handlers = dict(tool_handlers or {})
        self.task_name = task_name
        self.capabilities = frozenset(capabilities)
        self.reconnect = bool(reconnect)
        self.mute_uplink_during_playback = bool(mute_uplink_during_playback)
        self.clip_batch_seconds = clip_batch_seconds
        self.max_tool_calls = max_tool_calls
        self._on_connect_cb = on_connect
        self._on_close_cb = on_close

    def instructions(self, rule, *, until_event=False, reconnected=False):
        if callable(self._prompt):
            base = self._prompt(rule, until_event=until_event, reconnected=reconnected)
        elif isinstance(self._prompt, str):
            base = f"{self._prompt}\n\n{rule}"
        else:
            base = rule
        if reconnected:
            base += "\n\n连接已恢复，请结合最新画面继续当前值守任务。"
        return base

    def tools(self):
        return self._tools

    def on_connect(self, session, *, reconnected=False):
        if callable(self._on_connect_cb):
            self._on_connect_cb(session, reconnected=reconnected)

    def on_tool_call(self, ctx, call_id, name, arguments, *, unit_index, frame_at):
        handler = self._tool_handlers.get(name)
        if handler is None:
            return {"ok": False, "error": "unknown_tool"}
        result = handler(ctx, arguments)
        return {"ok": True} if result is None else result

    def on_close(self, session):
        if callable(self._on_close_cb):
            self._on_close_cb(session)


class _BaseMediaLoop:
    """Shared 1 Hz camera+mic+AEC+speaker loop over one MiniCPM-o realtime connection."""

    def __init__(
        self,
        owner,
        client,
        microphone,
        speaker,
        processor=None,
        *,
        on_dialogue=None,
        on_confirmed=None,
        on_batch=None,
        until_event=False,
        mute_uplink_during_playback=False,
        clip_batch_seconds=None,
        clip_preroll_seconds=_CLIP_PREROLL,
        confirmed_tail_seconds=_CONFIRMED_TAIL,
        previous=None,
    ):
        self.owner = owner
        self.client = client
        self.microphone = microphone
        self.speaker = speaker
        self.processor = processor
        self.next_echo_setup = owner._clock()
        self.audio = deque(maxlen=_FRAMES_PER_UNIT)
        self.last_audio = None
        self.echo_until = float("-inf")
        self.pending = None
        self.model_frames = deque(maxlen=32)
        self.last_committed_frame = None
        self.first_frame = None
        self.last_frame_at = owner._clock()
        self.last_audio_at = self.last_frame_at
        self.until_event = until_event
        self.mute_uplink_during_playback = mute_uplink_during_playback
        self.clip_batch_seconds = clip_batch_seconds
        self.clip_preroll_seconds = clip_preroll_seconds
        self.confirmed_tail_seconds = confirmed_tail_seconds
        self.on_dialogue = on_dialogue
        self.on_confirmed = on_confirmed
        self.on_batch = on_batch
        self.pending_audio = False
        self.audible_units = deque(maxlen=3)
        self.dialogue_at = previous.dialogue_at if previous is not None else None
        self.clip_cursor = previous.clip_cursor if previous is not None else None
        self.batches_flushed = previous.batches_flushed if previous is not None else 0
        self.visit_boundary_at = previous.visit_boundary_at if previous is not None else None
        self.confirmed_at = None
        self._final_turn_ended_at = None
        self._final_turn_unit = None
        self._receiving = False

    def run(self):
        if not echo.AVAILABLE and self.processor is None:
            self.owner._error("echo", "echo_unavailable")
        self._receiving = True
        try:
            while not self.owner.is_set() and not self._tail_captured():
                self._read_microphone()
                self._send()
                event = self.client.recv(timeout=.025)
                if event is not None and not self.owner.is_set():
                    self._receive(event)
                    if self.until_event and self.confirmed_at is not None:
                        self._observe_final_speech(event)
                self._after_step()
                error = self.speaker.error
                if error is not None:
                    raise _SessionError("speaker", error if error in _SPEAKER_ERRORS else "playback_failed")
        finally:
            self._receiving = False
            if self.processor is not None:
                self.processor.close()

    def _after_step(self):
        played = self.owner._update_playback(self.speaker)
        self._track_playback(played)

    def _restore_echo(self):
        try:
            self.processor = echo.Echo()
        except RuntimeError:
            self.owner._error("echo_recovery", "echo_setup_failed")
            self.next_echo_setup = self.owner._clock() + 1.0

    def _observe_final_speech(self, event):
        # Only a turn boundary seen after confirmation can finish the reply.
        # slot_end/slot_eos and unit commits may occur in the middle of a sentence.
        kind = event.get("type")
        unit = event.get("unit_index")
        if kind == "response.spoken.abort":
            self._final_turn_ended_at = self.owner._clock() - _LATE_AUDIO_GRACE
            self._final_turn_unit = unit
        elif kind == "response.spoken.end" and event.get("reason") in ("turn_eos", "listen"):
            # Repeated listening units must not keep extending the deadline.
            if self._final_turn_ended_at is None:
                self._final_turn_ended_at = self.owner._clock()
                self._final_turn_unit = unit
        elif kind == "response.spoken.delta" and self._final_turn_ended_at is not None:
            # PCM from the same turn may trail its text. The speaker tracks its drain.
            if event.get("text") or (unit is not None and unit != self._final_turn_unit):
                self._final_turn_ended_at = None

    def _tail_captured(self):
        if not (self.until_event and self.confirmed_at is not None):
            return False
        now = self.owner._clock()
        tail_end = self.confirmed_at + self.confirmed_tail_seconds
        if now < tail_end:
            return False
        if now >= tail_end + _FINAL_SPEECH_TIMEOUT:
            return True
        # After a disconnect only local playback can still make progress.
        if self._receiving and (self._final_turn_ended_at is None
                                or now < self._final_turn_ended_at + _LATE_AUDIO_GRACE):
            return False
        return not getattr(self.speaker, "is_playing", False)

    def _read_microphone(self):
        if not self.owner._allows("listen"):
            return
        for _ in range(_FRAMES_PER_UNIT):
            frame = self.microphone.take(0)
            if frame is None:
                break
            if self.last_audio is not None and frame.seq != self.last_audio + 1:
                self.audio.clear()
                if self.processor is not None:
                    self.processor.close()
                    self.processor = None
                self.owner._error("echo", "audio_gap")
            if self.processor is None and echo.AVAILABLE and self.owner._clock() >= self.next_echo_setup:
                self._restore_echo()
            self.last_audio = frame.seq
            self.last_audio_at = frame.at
            reference = self.speaker.reference(frame.at)
            if reference != _ZERO:
                self.echo_until = frame.at + .18
            if self.processor is not None:
                clean, eligible = self.processor.process(frame.pcm, reference)
                if not eligible:
                    clean = _ZERO
            else:
                clean = _ZERO if frame.at <= self.echo_until else frame.pcm
            self._append_audio(frame, clean, reference)
        if self.owner._clock() - self.last_audio_at > _CAPTURE_STALL:
            raise _SessionError("microphone", "capture_failed")

    def _append_audio(self, frame, clean, reference):
        if self.mute_uplink_during_playback and (reference != _ZERO or frame.at <= self.echo_until + .12):
            clean = _ZERO
        self.audio.append(clean)

    def _send(self):
        owner = self.owner
        camera = owner._camera
        frame = camera.latest()
        if not self._fresh(frame):
            if owner._clock() - self.last_frame_at > _CAPTURE_STALL:
                code = camera.error
                raise _SessionError("camera", code if code in JPEG_UNAVAILABLE_CODES else "jpeg_frame_timeout")
            return
        self.last_frame_at = frame.at
        if self.first_frame is not None and not camera.current(self.first_frame):
            raise _SessionError("camera", "camera_session_changed")
        if self.first_frame is None:
            # The native one-frame FIFO can contain an image from before enrollment.
            self.first_frame = frame
        if frame is self.first_frame or self.pending is not None or len(self.audio) < _FRAMES_PER_UNIT:
            return
        if owner._clock() - self.last_audio_at > .25 or not owner._allows("listen"):
            return
        audio = pcm.speech_copy(b"".join(self.audio))
        self.audio.clear()
        if not self._fresh(frame) or not owner._allows("observe"):
            return
        identifier = self._send_media_unit(audio, frame)
        self.pending = identifier, frame, self.last_audio
        if self.on_dialogue is not None and self.dialogue_at is None:
            self.pending_audio = bool(audio.strip(b"\0"))

    def _send_media_unit(self, audio, frame):
        return self.client.send_unit(audio, frame.jpeg())

    def _fresh(self, frame):
        if frame is None:
            return False
        now = self.owner._clock()
        return (
            self.owner._started <= frame.at <= now
            and now - frame.at <= _MAX_FRAME_AGE
            and self.owner._camera.current(frame)
        )

    def _model_frame(self, unit_index, max_age):
        if type(unit_index) is not int:
            return None
        indexed = next(
            (item for item in self.model_frames if item[0] == unit_index), None,
        )
        if indexed is None:
            return None
        _, frame, _ = indexed
        if not self.owner._camera.current(frame) or self.owner._clock() - frame.at >= max_age:
            return None
        return indexed

    def _receive(self, event):
        kind = event.get("type")
        if kind == "response.unit.started":
            if self.pending is not None and event.get("input_id") == self.pending[0]:
                _, frame, audio_seq = self.pending
                self.model_frames.append((event["unit_index"], frame, audio_seq))
                if self.pending_audio:
                    self.audible_units.append(event["unit_index"])
        elif kind == "response.unit.committed":
            if self.pending is not None and event.get("input_id") == self.pending[0]:
                _, frame, _ = self.pending
                if frame.seq != self.last_committed_frame:
                    self.owner._count("observations")
                self.last_committed_frame = frame.seq
                self.pending = None
                self.owner._count("audio_units")
        elif kind == "response.spoken.abort":
            self.speaker.interrupt()

    def _track_playback(self, played):
        pass

    def _notify_clip(self, callback, at):
        if callback is not None:
            try:
                callback(at)
            except Exception:
                self.owner._error("clip", "mark_failed")

    def note_dialogue(self, at):
        if self.dialogue_at is None:
            self.dialogue_at = at
            self.clip_cursor = at - self.clip_preroll_seconds
            if not self.until_event:
                self._notify_clip(self.on_dialogue, at)
            self.owner._count("visits")

    def _maybe_flush_batch(self, now):
        if (
            self.on_batch is not None
            and self.clip_batch_seconds is not None
            and self.confirmed_at is None
            and self.clip_cursor is not None
            and now - self.clip_cursor >= self.clip_batch_seconds
        ):
            batch_end = self.clip_cursor + self.clip_batch_seconds
            try:
                if self.on_batch(self.clip_cursor, batch_end):
                    self.clip_cursor = batch_end
                    self.batches_flushed += 1
            except Exception:
                self.owner._error("clip", "batch_failed")

    def finish_confirmed(self):
        """Wait for the post-confirmation tail, hand off the final clip window, and complete."""
        if self.confirmed_at is not None and self.clip_cursor is not None and self.batches_flushed > 0:
            self.dialogue_at = min(self.confirmed_at, self.clip_cursor + self.clip_preroll_seconds)
        while not self.owner.is_set() and not self._tail_captured():
            self.owner._halt.wait(.05)
        if not self.owner.is_set():
            if self.dialogue_at is not None and self.confirmed_at is not None:
                start = min(self.dialogue_at, self.confirmed_at)
                if self.visit_boundary_at is not None:
                    start = max(start, self.visit_boundary_at + self.clip_preroll_seconds)
                if start <= self.confirmed_at:
                    # The model connection is closed. Keep both local capture
                    # streams running until the requested recording tail ends.
                    if self.on_confirmed is not None and self.owner.clip_postroll_seconds:
                        self.owner._wait_retry(self.owner.clip_postroll_seconds)
                        if self.owner.is_set():
                            return
                    self._notify_clip(self.on_dialogue, start)
                    self._notify_clip(self.on_confirmed, self.confirmed_at)
            self.owner._finish("completed")


class _ScenarioMediaLoop(_BaseMediaLoop):
    """Run any RealtimeScenario on top of _BaseMediaLoop with full-duplex audio & tool dispatch."""

    def __init__(self, owner, scenario, client, microphone, speaker, *, previous=None):
        super().__init__(
            owner,
            client,
            microphone,
            speaker,
            on_dialogue=owner._on_dialogue,
            on_confirmed=owner._on_confirmed,
            on_batch=owner._on_batch,
            until_event=owner._until_event,
            mute_uplink_during_playback=scenario.mute_uplink_during_playback,
            clip_batch_seconds=scenario.clip_batch_seconds,
            clip_preroll_seconds=scenario.clip_preroll_seconds,
            confirmed_tail_seconds=scenario.confirmed_tail_seconds,
            previous=previous,
        )
        self.scenario = scenario
        self.ctx = SessionContext(self)
        self.first_unit_sent = previous.first_unit_sent if previous is not None else False
        self.first_spoken_sent = previous.first_spoken_sent if previous is not None else False
        self.latest_unit = None
        self.call_ids = set(previous.call_ids) if previous is not None else set()

    def run(self):
        try:
            super().run()
        finally:
            if self.confirmed_at is None or self.owner.is_set():
                self.speaker.interrupt()
            self.scenario.on_tick(self.ctx, self.owner._clock())

    def _tail_captured(self):
        return self.scenario.should_finish_early(self.ctx) or super()._tail_captured()

    def _send_media_unit(self, audio, frame):
        self.pending_audio = bool(audio.strip(b"\0"))
        identifier = super()._send_media_unit(audio, frame)
        now = self.owner._clock()
        if not self.first_unit_sent:
            self.first_unit_sent = True
            self.scenario.on_first_unit(self.owner, now)
        self._maybe_flush_batch(now)
        return identifier

    def _after_step(self):
        super()._after_step()
        self.scenario.on_tick(self.ctx, self.owner._clock())

    def _receive(self, event):
        kind = event.get("type")
        if kind == "response.tool_call.done":
            self._handle_tool(event)
            return
        if kind == "response.unit.started" and self.scenario.strict_unit_order:
            index = event.get("unit_index")
            if type(index) is not int or (self.latest_unit is not None and index <= self.latest_unit):
                raise _SessionError("model", "omni_unit_protocol")
            self.latest_unit = index
        elif kind == "response.spoken.delta":
            self._stream_audio(event)
            return
        super()._receive(event)

    def _stream_audio(self, event):
        audio = event.get("pcm48")
        if not audio or not self.owner._allows("speak"):
            return
        if not self.speaker.offer(audio):
            self.owner._error("speaker", "playback_dropped")
            return
        if not self.first_spoken_sent and audio.strip(b"\0"):
            index = event.get("unit_index")
            indexed = self._model_frame(index, _MAX_PLAYBACK_AGE)
            at = indexed[1].at if indexed is not None else self.owner._clock()
            self.first_spoken_sent = True
            self.note_dialogue(at)
            self.scenario.on_first_spoken(self.ctx, at)

    def _handle_tool(self, event):
        if "error" in event or self.owner.is_set():
            return
        call_id = event.get("tool_call_id")
        if not isinstance(call_id, str) or not 0 < len(call_id) <= 128 or call_id in self.call_ids:
            return
        if len(self.call_ids) >= self.scenario.max_tool_calls:
            self.scenario.on_tool_limit(self.ctx)
            return
        self.call_ids.add(call_id)

        call = event.get("call")
        if not isinstance(call, dict) or not isinstance(call.get("name"), str):
            self.client.send_tool_result(call_id, json.dumps({"ok": False}))
            return
        name = call["name"]
        arguments = call.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}

        unit_index = event.get("unit_index")
        indexed = self._model_frame(unit_index, _MAX_PLAYBACK_AGE)
        frame_at = indexed[1].at if indexed is not None else self.owner._clock()

        reply = self.scenario.on_tool_call(
            self.ctx,
            call_id,
            name,
            arguments,
            unit_index=unit_index,
            frame_at=frame_at,
        )
        if self.owner.is_set():
            return
        if reply is not None:
            self.client.send_tool_result(call_id, json.dumps(reply))


def _is_transient_map_error(error):
    return isinstance(error, MAPError) and (
        error.kind in ("omni_closed", "omni_transport", "timeout", "busy")
        or (
            error.kind == "omni_http"
            and (
                error.status in (408, 429)
                or (isinstance(error.status, int) and 500 <= error.status <= 599)
            )
        )
    )


class RealtimeDutySession:
    """Supervised, expiring realtime audio-video duty session driven by any RealtimeScenario."""

    clip_postroll_seconds = 0.0

    def __init__(
        self,
        camera,
        *,
        rule,
        scenario,
        realtime_factory,
        hardware,
        duration=180,
        stop=None,
        expires_at=None,
        owner_timezone=None,
        clock=time.monotonic,
        wall_clock=time.time,
        busy_path=BUSY_PATH,
        speaker_factory=None,
        on_dialogue=None,
        on_confirmed=None,
        on_audio=None,
        on_batch=None,
        video_preroll_ready=None,
        wait_media_ready=False,
    ):
        if not isinstance(camera, AgentCamera):
            raise TypeError("realtime duty requires the preview's AgentCamera")
        if not isinstance(rule, str) or not rule.strip() or len(rule) > 2000:
            raise ValueError("an owner-authorized rule of up to 2000 characters is required")
        if not isinstance(scenario, RealtimeScenario):
            raise TypeError("scenario must be a RealtimeScenario instance")
        if not all(map(callable, (realtime_factory, clock, wall_clock))):
            raise TypeError("realtime duty requires a live model factory and clocks")
        if type(hardware) is not bool or (duration is not None and not 0 < timestamp(duration) <= MAX_DURATION):
            raise ValueError("realtime duty requires explicit hardware mode and a window of at most 300 seconds")
        if duration is None and expires_at is None:
            raise ValueError("continuous realtime duty requires the owner's task expiry")
        if stop is not None and not all(callable(getattr(stop, name, None)) for name in ("is_set", "set")):
            raise TypeError("realtime duty stop must be a shared event")
        if any(callback is not None and not callable(callback) for callback in (on_dialogue, on_confirmed, on_audio, on_batch)):
            raise TypeError("realtime duty clip callbacks must be callable")
        if video_preroll_ready is not None and not callable(video_preroll_ready):
            raise TypeError("video pre-roll readiness must be callable")

        self._camera = camera
        self._rule = rule
        self._scenario = scenario
        self._realtime_factory = realtime_factory
        self._speaker_factory = speaker_factory
        self._on_dialogue = on_dialogue
        self._on_confirmed = on_confirmed
        self._on_audio = on_audio
        self._on_batch = on_batch
        self._video_preroll_ready = video_preroll_ready
        self._media_ready = not wait_media_ready
        self._microphone = _RawRecordMicrophone(
            hardware=hardware,
            busy_path=busy_path,
            on_record=self._record_audio if on_audio is not None else None,
        )
        self._hardware = hardware
        self._busy_path = busy_path
        self._duration = duration
        self._until_event = duration is None
        self._task_expires_at = timestamp(expires_at) if expires_at is not None else None
        self._owner_timezone = owner_timezone
        self._clock = clock
        self._wall_clock = wall_clock
        self._external_stop = stop if stop is not None else Event()
        self._halt = Event()
        self._lifecycle = Lock()
        self._status_lock = Lock()
        self._thread = self._expires_at = None
        self._closed = False
        self._progress_at = None
        self._status = {
            "model_connected": False,
            "model_ever_connected": False,
            "visits": 0,
            "observations": 0,
            "audio_units": 0,
            "playback_frames": 0,
            "playback_diagnostics": {},
            "listen_succeeded": 0,
            "progress": None,
            "departed": False,
            "placement": None,
            "end": None,
            "errors": {},
        }
        extra = scenario.initial_status()
        if extra:
            self._status.update(extra)

    def __enter__(self):
        with self._lifecycle:
            if self._closed or self._thread is not None:
                raise RuntimeError("realtime duty session can only be started once")
            self._started = timestamp(self._clock())
            self._wall_started = timestamp(self._wall_clock())
            if self._until_event:
                self._expires_at = self._task_expires_at
            else:
                day = datetime.fromtimestamp(self._wall_started, self._owner_timezone).date()
                midnight = datetime.combine(
                    day + timedelta(days=1), local_time.min, tzinfo=self._owner_timezone,
                ).timestamp()
                self._expires_at = min(midnight, self._wall_started + self._duration)
                if self._task_expires_at is not None:
                    self._expires_at = min(self._expires_at, self._task_expires_at)
            worker = Thread(target=self._run, name=f"realtime-{self._scenario.task_name}", daemon=True)
            worker.start()
            self._thread = worker
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        """Cancel model I/O and join before allowing the supervisor to replace the camera slot."""
        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            self._halt.set()
            self._scenario.on_close(self)
            if self._thread is not None:
                self._thread.join()
            self._microphone.close()

    def _now(self):
        return max(self._wall_clock(), self._wall_started + (self._clock() - self._started))

    def _expired(self):
        return self._expires_at is not None and self._now() >= self._expires_at

    def is_set(self):
        """Stop signal shared by the model transport, capture and playback."""
        return self._halt.is_set() or self._external_stop.is_set() or self._expired()

    def _allows(self, capability):
        if self.is_set():
            return False
        with self._store.transaction() as db:
            row = session_row(db, self._session_id)
            return session_reason(row, self._now(), capability=capability) is None

    def _record_audio(self, at, raw_pcm):
        if at >= self._started and not self.is_set():
            self._on_audio(at, raw_pcm)

    def _run(self):
        try:
            self._run_authorized()
        except _SessionError as error:
            if not self.is_set():
                self._error(error.stage, error.code)
                self._finish("session_error")
        except Exception:
            if not self.is_set():
                self._error("session", "session_failed")
                self._finish("session_error")
        finally:
            self._scenario.on_close(self)
            self._store = None
            self._set(model_connected=False)
            if self._expired():
                self._finish("time_limit")
            elif self._get("end") is None:
                self._finish("stopped")

    def _run_authorized(self):
        speaker_factory = self._speaker_factory
        if speaker_factory is None:
            from native.audio.realtime import RealtimeSpeaker

            speaker_factory = RealtimeSpeaker
        lease = BusyLease(self._busy_path) if self._hardware else nullcontext()
        task_name = self._scenario.task_name
        with lease, Store(":memory:", clock=self._now) as store, ExitStack() as cleanup:
            self._store = store
            with store.transaction() as db:
                db.execute("PRAGMA temp_store = MEMORY")
            permissions = Permissions(store, _OWNER)
            owner = OwnerMessage("start", _OWNER.sender_id, _OWNER.chat_id, "p2p", self._rule)
            task = permissions.authorize(
                owner,
                task_name,
                capabilities=self._scenario.capabilities,
                expires_at=self._expires_at,
            )
            if task is None:
                return
            revoke = OwnerMessage("stop", _OWNER.sender_id, _OWNER.chat_id, "p2p", "Stop local session")
            cleanup.callback(permissions.revoke, revoke, task_name)
            scheduler = Scheduler(store, SkillRegistry(store))
            self._session_id = scheduler.open_session(task_name).session_id
            cleanup.callback(scheduler.close_session, self._session_id)
            if not self.is_set():
                self._exchange(cleanup, speaker_factory)

    def _exchange(self, cleanup, speaker_factory):
        stage = "microphone"
        try:
            if not self._scenario.before_start(self):
                return
            if len(pcm.speech_copy(_ZERO * _FRAMES_PER_UNIT)) != _MODEL_PCM_BYTES_PER_UNIT:
                raise _SessionError(stage, "resample_failed")
            if self.is_set():
                return
            stage = "camera"
            self._camera.start()
            cleanup.callback(self._camera.pause)
            stage = "microphone"
            self._microphone.start()
            cleanup.callback(self._microphone.pause)
            subscription = cleanup.enter_context(self._microphone.subscribe())
            stage = "speaker"
            speaker = cleanup.enter_context(speaker_factory(
                hardware=self._hardware, busy_path=self._busy_path,
            ))
            stage = "model"
            try:
                self._exchange_scenario(subscription, speaker)
            finally:
                self._update_playback(speaker)
        except MAPError as error:
            code = error.kind if isinstance(error.kind, str) and error.kind in _MODEL_ERRORS else "model_failed"
            raise _SessionError(stage, code) from None
        except _SessionError:
            raise
        except Exception:
            raise _SessionError(stage, f"{stage}_failed") from None

    def _update_playback(self, speaker):
        played = speaker.played_frames
        self._set(playback_frames=played, playback_diagnostics=getattr(speaker, "playback_diagnostics", {}))
        return played

    def _connect_scenario(self, *, reconnected=False):
        instructions = self._scenario.instructions(
            self._rule, until_event=self._until_event, reconnected=reconnected,
        )
        return self._realtime_factory(
            instructions=instructions, tools=self._scenario.tools(), stop=self,
        )

    def _wait_video_preroll(self, local_ready):
        if self._video_preroll_ready is None:
            if self._on_audio is not None:
                self._wait_retry(local_ready + self._scenario.clip_preroll_seconds - self._clock())
        else:
            deadline = local_ready + _PREROLL_WAIT_TIMEOUT
            while not self.is_set():
                try:
                    ready = self._video_preroll_ready()
                except Exception:
                    self._error("clip", "video_preroll_unavailable")
                    return
                if ready is True:
                    break
                remaining = deadline - self._clock()
                if remaining <= 0:
                    self._error("clip", "video_preroll_timeout")
                    return
                self._halt.wait(min(.05, remaining))
        if not self.is_set():
            self._scenario.on_preroll_ready(self)

    def _exchange_scenario(self, microphone, speaker):
        if self.is_set():
            return
        local_ready = self._clock()
        self._scenario.on_local_ready(self, local_ready)
        loop = None
        delay = 1.0
        reconnected = False
        while not self.is_set():
            connected_at = None
            try:
                self._scenario.on_connect_start(self)
                with self._connect_scenario(reconnected=reconnected) as client:
                    if self.is_set():
                        return
                    connected_at = self._clock()
                    self._scenario.on_connect(self, reconnected=reconnected)
                    self._set(model_connected=True, model_ever_connected=True)
                    if not reconnected:
                        self._wait_video_preroll(local_ready)
                        if self.is_set():
                            return
                    loop = _ScenarioMediaLoop(self, self._scenario, client, microphone, speaker, previous=loop)
                    with self._status_lock:
                        self._media_ready = True
                    loop.run()
                break
            except (MAPError, _SessionError) as error:
                self._set(model_connected=False)
                if self.is_set():
                    return
                if loop is not None and loop.confirmed_at is not None:
                    break
                if self._scenario.reconnect and _is_transient_map_error(error):
                    self._error("model", error.kind)
                    speaker.interrupt()
                    reconnected = True
                    if connected_at is not None and self._clock() - connected_at >= _RECONNECT_MAX:
                        delay = 1.0
                    self._wait_retry(delay)
                    delay = min(delay * 2, _RECONNECT_MAX)
                    continue
                if loop is not None and isinstance(error, MAPError):
                    if self._scenario.on_connection_lost(loop.ctx, error):
                        break
                raise
            finally:
                self._set(model_connected=False)
        if loop is not None and loop.confirmed_at is not None:
            loop.finish_confirmed()
        elif loop is not None:
            self._scenario.on_session_ended(self, loop)

    def _wait_retry(self, delay):
        until = self._clock() + delay
        while not self.is_set():
            remaining = until - self._clock()
            if remaining <= 0:
                return
            self._halt.wait(min(.1, remaining))

    def _finish(self, end):
        with self._status_lock:
            if self._status["end"] is None:
                self._status["end"] = end
        self._halt.set()
        self._external_stop.set()

    def _set(self, *, progress_at=None, **status):
        with self._status_lock:
            if progress_at is not None:
                self._progress_at = progress_at
            self._status.update(status)

    def _get(self, field):
        with self._status_lock:
            return self._status[field]

    def _count(self, field):
        with self._status_lock:
            self._status[field] += 1

    def _error(self, stage, code):
        with self._status_lock:
            self._status["errors"][stage] = code

    def status(self):
        """Return aggregates and fixed error codes without media or conversation text."""
        with self._status_lock:
            result = {**self._status, "errors": self._status["errors"].copy()}
            for key, value in result.items():
                if isinstance(value, dict) and key != "errors":
                    result[key] = value.copy()
            progress_at = self._progress_at
            media_ready = self._media_ready
        progress_age_ms = None if progress_at is None else max(0, round((self._clock() - progress_at) * 1000))
        expired = self._expired() if result["end"] is None else result["end"] == "time_limit"
        active = result["model_connected"] and media_ready and not self.is_set()
        worker = self._thread
        running = worker is not None and worker.is_alive()
        return {
            **result,
            "active": active,
            "closed": self._closed,
            "expired": expired,
            "progress_age_ms": progress_age_ms,
            "paused": not active,
            "camera": running and self._camera.running,
            "microphone": running and self._microphone.running,
            "speak_succeeded": int(result["playback_frames"] > 0),
        }
