"""Supervised, expiring delivery interaction built on core.realtime_session."""

from collections import deque
import json
import time

from core.models import MAPError
from core.realtime_session import (
    MAX_DURATION,
    RealtimeDutySession,
    RealtimeScenario,
    _BaseMediaLoop,
    _CLIP_BATCH_SECONDS,
    _CLIP_PREROLL,
    _CONFIRMED_TAIL,
    _DEFAULT_CAPABILITIES as _CAPABILITIES,
    _FRAMES_PER_UNIT,
    _MAX_PLAYBACK_AGE,
    _MAX_REPORT_AGE,
    _MODEL_ERRORS,
    _MODEL_PCM_BYTES_PER_UNIT,
    _RECONNECT_MAX,
    _SessionError,
    _ZERO,
    _is_transient_map_error,
)
from native.audio import FRAME_BYTES, pcm
from native.busy import BUSY_PATH
from native.camera.agent import AgentCamera
from skills.delivery import realtime as delivery


_TASK = "live-delivery"
_PLAYBACK_PREROLL_BYTES = FRAME_BYTES * 192
_PICKUP_MAX_CALLS = 128
_PICKUP_DIAGNOSTICS = (
    "tool_errors", "verify_reported", "verify_accepted", "verify_rejected",
    "complete_reported", "complete_accepted", "complete_rejected",
    "invalid_fields", "stale_unit", "no_recent_voice", "duplicate_voice", "suffix_mismatch",
)
_PICKUP_STARTUP_PHASES = (
    "local_ready", "connect_start", "model_connected", "preroll_ready",
    "first_unit", "arrived", "first_prompt_submitted",
)


class _MediaLoop(_BaseMediaLoop):
    """Dropoff reception loop using DeliveryReport arrival/preroll/placement state."""

    def __init__(self, owner, client, microphone, speaker, processor=None, *,
                 on_dialogue=None, on_confirmed=None, until_event=False, previous=None):
        super().__init__(
            owner,
            client,
            microphone,
            speaker,
            processor=processor,
            on_dialogue=on_dialogue,
            on_confirmed=on_confirmed,
            until_event=until_event,
            mute_uplink_during_playback=False,
            clip_batch_seconds=None,
            clip_preroll_seconds=_CLIP_PREROLL,
            confirmed_tail_seconds=_CONFIRMED_TAIL,
            previous=previous,
        )
        self.report = previous.report if previous is not None else delivery.DeliveryReport()
        self.visit_boundary = previous.visit_boundary if previous is not None else None
        self.playback_start_unit = 0 if self.report.arrived else None
        self.preroll = {}
        self.preroll_bytes = 0
        self.heard_preroll = deque(maxlen=3)
        self.playback_mark = None
        self.confirmation_mark = None

    def _after_step(self):
        self._trim_preroll()
        super()._after_step()

    def _receive(self, event):
        if self.playback_mark is not None:
            self._track_playback(self.speaker.played_frames)
        kind = event.get("type")
        if kind == "response.spoken.delta":
            self._audio_output(event.get("pcm48"), event.get("unit_index"))
            return
        if kind == "response.spoken.abort":
            self.speaker.interrupt()
            self.playback_mark = self.confirmation_mark = None
            self.preroll.clear()
            self.preroll_bytes = 0
            return
        if kind == "response.tool_call.done" and "error" not in event:
            had_visitor = self.report.arrived
            accepted = self._report(event.get("call"), event.get("unit_index"))
            self.client.send_tool_result(event["tool_call_id"], json.dumps({"accepted": accepted}))
            if self.report.arrived and not had_visitor:
                for index, audio in sorted(self.preroll.items()):
                    if index >= self.playback_start_unit:
                        self._audio_output(bytes(audio), index)
                    else:
                        self.owner._error("speaker", "playback_before_arrival")
                self.preroll.clear()
                self.preroll_bytes = 0
            if not self.until_event and self.owner._get("placement") is not None:
                self.owner._finish("completed")
            return
        super()._receive(event)

    def _trim_preroll(self):
        for index in tuple(self.preroll):
            if self._model_frame(index, _MAX_REPORT_AGE) is None:
                self.preroll_bytes -= len(self.preroll.pop(index))
                self.owner._error("speaker", "playback_unit_expired")

    def _audio_output(self, audio, unit_index):
        if not audio or not self.owner._allows("speak"):
            return
        if type(unit_index) is not int:
            self.owner._error("speaker", "playback_unit_unbound")
            return
        max_age = _MAX_PLAYBACK_AGE if self.report.arrived else _MAX_REPORT_AGE
        indexed = self._model_frame(unit_index, max_age)
        if indexed is None:
            self.owner._error("speaker", "playback_unit_expired")
            return
        index = indexed[0]
        if self.report.arrived:
            if index < self.playback_start_unit:
                self.owner._error("speaker", "playback_before_arrival")
                return
            watch = (self.on_dialogue is not None and self.dialogue_at is None
                     and self.playback_mark is None and bool(audio.strip(b"\0")))
            played = self.speaker.played_frames if watch else None
            if not self.speaker.offer(audio):
                self.owner._error("speaker", "playback_dropped")
            elif watch:
                self.playback_mark = (indexed[1].at, played)
        else:
            self._trim_preroll()
            if self.preroll_bytes + len(audio) > _PLAYBACK_PREROLL_BYTES:
                self.owner._error("speaker", "playback_buffer_full")
                return
            self.preroll.setdefault(index, bytearray()).extend(audio)
            self.preroll_bytes += len(audio)

    def _track_playback(self, played):
        if self.playback_mark is not None and played > self.playback_mark[1]:
            self._mark_dialogue(self.playback_mark[0])

    def _mark_dialogue(self, at):
        if self.dialogue_at is None:
            self.dialogue_at = at
            self.playback_mark = None
            if not self.until_event:
                self._notify_clip(self.on_dialogue, at)
            if self.confirmation_mark is not None:
                self._mark_confirmation(self.confirmation_mark)
                self.confirmation_mark = None

    def _mark_confirmation(self, at):
        if self.on_confirmed is None or self.confirmed_at is not None:
            return
        if self.dialogue_at is not None and at >= self.dialogue_at:
            self.confirmed_at = at
            self._notify_clip(self.on_confirmed, at)
        elif self.playback_mark is not None and at >= self.playback_mark[0] and self.confirmation_mark is None:
            self.confirmation_mark = at

    def _report(self, call, unit_index):
        if not isinstance(call, dict) or call.get("name") != "report_delivery" or not self.owner._allows("observe"):
            return False
        if self.until_event and self.confirmed_at is not None:
            return False
        if type(unit_index) is not int:
            self.owner._error("model", "report_unit_unbound")
            return False
        indexed = self._model_frame(unit_index, _MAX_REPORT_AGE)
        if indexed is None:
            self.owner._error("model", "report_unit_expired")
            return False
        index, frame, audio_seq = indexed
        if self.visit_boundary is not None and frame.seq <= self.visit_boundary:
            return False
        can_listen = self.owner._allows("listen")
        arguments = call.get("arguments")
        if (not self.report.arrived and index in self.audible_units and can_listen
                and isinstance(arguments, dict) and arguments.get("event") == "heard"):
            self.heard_preroll.append(index)
        updates = self.report.apply(
            call, frame_seq=frame.seq, audio_seq=audio_seq, can_listen=can_listen,
        )
        if updates is None:
            return False
        if "visits" in updates:
            self.playback_start_unit = index
            if can_listen and index in self.heard_preroll:
                self._mark_dialogue(frame.at)
            self.heard_preroll.clear()
            if self.until_event:
                updates["visits"] += self.owner._get("visits")
                updates.update(departed=False, placement=None, progress=None)
        if "listen_succeeded" in updates and index in self.audible_units:
            self._mark_dialogue(frame.at)
        if updates.get("progress") == "at_target" or updates.get("placement") == "confirmed":
            if self.until_event:
                self.confirmed_at = frame.at
                updates["placement"] = "confirmed"
            else:
                self._mark_confirmation(frame.at)
        elif self.until_event and updates.get("departed"):
            self.visit_boundary = frame.seq
            self.visit_boundary_at = frame.at
            self._reset_visitor()
        if "progress" in updates:
            self.owner._set(progress_at=frame.at, **updates)
        else:
            self.owner._set(**updates)
        return True

    def _reset_visitor(self):
        self.report = delivery.DeliveryReport()
        self.audio.clear()
        self.playback_start_unit = None
        self.dialogue_at = self.playback_mark = None
        self.preroll.clear()
        self.preroll_bytes = 0
        self.heard_preroll.clear()
        self.audible_units.clear()
        self.speaker.interrupt()


class _PickupScenario(RealtimeScenario):
    """Courier pickup scenario running on top of RealtimeDutySession."""

    task_name = _TASK
    capabilities = _CAPABILITIES
    reconnect = False
    mute_uplink_during_playback = True
    clip_batch_seconds = _CLIP_BATCH_SECONDS
    max_tool_calls = _PICKUP_MAX_CALLS

    def __init__(self, grant):
        self.grant = grant
        self.verified_at = None
        self.tool_errors = 0
        self.stage = "waiting"

    @property
    def clip_preroll_seconds(self):
        return _CLIP_PREROLL

    def initial_status(self):
        return {
            "pickup_stage": "waiting",
            "pickup_diagnostics": dict.fromkeys(_PICKUP_DIAGNOSTICS, 0),
            "pickup_startup_ms": dict.fromkeys(_PICKUP_STARTUP_PHASES),
        }

    def before_start(self, session):
        if not self.grant.available:
            session._set(pickup_stage="invalid")
            session._error("pickup", "pickup_grant_unavailable")
            session._finish("pickup_invalid")
            return False
        return True

    def instructions(self, rule, *, until_event=False, reconnected=False):
        return delivery.pickup_instructions(rule)

    def tools(self):
        return delivery.PICKUP_TOOLS

    def on_local_ready(self, session, at):
        session._mark_pickup_startup("local_ready", at)

    def on_connect_start(self, session):
        session._mark_pickup_startup("connect_start")

    def on_connect(self, session, *, reconnected=False):
        session._mark_pickup_startup("model_connected")

    def on_preroll_ready(self, session):
        session._mark_pickup_startup("preroll_ready")

    def on_first_unit(self, session, at):
        session._mark_pickup_startup("first_unit", at)

    def on_first_spoken(self, ctx, at):
        # The source frame's timestamp anchors the clip, not audio submission.
        ctx.session._mark_pickup_startup("first_prompt_submitted")

    def _set_stage(self, ctx, stage):
        self.stage = stage
        ctx.set_status(pickup_stage=stage)

    def _invalidate(self, ctx, reason):
        self.grant.revoke()
        ctx.interrupt_speaker()
        self._set_stage(ctx, "invalid")
        ctx.error("pickup", reason)

    def should_finish_early(self, ctx):
        return self.stage == "invalid"

    def on_tool_limit(self, ctx):
        self._invalidate(ctx, "pickup_tool_limit")

    def on_tick(self, ctx, now):
        count = getattr(ctx.client, "tool_error_count", None)
        if type(count) is int and count > self.tool_errors:
            self.tool_errors = count
            ctx.session._set_pickup_tool_errors(count)

    def on_tool_call(self, ctx, call_id, name, arguments, *, unit_index, frame_at):
        args = delivery.pickup_arguments({"name": name, "arguments": arguments})
        if args is None:
            return {"ok": False}
        kind = args["event"]
        if kind == "get_pickup_code":
            ctx.session._count_pickup("verify_reported")
            if self.verified_at is not None or self.stage == "invalid" or ctx.is_stopped():
                return {"ok": False}
            candidate = args.get("phone_suffix")
            if not isinstance(candidate, str) or set(args) != {"event", "phone_suffix"}:
                ctx.session._count_pickup("invalid_fields")
                return {"ok": False}
            if ctx.recent_frame_at(unit_index) is None:
                ctx.session._count_pickup("stale_unit")
                return {"ok": False}
            code = self.grant.verify(candidate.strip())
            if ctx.is_stopped():
                return {"ok": False}
            if code is not None:
                self.verified_at = ctx.clock()
                ctx.count("listen_succeeded")
                ctx.session._count_pickup("verify_accepted")
                self._set_stage(ctx, "verified")
                return {"ok": True, "pickup_code": code}
            ctx.session._count_pickup("verify_rejected")
            ctx.session._count_pickup("suffix_mismatch")
            if not self.grant.available:
                self._invalidate(ctx, "pickup_grant_unavailable")
            return {"ok": False}

        ctx.session._count_pickup("complete_reported")
        if ctx.confirmed_at is not None:
            return {"accepted": True}
        # The model decides when the package is gone. A missing frame must never
        # be replaced by a wall-clock timestamp or the frame used for verification.
        frame_at = ctx.recent_frame_at(unit_index)
        if (self.verified_at is None or self.stage != "verified" or ctx.is_stopped()
                or frame_at is None or frame_at <= self.verified_at or set(args) != {"event"}):
            ctx.session._count_pickup("complete_rejected")
            return {"accepted": False}
        ctx.complete(frame_at, placement="taken")
        self._set_stage(ctx, "taken")
        ctx.session._count_pickup("complete_accepted")
        return {"accepted": True}

    def on_connection_lost(self, ctx, error):
        if ctx.confirmed_at is None and self.stage != "invalid" and not ctx.is_stopped():
            self._invalidate(ctx, "pickup_connection_lost")
        return True

    def on_session_ended(self, session, loop):
        if self.stage == "invalid" and not session.is_set():
            session._finish("pickup_invalid")

    def on_close(self, session):
        self.grant.revoke()


class _DropoffScenario(RealtimeScenario):
    """Placeholder scenario metadata for dropoff mode (handled by _MediaLoop)."""

    task_name = _TASK
    capabilities = _CAPABILITIES


class DeliverySession(RealtimeDutySession):
    """Borrow the preview's AgentCamera and run dropoff or pickup delivery duty."""

    clip_postroll_seconds = 3.0

    def __init__(
        self, camera, *, rule, realtime_factory, hardware, duration=180, stop=None, expires_at=None,
        owner_timezone=None, clock=time.monotonic, wall_clock=time.time, busy_path=BUSY_PATH,
        speaker_factory=None, on_dialogue=None, on_confirmed=None, on_audio=None, on_batch=None,
        pickup_grant=None, video_preroll_ready=None,
    ):
        if not isinstance(camera, AgentCamera):
            raise TypeError("delivery requires the preview's AgentCamera")
        if pickup_grant is not None and not all(
                callable(getattr(pickup_grant, name, None)) for name in ("verify", "revoke")
        ):
            raise TypeError("pickup requires a one-use grant")
        self._pickup_grant = pickup_grant
        scenario = _PickupScenario(pickup_grant) if pickup_grant is not None else _DropoffScenario()
        super().__init__(
            camera,
            rule=rule,
            scenario=scenario,
            realtime_factory=realtime_factory,
            hardware=hardware,
            duration=duration,
            stop=stop,
            expires_at=expires_at,
            owner_timezone=owner_timezone,
            clock=clock,
            wall_clock=wall_clock,
            busy_path=busy_path,
            speaker_factory=speaker_factory,
            on_dialogue=on_dialogue,
            on_confirmed=on_confirmed,
            on_audio=on_audio,
            on_batch=on_batch,
            video_preroll_ready=video_preroll_ready,
            wait_media_ready=pickup_grant is not None,
        )

    def _exchange(self, cleanup, speaker_factory):
        if self._pickup_grant is not None:
            super()._exchange(cleanup, speaker_factory)
            return
        # Dropoff mode preserves its exact original pre-connect & reconnect behavior.
        stage = "microphone"
        try:
            if len(pcm.speech_copy(_ZERO * _FRAMES_PER_UNIT)) != _MODEL_PCM_BYTES_PER_UNIT:
                raise _SessionError(stage, "resample_failed")
            if self.is_set():
                return
            instructions = delivery.instructions(self._rule, until_event=self._until_event)
            client = None
            if not self._until_event:
                stage = "model"
                client = cleanup.enter_context(self._connect_dropoff(instructions))
                self._set(model_connected=True, model_ever_connected=True)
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
                if self._until_event:
                    if self._on_audio is not None:
                        self._wait_retry(_CLIP_PREROLL)
                    self._exchange_until_confirmed(instructions, subscription, speaker)
                else:
                    _MediaLoop(
                        self, client, subscription, speaker,
                        on_dialogue=self._on_dialogue, on_confirmed=self._on_confirmed,
                    ).run()
            finally:
                self._update_playback(speaker)
        except MAPError as error:
            code = error.kind if isinstance(error.kind, str) and error.kind in _MODEL_ERRORS else "model_failed"
            raise _SessionError(stage, code) from None
        except _SessionError:
            raise
        except Exception:
            raise _SessionError(stage, f"{stage}_failed") from None

    def _connect_dropoff(self, instructions):
        return self._realtime_factory(instructions=instructions, tools=delivery.TOOLS, stop=self)

    def _exchange_until_confirmed(self, instructions, microphone, speaker):
        loop = None
        delay = 1.0
        while not self.is_set():
            connected_at = None
            try:
                context = instructions
                if loop is not None and loop.report.arrived:
                    context += ("\n\n连接已恢复，平台已记录访客到访。请根据恢复后的新画面继续接待。"
                                "如访客已经离开，请核实本轮放置结果。")
                with self._connect_dropoff(context) as client:
                    connected_at = self._clock()
                    self._set(model_connected=True, model_ever_connected=True)
                    loop = _MediaLoop(
                        self, client, microphone, speaker, on_dialogue=self._on_dialogue,
                        on_confirmed=self._on_confirmed, until_event=True, previous=loop,
                    )
                    loop.run()
                if loop.confirmed_at is not None:
                    loop.finish_confirmed()
                return
            except (MAPError, _SessionError) as error:
                self._set(model_connected=False)
                if self.is_set():
                    return
                if loop is not None and loop.confirmed_at is not None:
                    loop.finish_confirmed()
                    return
                if not _is_transient_map_error(error):
                    raise
                self._error("model", error.kind)
            finally:
                self._set(model_connected=False)
            speaker.interrupt()
            if connected_at is not None and self._clock() - connected_at >= _RECONNECT_MAX:
                delay = 1.0
            self._wait_retry(delay)
            delay = min(delay * 2, _RECONNECT_MAX)

    def _count_pickup(self, field):
        with self._status_lock:
            self._status["pickup_diagnostics"][field] += 1

    def _mark_pickup_startup(self, phase, at=None):
        if at is None:
            at = self._clock()
        with self._status_lock:
            timings = self._status["pickup_startup_ms"]
            if timings[phase] is None:
                timings[phase] = max(0, round((at - self._started) * 1000))

    def _set_pickup_tool_errors(self, count):
        with self._status_lock:
            self._status["pickup_diagnostics"]["tool_errors"] = count
