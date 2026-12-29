"""Unit tests for the generic core.realtime_session duty engine and DeliverySession integration."""

from collections import deque
from queue import Empty, Queue
import json
from threading import Event
import time
import unittest
from unittest.mock import patch

from core.delivery_push import DeliveryPush
from core.delivery_session import DeliverySession
from core.models import MAPError
from core.permissions import OwnerBinding
from core.realtime_session import (
    RealtimeDutySession,
    SimpleDutyScenario,
    _FRAMES_PER_UNIT,
)
from native.audio import FRAME_BYTES, AudioFrame
from native.camera.agent import AgentCamera


class _FakeFrame:
    def __init__(self, seq, at, data, session):
        self.seq = seq
        self.at = at
        self._data = data
        self.session = session

    def jpeg(self):
        return self._data


class _FakeCamera(AgentCamera):
    def __init__(self, clock):
        self._clock = clock
        self._running = False
        self._seq = 0
        self._session = object()

    @property
    def error(self):
        return None

    @property
    def running(self):
        return self._running

    def start(self):
        self._running = True

    def pause(self):
        self._running = False

    def latest(self):
        if not self._running:
            return None
        self._seq += 1
        return _FakeFrame(seq=self._seq, at=self._clock(), data=b"\xff\xd8\xff\xd9", session=self._session)

    def current(self, frame):
        return frame is not None and frame.session is self._session


class _FakeSpeaker:
    def __init__(self, *, hardware=False, busy_path=None, reference_active=False):
        self.played_frames = 0
        self.error = None
        self.offered = []
        self.interrupted = 0
        self._ref = b"\x01\x00" * (FRAME_BYTES // 2) if reference_active else bytes(FRAME_BYTES)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def offer(self, pcm48):
        self.offered.append(pcm48)
        self.played_frames += max(1, len(pcm48) // FRAME_BYTES)
        return True

    def reference(self, at):
        return self._ref

    def interrupt(self):
        self.interrupted += 1


class _FakeMicSub:
    def __init__(self, clock, on_record=None, pcm_byte=b"\x02"):
        self._clock = clock
        self._on_record = on_record
        self._seq = 0
        self._pcm = pcm_byte * FRAME_BYTES

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def take(self, timeout=0):
        self._seq += 1
        at = self._clock()
        if self._on_record is not None:
            self._on_record(at, self._pcm)
        return AudioFrame(seq=self._seq, at=at, pcm=self._pcm)


class _FakeRealtimeClient:
    def __init__(self, *, events=None, fail_after_units=None):
        self.sent_units = []
        self.tool_results = []
        self._events = Queue()
        for ev in (events or []):
            self._events.put(ev)
        self._fail_after = fail_after_units
        self._unit_seq = 0
        self.tool_error_count = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def send_unit(self, audio, jpeg):
        self._unit_seq += 1
        ident = f"u-{self._unit_seq}"
        self.sent_units.append((ident, audio, jpeg))
        self._events.put({"type": "response.unit.started", "input_id": ident, "unit_index": self._unit_seq})
        self._events.put({"type": "response.unit.committed", "input_id": ident, "unit_index": self._unit_seq})
        if self._fail_after is not None and self._unit_seq >= self._fail_after:
            raise MAPError("omni_transport", "transient drop")
        return ident

    def send_tool_result(self, call_id, output):
        self.tool_results.append((call_id, json.loads(output)))

    def push_event(self, event):
        self._events.put(event)

    def recv(self, timeout=0.025):
        try:
            return self._events.get(timeout=min(timeout, 0.005))
        except Empty:
            return None


class _FakeGrant:
    requires_code = True

    def __init__(self, suffix="9876", code="1357"):
        self._suffix = suffix
        self._code = code
        self.available = True
        self.revoked = False

    def get_code(self, candidate):
        if self.available and str(candidate) == self._suffix:
            return self._code
        return None

    def verify(self, candidate):
        return self.get_code(candidate)

    def revoke(self):
        self.available = False
        self.revoked = True


class TestRealtimeDutyEngine(unittest.TestCase):
    def _patch_mic(self, clock, recorded):
        def start(mic):
            mic._running = True

        def pause(mic):
            mic._running = False

        def subscribe(mic):
            return _FakeMicSub(clock, on_record=mic._recorder)

        return (
            patch("core.realtime_session._RawRecordMicrophone.start", start),
            patch("core.realtime_session._RawRecordMicrophone.pause", pause),
            patch("core.realtime_session._RawRecordMicrophone.subscribe", subscribe),
            patch("core.realtime_session._RawRecordMicrophone.running", property(lambda m: getattr(m, "_running", False)), create=True),
            patch("core.realtime_session._RawRecordMicrophone.close", lambda m: None),
            patch("core.realtime_session.echo.AVAILABLE", False),
        )

    def test_simple_duty_scenario_dispatches_custom_tools_and_completes(self):
        t = [100.0]
        def clock():
            t[0] += 0.01
            return t[0]

        camera = _FakeCamera(clock)
        clients = []
        custom_log = []
        marks = []

        def on_check(ctx, args):
            custom_log.append(("check", args))
            return {"ok": True, "rain": True}

        def on_done(ctx, args):
            custom_log.append(("done", args))
            ctx.complete(placement="reminded")
            return {"accepted": True}

        scenario = SimpleDutyScenario(
            prompt="你是门口自定义助手。",
            tools=(
                {"type": "function", "function": {"name": "check_info", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "finish_duty", "parameters": {"type": "object"}}},
            ),
            tool_handlers={"check_info": on_check, "finish_duty": on_done},
            task_name="custom-doorway",
            clip_batch_seconds=None,
            reconnect=False,
        )
        scenario.clip_preroll_seconds = 0.0
        scenario.confirmed_tail_seconds = 0.1

        def factory(*, instructions, tools, stop):
            self.assertIn("你是门口自定义助手。", instructions)
            self.assertIn("提醒我带伞", instructions)
            self.assertEqual(len(tools), 2)
            client = _FakeRealtimeClient()
            clients.append(client)
            return client

        recorded = []
        patches = self._patch_mic(clock, recorded)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            with RealtimeDutySession(
                camera,
                rule="出门时提醒我带伞",
                scenario=scenario,
                realtime_factory=factory,
                hardware=False,
                duration=None,
                expires_at=time.time() + 600,
                clock=clock,
                speaker_factory=lambda **kw: _FakeSpeaker(),
                on_dialogue=lambda at: marks.append(("dialogue", at)),
                on_confirmed=lambda at: marks.append(("confirmed", at)),
            ) as session:
                for _ in range(100):
                    if clients and len(clients[0].sent_units) >= 1:
                        break
                    time.sleep(0.01)
                clients[0].push_event({"type": "response.spoken.delta", "unit_index": 1, "pcm48": b"\x05\x00" * 100})
                clients[0].push_event({
                    "type": "response.tool_call.done",
                    "tool_call_id": "call-1",
                    "unit_index": 1,
                    "call": {"name": "check_info", "arguments": {"city": "Beijing"}},
                })
                clients[0].push_event({
                    "type": "response.tool_call.done",
                    "tool_call_id": "call-2",
                    "unit_index": 1,
                    "call": {"name": "finish_duty", "arguments": {}},
                })
                for _ in range(200):
                    if session.status()["end"] is not None:
                        break
                    time.sleep(0.01)
                status = session.status()

        self.assertEqual(status["end"], "completed")
        self.assertEqual(status["placement"], "reminded")
        self.assertEqual(status["visits"], 1)
        self.assertEqual(custom_log, [("check", {"city": "Beijing"}), ("done", {})])
        self.assertEqual(clients[0].tool_results, [("call-1", {"ok": True, "rain": True}), ("call-2", {"accepted": True})])
        self.assertEqual([m[0] for m in marks], ["dialogue", "confirmed"])

    def test_auto_batch_flush_and_manual_segment_and_uplink_mute(self):
        t = [100.0]
        def clock():
            return t[0]

        camera = _FakeCamera(clock)
        clients = []
        batches = []
        recorded_audio = []

        def on_save_visit(ctx, args):
            ok = ctx.flush_segment(ctx.clip_cursor, ctx.clock())
            return {"saved": ok}

        scenario = SimpleDutyScenario(
            prompt="通用访客值守",
            tool_handlers={"save_visit": on_save_visit},
            clip_batch_seconds=120.0,
            mute_uplink_during_playback=True,
            reconnect=False,
        )
        scenario.clip_preroll_seconds = 5.0
        scenario.confirmed_tail_seconds = 0.1

        def factory(*, instructions, tools, stop):
            client = _FakeRealtimeClient()
            clients.append(client)
            return client

        patches = self._patch_mic(clock, recorded_audio)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            with RealtimeDutySession(
                camera,
                rule="午休静音接待",
                scenario=scenario,
                realtime_factory=factory,
                hardware=False,
                duration=None,
                expires_at=time.time() + 600,
                clock=clock,
                speaker_factory=lambda **kw: _FakeSpeaker(reference_active=True),
                on_audio=lambda at, raw: recorded_audio.append((at, raw)),
                on_batch=lambda s, e: (batches.append((s, e)), True)[1],
                video_preroll_ready=lambda: True,
            ) as session:
                for _ in range(100):
                    if clients and len(clients[0].sent_units) >= 1:
                        break
                    t[0] += 0.05
                    time.sleep(0.01)
                # Verify playback-time uplink muting zeroed cloud audio while raw mic kept signal
                self.assertEqual(clients[0].sent_units[0][1].strip(b"\0"), b"")
                self.assertTrue(any(raw.strip(b"\0") for _, raw in recorded_audio))

                # Trigger first spoken audio -> sets clip_cursor = at - 5.0
                clients[0].push_event({"type": "response.spoken.delta", "unit_index": 1, "pcm48": b"\x04\x00" * 50})
                for _ in range(100):
                    if session.status()["visits"] >= 1:
                        break
                    time.sleep(0.01)
                # Advance clock past +120s so automatic batch flush fires on next unit
                t[0] += 125.0
                for _ in range(100):
                    if len(batches) >= 1:
                        break
                    time.sleep(0.01)
                self.assertEqual(len(batches), 1)
                self.assertAlmostEqual(batches[0][1] - batches[0][0], 120.0, places=3)

                # Advance +30s and trigger manual segment flush via tool (L3 per-visitor clip)
                t[0] += 30.0
                clients[0].push_event({
                    "type": "response.tool_call.done",
                    "tool_call_id": "seg-1",
                    "unit_index": 1,
                    "call": {"name": "save_visit", "arguments": {}},
                })
                for _ in range(100):
                    if len(batches) >= 2:
                        break
                    time.sleep(0.01)
                self.assertEqual(len(batches), 2)
                self.assertAlmostEqual(batches[1][0], batches[0][1], places=3)

    def test_transient_reconnect_preserves_session(self):
        t = [100.0]
        def clock():
            t[0] += 0.05
            return t[0]

        camera = _FakeCamera(clock)
        attempts = [0]
        reconnected_flags = []

        scenario = SimpleDutyScenario(
            prompt="断线重连测试",
            reconnect=True,
            on_connect=lambda session, reconnected=False: reconnected_flags.append(reconnected),
        )
        scenario.clip_preroll_seconds = 0.0

        def factory(*, instructions, tools, stop):
            attempts[0] += 1
            return _FakeRealtimeClient(fail_after_units=1 if attempts[0] == 1 else None)

        patches = self._patch_mic(clock, [])
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
             patch("core.realtime_session.RealtimeDutySession._wait_retry", lambda self, delay: None):
            with RealtimeDutySession(
                camera,
                rule="保持在线",
                scenario=scenario,
                realtime_factory=factory,
                hardware=False,
                duration=None,
                expires_at=time.time() + 600,
                clock=clock,
                speaker_factory=lambda **kw: _FakeSpeaker(),
            ) as session:
                for _ in range(200):
                    if attempts[0] >= 2 and len(reconnected_flags) >= 2:
                        break
                    time.sleep(0.01)
                status = session.status()

        self.assertGreaterEqual(attempts[0], 2)
        self.assertEqual(reconnected_flags[:2], [False, True])
        self.assertEqual(status["errors"].get("model"), "omni_transport")

    def test_pickup_delivery_session_on_generic_base(self):
        t = [100.0]
        def clock():
            t[0] += 0.01
            return t[0]

        camera = _FakeCamera(clock)
        clients = []
        grant = _FakeGrant(suffix="9876", code="1357")

        class PickupClient(_FakeRealtimeClient):
            def send_unit(self, audio, jpeg):
                ident = super().send_unit(audio, jpeg)
                calls = {
                    1: ("c0", "complete_pickup", {}),
                    2: ("c1", "get_pickup_code", {"phone_suffix": "0000"}),
                    3: ("c2", "get_pickup_code", {"phone_suffix": "9876"}),
                    # Unit 4 is already in flight when the code is released.
                    5: ("c3", "complete_pickup", {}),
                }
                if self._unit_seq in calls:
                    call_id, name, args = calls[self._unit_seq]
                    self.push_event({
                        "type": "response.tool_call.done", "tool_call_id": call_id,
                        "unit_index": self._unit_seq, "call": {"name": name, "arguments": args},
                    })
                return ident

        def factory(*, instructions, tools, stop):
            self.assertEqual({tool["function"]["name"] for tool in tools}, {"get_pickup_code", "complete_pickup"})
            client = PickupClient()
            clients.append(client)
            return client

        patches = self._patch_mic(clock, [])
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
             patch("core.delivery_session._CLIP_PREROLL", 0.0), \
             patch("core.delivery_session._CONFIRMED_TAIL", 0.1):
            with DeliverySession(
                camera,
                rule="请快递员从门口置物凳取走包裹",
                realtime_factory=factory,
                hardware=False,
                duration=None,
                expires_at=time.time() + 600,
                clock=clock,
                speaker_factory=lambda **kw: _FakeSpeaker(),
                pickup_grant=grant,
                video_preroll_ready=lambda: True,
            ) as session:
                for _ in range(200):
                    if session.status()["end"] is not None:
                        break
                    time.sleep(0.01)
                status = session.status()

        self.assertEqual(status["end"], "completed")
        self.assertEqual(status["pickup_stage"], "taken")
        self.assertEqual(status["placement"], "taken")
        self.assertTrue(grant.revoked)
        self.assertEqual(clients[0].tool_results, [
            ("c0", {"accepted": False}),
            ("c1", {"ok": False}),
            ("c2", {"ok": True, "pickup_code": "1357"}),
            ("c3", {"accepted": True}),
        ])

    def test_delivery_push_custom_summary_override(self):
        class _DummySource:
            def snapshot(self):
                return {"revision": 1, "rule": "门口值守"}
            def paired_owner(self, rev):
                return (OwnerBinding("ou_test1234567890", "oc_test1234567890"), "cli_test1234567890")

        p_str = DeliveryPush(_DummySource(), 1, object(), summary="门口访客录像")
        self.assertIn("第 1 段", p_str._summary_text("batch", 1, 1))
        self.assertIn("完结片段", p_str._summary_text("final", 2, 2))
        self.assertEqual(p_str._summary_text("final", 1, 1), "门口访客录像")

        p_fn = DeliveryPush(_DummySource(), 1, object(), summary=lambda k, n, tot: f"{k}:{n}/{tot}")
        self.assertEqual(p_fn._summary_text("batch", 1, 2), "batch:1/2")

    def test_completion_waits_for_goodbye_playback_without_interrupting(self):
        t = [100.0]
        def clock():
            return t[0]

        camera = _FakeCamera(clock)
        clients = []
        speaker = _FakeSpeaker()
        speaker.is_playing = True
        completed_at = []

        def on_done(ctx, args):
            ctx.complete()
            completed_at.append(ctx.clock())
            return {"accepted": True}

        scenario = SimpleDutyScenario(
            prompt="告别防截断测试",
            tool_handlers={"done": on_done},
            reconnect=False,
        )
        scenario.clip_preroll_seconds = 0.0
        scenario.confirmed_tail_seconds = 0.2

        def factory(*, instructions, tools, stop):
            c = _FakeRealtimeClient()
            clients.append(c)
            return c

        patches = self._patch_mic(clock, [])
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            with RealtimeDutySession(
                camera,
                rule="测试告别播完",
                scenario=scenario,
                realtime_factory=factory,
                hardware=False,
                duration=None,
                expires_at=time.time() + 600,
                clock=clock,
                speaker_factory=lambda **kw: speaker,
            ) as session:
                for _ in range(100):
                    if clients and len(clients[0].sent_units) >= 1:
                        break
                    t[0] += 0.05
                    time.sleep(0.01)
                clients[0].push_event({
                    "type": "response.tool_call.done", "tool_call_id": "done-1", "unit_index": 1,
                    "call": {"name": "done", "arguments": {}},
                })
                for _ in range(100):
                    if completed_at:
                        break
                    time.sleep(0.01)
                self.assertTrue(completed_at)
                clients[0].push_event({"type": "response.spoken.end", "reason": "turn_eos", "unit_index": 1})
                # A final PCM delta can follow the text boundary for the same unit.
                clients[0].push_event({"type": "response.spoken.delta", "unit_index": 1, "pcm48": bytes(FRAME_BYTES)})
                for _ in range(100):
                    if speaker.offered:
                        break
                    time.sleep(.01)
                self.assertEqual(speaker.offered, [bytes(FRAME_BYTES)])
                # Past both the tail and late-audio grace, playback still blocks completion.
                t[0] += 2.0
                time.sleep(0.05)
                self.assertIsNone(session.status()["end"])
                # Finish goodbye playback -> session finishes cleanly without interrupt()
                speaker.is_playing = False
                for _ in range(100):
                    if session.status()["end"] is not None:
                        break
                    time.sleep(0.01)
                status = session.status()

        self.assertEqual(status["end"], "completed")
        self.assertEqual(speaker.interrupted, 0)


if __name__ == "__main__":
    unittest.main()
