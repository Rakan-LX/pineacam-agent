"""Run the supervised delivery console on the board through a loopback SSH tunnel."""

import argparse
from contextlib import ExitStack
from functools import partial
from importlib import import_module
import logging
from math import ceil, isfinite
import os
from pathlib import Path
import signal
from sqlite3 import Error as SQLiteError
import sys
from threading import Event, Thread
from time import monotonic, sleep, time
from uuid import uuid4

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.vision import stream_with_agent
from native.camera.agent import AgentCamera
from tests.live_console import HEARTBEAT_SECONDS, Console, Rejected, Server
from tools.speech import DEFAULT_KEY_FILE


DEFAULT_RULE = "今天有快递送来，请让快递员放在门口的置物凳上，放置后核实位置。"
MODEL = "MiniCPM-o-5.5"
PORT = 18764
DURATION = 180
CARD_PORT = 18768
CARD_DUTY_TIMEOUT = 0.2
CARD_BINDING = Path("/root/.config/pineacam-door/botmux-notification/binding.json")
CARD_STORE = Path("/var/lib/pineacam-delivery/tasks.sqlite")
OWNER_TOKEN = Path("/run/pineacam-delivery/owner.token")
CALLBACK_TOKEN = Path("/run/pineacam-delivery/callback.token")
RULE_STATES = frozenset({"connecting", "waiting", "ready", "cancelled", "expired", "unavailable",
                         "pickup_unavailable"})
PUSH_STATES = frozenset({"buffering", "preparing", "sending", "sent", "failed", "unknown", "cancelled", "not_sent"})


def _valid_rule(rule):
    return isinstance(rule, str) and 0 < len(rule) <= 2000 and bool(rule.strip())


def _live_realtime(key_file, **options):
    from tools.omni import OmniSession

    return OmniSession(key_file).connect(**options)


def _warm_pickup_dependencies():
    """Warm local modules with synthetic silence. Each live run checks them again."""
    try:
        import_module("core.delivery_session")
        import_module("websockets.sync.client")
        from native.audio import INPUT_RATE, pcm

        silence = bytes(INPUT_RATE * 2)
        pcm.speech_copy(silence)
    except Exception:
        # This optimization never controls whether a pickup may start.
        pass


class DeliveryConsole(Console):
    """Share one AVC stream with the delivery session's latest-frame slot."""

    actions = ("start", "reception", "stop_reception", "pause", "quit",
               "panel_open", "panel_tick", "panel_close")

    def __init__(self, *, realtime_factory, rule=DEFAULT_RULE, hardware=True,
                 stream=stream_with_agent, session_factory=None, duration=None, rule_source=None,
                 push_video=False, clip_factory=None, push_factory=None, keep_inbox_open=False,
                 until_event=False, pickup_warmup=None):
        if rule_source is None and not _valid_rule(rule):
            raise ValueError("a delivery rule of 1–2000 characters is required")
        if duration is not None and not 0 < duration <= DURATION:
            raise ValueError("delivery may be active for at most 180 seconds")
        if not hardware and stream is stream_with_agent:
            raise ValueError("simulation requires an injected stream")
        if push_video and rule_source is None:
            raise ValueError("video push requires the Feishu delivery inbox")
        # Both the board and injected stream use the same AVC browser protocol.
        super().__init__(True, avc=True)
        self.hardware = hardware
        self.rule = rule if rule_source is None else None
        self._rule_source = rule_source
        self._rule_status = "ready" if rule_source is None else "connecting"
        self._rule_revision = 0
        self._task_kind = "dropoff"
        self._pickup_started = None
        self._pickup_warmup = pickup_warmup
        self._command_id = None
        self._keep_inbox_open = keep_inbox_open
        self._panel_until = 0.0
        self._until_event = until_event and duration is None
        if self._until_event and rule_source is None:
            raise ValueError("delivery until placement requires an authorized task source")
        if self._until_event:
            self.last_heartbeat = monotonic() - HEARTBEAT_SECONDS
        self.duration = None if self._until_event else DURATION if duration is None else duration
        self._task_expires_at = None
        self._stream = stream
        self._session_factory = session_factory
        self._realtime_factory = realtime_factory
        self._session = None
        self._feed = None
        self._preview_live_at = None
        self._push_video = push_video
        self._clip_factory = clip_factory
        self._push_factory = push_factory
        self._clip = self._push = self._push_deadline = None
        self._push_error = False
        self._reception_rule = None
        self._run_id = None
        self._last_completed = None
        self._reception_stop = None
        self._result = {}
        self._deadline = None
        self._end = None

    def snapshot(self, *, heartbeat=False):
        result = super().snapshot(heartbeat=heartbeat)
        with self.lock:
            reception_rule = self._reception_rule
            current = reception_rule == (self.rule, self._rule_revision)
            session = self._session if current else None
            stop = self._reception_stop
            state = "idle" if stop is None else "stopping" if stop.is_set() else "running"
            seconds = max(0, ceil(self._deadline - monotonic())) if self._deadline else 0
            end = self._end
            clip, push, push_error = self._clip, self._push, self._push_error
            delivery = {**self._result, "rule": self.rule, "model": MODEL,
                        "state": state, "remaining_seconds": seconds if state == "running" else 0,
                        "rule_source": "local" if self._rule_source is None else "feishu",
                        "rule_status": self._rule_status, "rule_revision": self._rule_revision,
                        "push_video": self._push_video, "until_event": self._until_event,
                        "kind": self._task_kind,
                        "pickup_used": self._task_kind == "pickup" and self._pickup_started == self._rule_revision}
        if session is not None:
            delivery.update(self._session_result(session))
        if end is not None:
            delivery["end"] = end
        if self._push_video:
            try:
                duration = clip.duration_seconds() if clip is not None else 0
                duration = min(120, max(0, duration)) if isfinite(duration) else 0
            except Exception:
                duration = 0
            busy = push is not None and push.busy()
            status = "cancelled" if busy else "not_sent"
            if current or reception_rule is None:
                try:
                    status = push.status() if push is not None else "failed" if push_error else "not_sent"
                except Exception:
                    status = "unknown"
            status = status if isinstance(status, str) and status in PUSH_STATES else "unknown"
            delivery.update(push_status=status, push_busy=busy, push_buffered_seconds=duration)
        return {**result, "audio_available": False, "delivery": delivery}

    def maintain(self, *, shutdown=False):
        if not super().maintain(shutdown=shutdown):
            return False
        with self.lock:
            return self._reception_stop is None and (self._push is None or not self._push.busy())

    def _panel(self, action):
        # A local screen is an independent preview consumer, never a duty trigger.
        # Renewals cannot undo an explicit pause or silently restart a failed camera.
        with self.lock:
            self._expire()
            if not self._until_event or self.closing:
                raise Rejected(409, "设备预览不可用。")
            if action == "panel_close":
                self._panel_until = 0.0
                self._expire()
            else:
                if action == "panel_tick" and self._panel_until <= monotonic():
                    raise Rejected(409, "请在设备上重新开启预览。")
                if self.camera_job is None and action == "panel_open":
                    self._start_job("start")
                if self.camera not in ("starting", "live"):
                    raise Rejected(409, "相机正在释放或已暂停。")
                self._panel_until = monotonic() + 3.0
            return {"camera": self.camera}

    def act(self, action, *, task=None):
        if task is None and action in ("panel_open", "panel_tick", "panel_close"):
            return self._panel(action)
        if task is None:
            return super().act(action)
        if action not in ("reception", "stop_reception"):
            raise Rejected(404, "找不到快递值守操作。")
        with self.lock:
            self._expire()
            if self.closing or (self.rule, self._rule_revision) != (task.text, task.version):
                raise Rejected(409, "快递任务已过期或变更。")
            if action == "reception" and not self._until_event and self.camera != "live":
                raise Rejected(409, "请先开启相机预览。")
            self._act(action)
        # A remote button is not a browser heartbeat.
        return self.snapshot()

    def reception_state(self, task):
        """Return the observed state for the matching rule and revision only."""
        rule_key = task.text, task.version
        with self.lock:
            self._expire()
            if (self.rule, self._rule_revision) != rule_key:
                return None
            stop = self._reception_stop
            if stop is None:
                return None if self._push is not None and self._push.busy() else False
            if self._reception_rule != rule_key or stop.is_set() or self._session is None:
                return None
            session = self._session
        result = self._session_result(session)
        if result.get("active") is not True or result.get("microphone") is not True:
            return None
        with self.lock:
            if ((self.rule, self._rule_revision) == rule_key and self._reception_stop is stop
                    and self._session is session and not stop.is_set()):
                return True
        return None

    def reception_outcome(self, task, *, include_run_id=False):
        """Read the terminal outcome only after this run's media work has settled."""
        rule_key = task.text, task.version
        with self.lock:
            self._expire()
            if not self._until_event or (self.rule, self._rule_revision) != rule_key:
                return None
            outcome = self._terminal_outcome() if self._reception_rule == rule_key else None
            if include_run_id and self._last_completed is not None and (
                    outcome is None or outcome["end"] not in ("completed", "pickup_alert")):
                completed_rule, completed = self._last_completed
                if completed_rule == rule_key:
                    return {**completed, "current": False}
            if outcome is not None and not include_run_id:
                outcome.pop("run_id")
            return outcome

    def _terminal_outcome(self):
        if self._reception_stop is not None or self._end is None or (
                self._push is not None and self._push.busy()):
            return None
        try:
            status = (self._push.status() if self._push is not None
                      else "failed" if self._push_error else "not_sent")
        except Exception:
            status = "unknown"
        if status not in ("sent", "failed", "unknown", "cancelled", "not_sent"):
            status = "unknown"
        outcome = {"end": self._end, "placement": self._result.get("placement"),
                   "push_status": status, "run_id": self._run_id}
        if self._end == "pickup_invalid":
            errors = self._result.get("errors")
            failure = errors.get("pickup") if isinstance(errors, dict) else None
            if isinstance(failure, str) and failure.startswith("pickup_prompt_"):
                outcome["pickup_prompt_failed"] = True
        return outcome

    def _remember_completion(self):
        if self._until_event and self._end in ("completed", "pickup_alert"):
            outcome = self._terminal_outcome()
            if outcome is not None:
                self._last_completed = self._reception_rule, outcome

    def _act(self, action):
        if action == "reception":
            self._start_reception()
        elif action == "stop_reception":
            self._stop_reception("stopped")
        else:
            super()._act("pause" if action == "quit" and self._keep_inbox_open else action)

    def _start_job(self, action):
        super()._start_job(action)
        self._feed = AgentCamera()
        self._preview_live_at = None
        if self._push_video:
            self._push_error = False
            try:
                factory = self._clip_factory
                if factory is None:
                    from native.video.delivery_clip import DeliveryClip

                    factory = DeliveryClip
                self._clip = factory()
            except Exception:
                self._push_error = True

    def _start_reception(self):
        if self.rule is None:
            raise Rejected(409, "请等待飞书下发有效的快递任务。")
        if self._reception_stop is not None:
            raise Rejected(409, "快递接待正在运行或释放。")
        if self._push is not None and self._push.busy():
            raise Rejected(409, "正在处理上次接待视频，请稍候或停止接待。")
        self._remember_completion()
        expires_at = self._task_expires_at
        if self._until_event and (expires_at is None or time() >= expires_at):
            raise Rejected(409, "快递任务已过期或变更。")
        grant = None
        if self._task_kind == "pickup":
            if not self._until_event or self._pickup_started == self._rule_revision:
                raise Rejected(409, "取件授权已失效，请重新下发任务。")
            grant = self._rule_source.pickup_grant(self._rule_revision)
            if grant is None or not grant.available:
                raise Rejected(409, "取件授权已失效，请重新下发任务。")
        if self._until_event and self.camera_job is None:
            self._start_job("start")
        if self._feed is None or self.camera not in ("starting", "live"):
            raise Rejected(409, "请先开启相机预览。")
        stop = Event()
        deadline = None if self._until_event else monotonic() + self.duration
        push = None
        clip = self._clip
        if clip is not None:
            self._push_error = False
            try:
                factory = self._push_factory
                if factory is None:
                    from core.delivery_push import DeliveryPush
                    from native.video.delivery_clip import DeliveryAudio

                    factory = partial(DeliveryPush, audio=DeliveryAudio(), pickup=grant is not None)
                push = factory(self._rule_source, self._rule_revision, clip)
            except Exception:
                self._push_error = True
        video_preroll_ready = getattr(clip, "has_preroll", None) if grant is not None and push is not None else None
        rule_key = (self.rule, self._rule_revision)
        worker = Thread(target=self._run_reception, name="delivery-console-reception", daemon=True,
                        args=(self._feed, rule_key, stop, deadline, push, expires_at, grant, video_preroll_ready))
        try:
            worker.start()
        except RuntimeError:
            if push is not None:
                push.cancel()
            raise Rejected(503, "无法启动快递接待。") from None
        self._push = push
        if grant is not None:
            self._pickup_started = self._rule_revision
        self._push_deadline = deadline if push is not None else None
        self._reception_rule = rule_key
        self._run_id = uuid4().hex if self._until_event else None
        self._reception_stop = stop
        self._result = {}
        self._deadline = deadline
        self._end = None

    def _stop_reception(self, reason):
        stop = self._reception_stop
        if stop is not None and not stop.is_set():
            self._end = reason
            stop.set()
        elif self._until_event and stop is None and reason == "stopped" and self._end == "completed":
            self._remember_completion()
            self._result = {}
            self._end = reason
        if self._push is not None:
            self._push.cancel()

    def _close_clip(self):
        clip, self._clip = self._clip, None
        if clip is not None:
            try:
                clip.close()
            except Exception:
                self._push_error = True

    def _pause(self):
        self._panel_until = 0.0
        self._stop_reception("shutdown" if self.closing else "paused")
        self._close_clip()
        super()._pause()

    def _expire(self):
        now = monotonic()
        if self._until_event:
            if not self.closing:
                self._refresh_rule()
            if now - self.last_heartbeat >= HEARTBEAT_SECONDS:
                self._close_avc()
                push_busy = self._push is not None and self._push.busy()
                if (now >= self._panel_until and self.camera in ("starting", "live")
                        and self._reception_stop is None and not push_busy):
                    super()._pause()
            return
        if now - self.last_heartbeat >= HEARTBEAT_SECONDS:
            self._stop_reception("heartbeat_lost")
        elif self._deadline is not None and now >= self._deadline:
            self._stop_reception("time_limit")
        elif self._push_deadline is not None and now >= self._push_deadline:
            self._push.cancel()
            self._push_deadline = None
        closing = self.closing
        super()._expire()
        if self._keep_inbox_open:
            self.closing = closing
        if self._rule_source is not None and not self.closing:
            self._refresh_rule()

    def _refresh_rule(self):
        command = None
        expires_at = None
        kind = "dropoff"
        try:
            update = self._rule_source.snapshot()
            kind = update.get("kind", "dropoff")
            if kind is None and update.get("status") != "ready":
                kind = "dropoff"
            if kind not in ("dropoff", "pickup"):
                raise ValueError("invalid delivery task type")
            status, revision = update["status"], update["revision"]
            rule = update["rule"] if status == "ready" else None
            if (status not in RULE_STATES or type(revision) is not int or revision < 0
                    or status == "ready" and not _valid_rule(rule)):
                raise ValueError("invalid delivery inbox status")
            if self._until_event and rule is not None:
                expires_at = update.get("expires_at")
                if type(expires_at) not in (int, float) or not isfinite(expires_at):
                    raise ValueError("invalid delivery task expiry")
                if time() >= expires_at:
                    status, rule, expires_at = "expired", None, None
            command_id = update.get("command_id", 0)
            if type(command_id) is int and command_id >= 0:
                if self._command_id is None:
                    self._command_id = command_id
                elif command_id > self._command_id:
                    self._command_id = command_id
                    now = monotonic()
                    command_at = update.get("command_at")
                    current_preview = ("command_at" not in update or (
                        self._preview_live_at is not None and type(command_at) in (int, float)
                        and isfinite(command_at) and self._preview_live_at <= command_at <= now
                    ))
                    if (rule is not None and self.camera == "live" and current_preview
                            and now - self.last_heartbeat < HEARTBEAT_SECONDS):
                        command = update.get("command")
        except Exception:
            status, revision, rule = "unavailable", self._rule_revision, None
            kind = self._task_kind
        changed = (rule, revision, kind) != (self.rule, self._rule_revision, self._task_kind)
        if changed or command == "stop":
            reason = "stopped" if command == "stop" else "time_limit" if status == "expired" else "rule_changed"
            self._stop_reception(reason)
            if changed:
                self._result = {}
                self._last_completed = None
                if self._reception_rule is not None:
                    self._end = reason
        self.rule, self._rule_status, self._rule_revision = rule, status, revision
        self._task_kind = kind
        self._task_expires_at = expires_at
        if self._pickup_warmup is not None and status == "ready" and kind == "pickup":
            warmup, self._pickup_warmup = self._pickup_warmup, None
            try:
                Thread(target=warmup, name="delivery-pickup-warmup", daemon=True).start()
            except RuntimeError:
                pass
        if command == "start":
            try:
                self._start_reception()
            except Rejected:
                pass

    def _complete(self, job, failed, avc_error=None):
        self._panel_until = 0.0
        self._stop_reception("stream_error" if failed else "paused")
        self._close_clip()
        if self._feed is not None:
            self._feed.close()
            self._feed = None
        super()._complete(job, failed, avc_error)

    @staticmethod
    def _session_result(session):
        try:
            status = session.status()
        except Exception:
            return {"errors": {"session": "status_failed"}}
        return {key: status[key] for key in (
            "visits", "observations", "audio_units", "playback_frames", "listen_succeeded",
            "microphone", "departed", "placement", "active", "model_connected", "model_ever_connected",
            "progress", "progress_age_ms", "errors", "end", "pickup_stage", "pickup_diagnostics",
            "pickup_startup_ms", "playback_diagnostics",
        ) if key in status}

    def _avc_frames(self, stop):
        with self.lock:
            if stop.is_set():
                return
            feed = self._feed
        self._stream(stop, lambda unit: self._publish_avc(stop, unit), agent_camera=feed,
                     width=self.width, height=self.height, fps=self.fps,
                     bitrate=self.bitrate, gop=self.fps, prefetch=True)
        if not stop.is_set():
            raise RuntimeError("AVC worker stopped")

    def _publish_avc(self, stop, unit):
        super()._publish_avc(stop, unit)
        if self._preview_live_at is None and self.camera == "live" and not stop.is_set():
            self._preview_live_at = monotonic()
        clip = self._clip
        if clip is not None and not stop.is_set():
            try:
                clip.offer(unit)
            except Exception:
                self._push_error = True

    def _run_reception(self, feed, rule_key, stop, deadline, push, expires_at, grant, video_preroll_ready):
        session = None
        error = None
        try:
            with self.lock:
                authorized = not stop.is_set() and rule_key == (self.rule, self._rule_revision)
            duration = None if deadline is None else deadline - monotonic()
            if authorized and (duration is None or duration > 0):
                factory = self._session_factory
                if factory is None:
                    from core.delivery_session import DeliverySession

                    factory = DeliverySession
                callbacks = {"on_dialogue": push.start, "on_confirmed": push.confirm} if push is not None else {}
                on_audio = getattr(push, "on_audio", None)
                if on_audio is not None:
                    callbacks["on_audio"] = on_audio
                on_batch = getattr(push, "flush_batch", None)
                if on_batch is not None and grant is not None:
                    callbacks["on_batch"] = on_batch
                options = {"expires_at": expires_at} if duration is None else {}
                if grant is not None:
                    options["pickup_grant"] = grant
                    if callable(video_preroll_ready):
                        options["video_preroll_ready"] = video_preroll_ready
                session = factory(feed, rule=rule_key[0], realtime_factory=self._realtime_factory,
                                  hardware=self.hardware, duration=duration, stop=stop, **options, **callbacks)
                with ExitStack() as cleanup:
                    try:
                        if not stop.is_set():
                            cleanup.enter_context(session)
                        else:
                            cleanup.callback(session.close)
                    except Exception:
                        cleanup.callback(session.close)
                        raise
                    with self.lock:
                        self._session = session
                    timeout = None if deadline is None else max(0, deadline - monotonic())
                    if not stop.wait(timeout):
                        with self.lock:
                            self._stop_reception("time_limit")
        except Exception:
            error = "session_failed"
        finally:
            if grant is not None:
                grant.revoke()
            result = self._session_result(session) if session is not None else {}
            if error is not None:
                result.setdefault("errors", {})["session"] = error
            with self.lock:
                if self._end is None:
                    self._end = ("session_error" if error else result.get("end")
                                 or ("time_limit" if deadline is not None and monotonic() >= deadline
                                     else "session_ended"))
                if push is not None:
                    if self._end in ("completed", "pickup_alert"):
                        push.finish()
                    else:
                        push.cancel()
                if rule_key == (self.rule, self._rule_revision):
                    self._result = result
                self._session = self._reception_stop = self._deadline = None


class BotmuxInbox:
    """Expose the saved card rule to the console and confirm hardware transitions."""

    def __init__(self, *, key_file=DEFAULT_KEY_FILE, intent_model=None):
        self._key_file = key_file
        self._intent_model = intent_model

    def _interpret(self, system_prompt, data):
        if self._intent_model is None:
            from tools.delivery_intent import make_intent_model

            self._intent_model = make_intent_model(self._key_file)
        return self._intent_model(system_prompt, data)

    def open(self, cleanup, console):
        from core.permissions import OwnerBinding
        from tools.delivery_card_server import DeliveryCardServer
        from tools.delivery_card_transport import FeishuCardTransport
        from tools.delivery_cards import DeliveryCards
        from tools.delivery_inbox import _read_json
        from tools.delivery_runner import _read_token

        paired = _read_json(CARD_BINDING)
        binding = OwnerBinding(paired["open_id"], paired["chat_id"])
        app_id = paired["app_id"]
        owner_token = _read_token(OWNER_TOKEN)
        callback_token = _read_token(CALLBACK_TOKEN)
        transport = FeishuCardTransport(binding, app_id)
        CARD_STORE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._console = console
        self._cards = cleanup.enter_context(DeliveryCards(
            binding, app_id, callback_token, duty=self, store_path=CARD_STORE,
            intent_model=self._interpret,
        ))
        self._cards.set_card_updater(
            transport.update_card, notify=transport.send_duty_end, interval=0.5, timeout=45.0, settle_delay=3.0,
        )
        cleanup.enter_context(DeliveryCardServer(self._cards, transport, owner_token, callback_token, port=CARD_PORT))

    def snapshot(self):
        return self._cards.snapshot()

    def paired_owner(self, revision):
        return self._cards.paired_owner(revision)

    def pickup_grant(self, revision):
        return self._cards.pickup_grant(revision)

    def read_state(self, task):
        return self._console.reception_state(task)

    def read_outcome(self, task):
        return self._console.reception_outcome(task, include_run_id=True)

    def read_details(self, task):
        delivery = self._console.snapshot()["delivery"]
        if (delivery["rule"], delivery["rule_revision"]) == (task.text, task.version):
            return delivery
        return None

    def set_state(self, task, active):
        if active and self.read_state(task) is True:
            return True
        action = "reception" if active else "stop_reception"
        try:
            self._console.act(action, task=task)
        except Rejected as error:
            raise RuntimeError(error.message) from None
        limit = monotonic() + CARD_DUTY_TIMEOUT
        while True:
            current = self.read_state(task)
            if current is active:
                return current
            if active and current is False:
                raise RuntimeError("快递接待启动失败。")
            remaining = limit - monotonic()
            if remaining <= 0:
                return "starting" if active else "stopping"
            sleep(min(.04, remaining))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hardware", required=True, action="store_true")
    parser.add_argument("--live-map", required=True, action="store_true")
    parser.add_argument("--port", required=True, type=int, choices=(PORT,))
    parser.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    rules = parser.add_mutually_exclusive_group()
    rules.add_argument("--rule", default=DEFAULT_RULE)
    rules.add_argument("--feishu-inbox", action="store_true")
    rules.add_argument("--botmux-inbox", action="store_true")
    parser.add_argument("--push-video", action="store_true")
    args = parser.parse_args(argv)
    if not _valid_rule(args.rule):
        parser.error("--rule must contain 1–2000 characters")
    if args.push_video and not (args.feishu_inbox or args.botmux_inbox):
        parser.error("--push-video requires --feishu-inbox or --botmux-inbox")
    if sys.platform != "linux":
        parser.error("hardware requires the Linux board")

    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if args.botmux_inbox:
        os.umask(0o077)
    if args.push_video:
        logging.basicConfig(format="%(message)s")
        for name in ("native.video.delivery_clip", "core.delivery_push", "tools.feishu"):
            logging.getLogger(name).setLevel(logging.INFO)
    os.environ.clear()
    os.environ.update(PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", LANG="C.UTF-8")
    down = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: down.set())

    with ExitStack() as cleanup:
        source = None
        if args.feishu_inbox:
            from tools.delivery_inbox import DeliveryInbox
            from tools.delivery_intent import make_intent_model

            source = cleanup.enter_context(DeliveryInbox(intent_model=make_intent_model(args.key_file)))
        elif args.botmux_inbox:
            source = BotmuxInbox(key_file=args.key_file)
        console = DeliveryConsole(rule=args.rule, rule_source=source, push_video=args.push_video,
                                  realtime_factory=partial(_live_realtime, args.key_file),
                                  keep_inbox_open=args.botmux_inbox, until_event=args.botmux_inbox,
                                  pickup_warmup=_warm_pickup_dependencies if args.botmux_inbox else None)
        try:
            if args.botmux_inbox:
                try:
                    source.open(cleanup, console)
                except (OSError, ValueError, TypeError, KeyError, RuntimeError, SQLiteError):
                    print("Failed to open the BotMux delivery inbox.", file=sys.stderr)
                    return 1
            with Server(args.port, console) as server:
                while not console.maintain(shutdown=down.is_set()):
                    server.handle_request()
        except OSError:
            print("Failed to open the loopback delivery console.", file=sys.stderr)
            return 1
        finally:
            while not console.maintain(shutdown=True):
                sleep(.05)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
