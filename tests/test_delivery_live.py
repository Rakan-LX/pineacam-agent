"""Offline acceptance of the supervised delivery window and semantic-v5 media flow."""

import base64
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
from queue import Empty, Queue
import struct
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from core.delivery_push import DeliveryPush
from core.delivery_session import DeliverySession, _MediaLoop
from core.models import MAPError
from core.permissions import OwnerBinding
from native.audio import FRAME_BYTES, FRAME_SAMPLES
from native.audio.realtime import RealtimeSpeaker
from native.camera.agent import AgentCamera
from native.camera.jpeg import encode
from native.video.maix_avc import AccessUnit, JpegFrame
from tests.live_avc import CONTENT_TYPE, KEYFRAME, PACKET_HEADER
from tests.live_console import HEARTBEAT_SECONDS
from tests.live_delivery import DURATION, PORT, DeliveryConsole, Server
from tools.omni import OMNI_URL, OmniSession


RULE = "今天请让快递员把蓝色纸箱放到门口桌上，离场后核实。"
UPDATED_RULE = "今天请把快递放在门旁置物凳，放好后核实位置。"
SPOKEN = "synthetic-speech-content-9504"
MODEL_PRIVATE = "synthetic-model-private-4061"
SAMPLES = struct.pack("<ii", 0x08000000, 0) * FRAME_SAMPLES
LATE_AUDIO = base64.b64encode(struct.pack("<f", .25) * 480).decode()
AVC = b"\x00\x00\x01\x67\x64\x00\x28\x80\x00\x00\x01\x68\xee\x80\x00\x00\x01\x65\x88"
PROOF = {"target_visible": True, "item_matches_task": True, "comparison_visible": True}


class ScriptedSocket:
    def __init__(self):
        self.incoming = Queue()
        self.sent = Queue()
        self.closed = Event()
        self.requests = []

    @contextmanager
    def connect(self, url, *, headers, timeout):
        self.requests.append((url, headers, timeout))
        self.event("session.queue_done")
        try:
            yield self
        finally:
            self.closed.set()

    def send(self, raw):
        message = json.loads(raw)
        self.sent.put(message)
        if message["type"] == "session.init":
            self.event("session.created")

    def recv(self, *, timeout):
        try:
            item = self.incoming.get(timeout=timeout)
        except Empty:
            raise TimeoutError from None
        if isinstance(item, Event):
            item.set()
            raise TimeoutError
        return item

    def close(self):
        self.closed.set()

    def event(self, kind, **fields):
        self.incoming.put(json.dumps({"type": kind, **fields}))

    def report(self, unit_index, call_id, event, **arguments):
        self.event(
            "response.tool_call.done", unit_index=unit_index, tool_call_id=call_id,
            call={"name": "report_delivery", "arguments": json.dumps({"event": event, **arguments})},
        )


class BlockedSocket(ScriptedSocket):
    def __init__(self):
        super().__init__()
        self.blocked = Event()
        self.aborted = Event()
        self.release = Event()

    def send(self, raw):
        if json.loads(raw)["type"] == "session.init":
            super().send(raw)
            return
        self.blocked.set()
        self.release.wait(5)
        raise OSError("synthetic write interrupted")

    def abort(self):
        self.aborted.set()
        self.release.set()


class TestDeliveryLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pictures = [encode(bytes((shade, 48, 64)) * (640 * 360), 640, 360)
                        for shade in range(8, 96, 8)]

    def test_rejected_omni_tool_is_counted_without_returning_the_error_payload(self):
        wire = ScriptedSocket()
        with OmniSession(ws_connect=wire.connect, timeout=2).connect(instructions="模拟现场") as session:
            self.assertEqual(session.tool_error_count, 0)
            wire.event("response.tool_call.done", error={"message": MODEL_PRIVATE})
            self.assertIsNone(session.recv(timeout=.2))
            self.assertEqual(session.tool_error_count, 1)
            wire.event("response.think.delta", text=MODEL_PRIVATE)
            self.assertIsNone(session.recv(timeout=.2))
            self.assertEqual(session.tool_error_count, 1)

    def eventually(self, predicate, timeout=3):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            result = predicate()
            if result:
                return result
            sleep(.01)
        self.fail("Condition did not become true before the test deadline")

    def expect_message(self, wire, kind):
        try:
            result = wire.sent.get(timeout=3)
        except Empty:
            self.fail(f"No {kind} sent by the realtime client")
        self.assertEqual(result["type"], kind)
        return result

    def exercise_visitor(self, *, complete_evidence):
        wire = ScriptedSocket()
        stop = Event()
        factory = OmniSession(ws_connect=wire.connect, timeout=2).connect
        elapsed = 0

        def clock():
            return monotonic() + elapsed

        camera = AgentCamera(clock=clock)
        self.addCleanup(camera.close)
        with camera.subscription() as publish, DeliverySession(
            camera, rule=RULE, realtime_factory=factory, hardware=False, stop=stop, clock=clock,
        ) as session:
            init = self.expect_message(wire, "session.init")["payload"]
            self.assertEqual(wire.requests, [(OMNI_URL, {}, 2)])
            self.assertEqual(init["protocol_version"], "5")
            self.assertIn(RULE, init["system"]["segments"][0]["text"])
            self.assertEqual([tool["function"]["name"] for tool in init["system"]["tools"]],
                             ["report_delivery"])
            schema = init["system"]["tools"][0]["function"]["parameters"]["properties"]
            self.assertIn("placement_update", schema["event"]["enum"])
            self.assertCountEqual(schema["progress"]["enum"], ("at_target", "elsewhere", "moving", "unclear"))
            self.eventually(lambda: session.status()["microphone"])
            self.assertIsNone(session.status()["progress"])
            self.assertIsNone(session.status()["progress_age_ms"])

            def publish_picture(number):
                previous = camera.latest()
                if previous is not None:
                    self.eventually(lambda: clock() > previous.at)
                publish(JpegFrame(clock(), number, 640, 360, self.pictures[number - 1]))
                self.assertIsNot(camera.latest(), previous)

            # The observer discards the first enrolment frame. Wait until the
            # media loop has sampled the slot before supplying input audio.
            publish_picture(1)
            for _ in range(2):
                polled = Event()
                wire.incoming.put(polled)
                self.assertTrue(polled.wait(3))

            last_at = 0

            def start_unit(number):
                nonlocal last_at
                publish_picture(number)
                for _ in range(50):
                    last_at = max(clock(), last_at + .000001)
                    session._microphone.publish(SAMPLES, at=last_at)
                payload = self.expect_message(wire, "input.append")["input"]
                input_id = payload["input_id"]
                self.assertEqual(payload["sample_rate"], 16000)
                self.assertEqual([base64.b64decode(frame) for frame in payload["video_frames"]],
                                 [self.pictures[number - 1]])
                audio = base64.b64decode(payload["audio_base64"])
                self.assertEqual(len(audio), 16000 * 4)
                if number == 2:
                    self.assertGreater(struct.unpack_from("<f", audio, 8000)[0], 0)
                wire.event("response.unit.started", input_id=input_id, unit_index=number)
                return input_id

            def commit_unit(number, input_id):
                wire.event("response.unit.committed", input_id=input_id, unit_index=number)
                self.eventually(lambda: session.status()["observations"] == number - 1)

            def expect_report(call_id, accepted):
                result = self.expect_message(wire, "input.tool_result")
                self.assertEqual(result["tool_call_id"], call_id)
                self.assertEqual(json.loads(result["content"]), {"accepted": accepted})

            def progress(number, requested, expected, **evidence):
                call_id = f"progress-{number}-{requested}"
                wire.report(number, call_id, "placement_update", progress=requested, **evidence)
                expect_report(call_id, True)
                captured = camera.latest().at
                lower_age = round((clock() - captured) * 1000)
                state = session.status()
                self.assertEqual(state["progress"], expected)
                self.assertGreaterEqual(state["progress_age_ms"], lower_age)
                self.assertLessEqual(state["progress_age_ms"], round((clock() - captured) * 1000))
                self.assertTrue(state["active"])
                self.assertFalse(state["departed"])
                self.assertIsNone(state["placement"])
                self.assertFalse(stop.is_set())

            input_id = start_unit(2)
            wire.report(99, "unknown-unit", "arrived")
            expect_report("unknown-unit", False)
            wire.report(2, "heard-before-arrival", "heard")
            expect_report("heard-before-arrival", False)
            wire.report(2, "progress-before-arrival", "placement_update", progress="moving")
            expect_report("progress-before-arrival", False)
            wire.report(2, "arrived-1", "arrived")
            expect_report("arrived-1", True)
            if not complete_evidence:
                progress(2, "at_target", "unclear", **PROOF)
            wire.report(2, "departed-same-frame", "departed", placement="confirmed",
                        target_visible=True, item_matches_task=True, comparison_visible=True)
            expect_report("departed-same-frame", False)
            self.assertEqual(session.status()["observations"], 0)
            wire.event("response.spoken.delta", unit_index=2, steps=[{"kind": "text", "text": SPOKEN}])
            wire.event("response.spoken.end", unit_index=2, reason="turn_eos", full_text=SPOKEN)
            commit_unit(2, input_id)
            self.assertEqual(session.status()["speak_succeeded"], 0)
            wire.event("response.spoken.delta", unit_index=2, audio=LATE_AUDIO, sample_rate=24000)
            self.eventually(lambda: session.status()["speak_succeeded"])

            input_id = start_unit(3)
            wire.event("response.non_spoken.delta", text=MODEL_PRIVATE)
            wire.event("response.tool_call.done", unit_index=3, tool_call_id="forbidden",
                       call={"name": "unlock_door", "arguments": {"input": MODEL_PRIVATE}})
            expect_report("forbidden", False)
            wire.report(3, "heard-1", "heard")
            expect_report("heard-1", True)
            wire.report(3, "duplicate", "heard")
            expect_report("duplicate", False)
            if not complete_evidence:
                elapsed += .375
                progress(3, "at_target", "at_target", **PROOF)
                self.assertGreaterEqual(session.status()["progress_age_ms"], 375)
            commit_unit(3, input_id)
            self.assertFalse(session.status()["departed"])

            final_unit = 4
            expected_heard = 1
            if not complete_evidence:
                input_id = start_unit(4)
                wire.report(4, "follow-up-question", "heard")
                expect_report("follow-up-question", True)
                expected_heard = 2
                played = session.status()["playback_frames"]
                wire.event("response.spoken.delta", unit_index=4, audio=LATE_AUDIO, sample_rate=24000)
                self.eventually(lambda: session.status()["playback_frames"] > played)
                progress(4, "moving", "moving")
                wire.report(3, "old-progress", "placement_update", progress="elsewhere", **PROOF)
                expect_report("old-progress", False)
                wire.report(4, "same-progress", "placement_update", progress="elsewhere", **PROOF)
                expect_report("same-progress", False)
                wire.report(4, "same-frame-departure", "departed", placement="confirmed", **PROOF)
                expect_report("same-frame-departure", False)
                self.assertEqual(session.status()["progress"], "moving")
                commit_unit(4, input_id)

                for number, missing in enumerate(PROOF, start=5):
                    input_id = start_unit(number)
                    evidence = {**PROOF, missing: False}
                    progress(number, "elsewhere", "unclear", **evidence)
                    commit_unit(number, input_id)
                input_id = start_unit(8)
                progress(8, "elsewhere", "elsewhere", **PROOF)
                commit_unit(8, input_id)
                input_id = start_unit(9)
                progress(9, "at_target", "at_target", **PROOF)
                commit_unit(9, input_id)

                input_id = start_unit(10)
                elapsed += 5.01
                wire.report(10, "stale-departure", "departed", placement="confirmed", **PROOF)
                expect_report("stale-departure", False)
                self.assertEqual(session.status()["progress"], "at_target")
                self.assertFalse(session.status()["departed"])
                self.assertIsNone(session.status()["placement"])
                commit_unit(10, input_id)
                final_unit = 11

            start_unit(final_unit)
            wire.report(final_unit, "left-1", "departed", placement="confirmed", target_visible=True,
                        item_matches_task=True, comparison_visible=complete_evidence)
            expect_report("left-1", True)
            self.eventually(stop.is_set)
        status = session.status()
        self.assertTrue(wire.closed.is_set())
        self.assertTrue(status["closed"])
        self.assertFalse(status["active"] or status["camera"] or status["microphone"])
        self.assertIsNone(camera.latest())
        self.assertEqual(status["end"], "completed")
        self.assertEqual((status["visits"], status["listen_succeeded"], status["speak_succeeded"]),
                         (1, expected_heard, 1))
        self.assertTrue(status["departed"])
        self.assertEqual(status["placement"], "confirmed" if complete_evidence else "unconfirmed")
        serialized = json.dumps(status)
        for private in (SPOKEN, MODEL_PRIVATE, RULE, LATE_AUDIO):
            self.assertNotIn(private, serialized)

    def test_arrival_report_can_precede_commit_and_spoken_audio_can_follow_it(self):
        self.exercise_visitor(complete_evidence=True)

    def test_temporary_progress_can_change_and_cannot_confirm_departure(self):
        self.exercise_visitor(complete_evidence=False)

    def test_late_arrival_plays_its_buffered_greeting_and_ignores_stale_evidence(self):
        now = [100.0]
        status = {}
        owner = Mock()
        owner._clock.side_effect = lambda: now[0]
        owner._allows.return_value = True
        owner._camera.current.return_value = True
        owner._set.side_effect = status.update
        owner._get.side_effect = status.get
        speaker = Mock()
        speaker.offer.return_value = True
        client = Mock()
        loop = _MediaLoop(owner, client, microphone=None, speaker=speaker, processor=None)

        def start_unit(index):
            now[0] += .01
            frame = SimpleNamespace(seq=index, at=now[0])
            loop.pending = str(index), frame, index
            loop._receive({"type": "response.unit.started", "input_id": str(index), "unit_index": index})

        def buffered_audio_and_commit(index, audio):
            loop._receive({"type": "response.spoken.delta", "unit_index": index, "pcm48": audio})
            loop._receive({"type": "response.unit.committed", "input_id": str(index), "unit_index": index})

        def report(index, call_id, event, **arguments):
            loop._receive({"type": "response.tool_call.done", "unit_index": index,
                           "tool_call_id": call_id,
                           "call": {"name": "report_delivery", "arguments": {"event": event, **arguments}}})

        greeting = struct.pack("<h", 200) * FRAME_SAMPLES
        start_unit(1)
        buffered_audio_and_commit(1, struct.pack("<h", -100) * FRAME_SAMPLES)
        start_unit(2)
        buffered_audio_and_commit(2, greeting)
        start_unit(3)
        speaker.offer.assert_not_called()
        report(2, "arrive-after-next-unit", "arrived")
        client.send_tool_result.assert_called_once_with("arrive-after-next-unit", '{"accepted": true}')
        speaker.offer.assert_called_once_with(greeting)
        self.assertEqual(status["visits"], 1)

        now[0] += 5.01
        report(3, "stale-placement", "departed", placement="confirmed", target_visible=True,
               item_matches_task=True, comparison_visible=True)
        client.send_tool_result.assert_called_with("stale-placement", '{"accepted": false}')
        self.assertIsNone(status.get("placement"))
        owner._finish.assert_not_called()

    def test_session_cancels_at_owner_local_midnight(self):
        wire = ScriptedSocket()
        clock = [monotonic()]
        wall = datetime(2026, 12, 23, 23, 59, 58, tzinfo=timezone.utc).timestamp()
        camera = AgentCamera()
        self.addCleanup(camera.close)
        with DeliverySession(
            camera, rule=RULE, realtime_factory=OmniSession(ws_connect=wire.connect).connect,
            hardware=False, clock=lambda: clock[0], wall_clock=lambda: wall, owner_timezone=timezone.utc,
        ) as session:
            self.eventually(lambda: session.status()["active"])
            clock[0] += 2.01
            self.eventually(lambda: session.status()["end"] == "time_limit")
        self.assertTrue(wire.closed.is_set())
        self.assertTrue(session.status()["expired"])
        self.assertFalse(session.status()["microphone"])

    def test_remote_error_releases_media_and_exposes_only_fixed_error_code(self):
        wire = ScriptedSocket()
        camera = AgentCamera()
        self.addCleanup(camera.close)
        with DeliverySession(
            camera, rule=RULE, realtime_factory=OmniSession(ws_connect=wire.connect).connect, hardware=False,
        ) as session:
            self.eventually(lambda: session.status()["microphone"])
            wire.event("error", message=MODEL_PRIVATE)
            self.eventually(lambda: session.status()["end"] == "session_error")
        status = session.status()
        self.assertEqual(status["errors"]["model"], "omni_rejected")
        self.assertNotIn(MODEL_PRIVATE, json.dumps(status))
        self.assertFalse(status["camera"] or status["microphone"])
        self.assertTrue(wire.closed.is_set())

    def test_blocked_model_write_aborts_on_cancellation_and_timeout(self):
        for reason, timeout in (("cancelled", 2), ("timeout", .3)):
            with self.subTest(reason=reason):
                wire = BlockedSocket()
                stop = Event()
                outcome = Queue()

                def send_text():
                    try:
                        with OmniSession(ws_connect=wire.connect, timeout=timeout).connect(
                            instructions=RULE, stop=stop,
                        ) as session:
                            session.send_text("synthetic write")
                    except Exception as error:
                        outcome.put(error)
                    else:
                        outcome.put(None)

                thread = Thread(target=send_text, daemon=True)
                thread.start()
                try:
                    self.assertTrue(wire.blocked.wait(1.5))
                    if reason == "cancelled":
                        stop.set()
                    try:
                        result = outcome.get(timeout=1.5)
                    except Empty:
                        self.fail(f"Blocked send did not return after {reason}")
                    self.assertIsInstance(result, MAPError)
                    self.assertEqual(result.kind, reason)
                    self.assertTrue(wire.aborted.is_set() and wire.closed.is_set())
                finally:
                    wire.release.set()
                    thread.join(timeout=2)
                self.assertFalse(thread.is_alive())

    def test_synthetic_speaker_releases_and_can_interrupt_without_hardware(self):
        chunk = struct.pack("<h", 1000) * FRAME_SAMPLES
        speaker = RealtimeSpeaker(hardware=False)
        with speaker:
            self.assertFalse(speaker.offer(chunk + b"\xff"))
            self.assertTrue(speaker.offer(chunk * 4))
            self.eventually(lambda: speaker.played_frames)
            speaker.interrupt()
            self.assertEqual(speaker.reference(monotonic()), bytes(FRAME_BYTES))
            played = speaker.played_frames
            self.assertTrue(speaker.offer(chunk))
            self.eventually(lambda: speaker.played_frames > played)
            self.assertIsNone(speaker.error)
        self.assertFalse(speaker.offer(chunk))

    def test_speaker_accepts_consecutive_observed_packet_sizes_with_bounded_queue(self):
        speaker = RealtimeSpeaker(hardware=False)
        with speaker:
            # Keep the consumer from draining the queue while checking whether
            # it can hold the two consecutive chunks observed in the live protocol.
            with speaker._state:
                self.assertTrue(speaker.offer(struct.pack("<h", 1000) * 48_000))
                self.assertTrue(speaker.offer(struct.pack("<h", -1000) * 76_800))
                # Playback now has room for 500 20-ms frames, including these 130.
                self.assertFalse(speaker.offer(bytes(FRAME_BYTES * 370 + 2)))
            self.eventually(lambda: speaker.played_frames == 130, timeout=6)
            with speaker._state:
                self.assertTrue(speaker.offer(bytes(FRAME_BYTES * 500)))
                self.assertFalse(speaker.offer(bytes(2)))
                speaker.interrupt()
            self.assertIsNone(speaker.error)

    def test_console_keeps_one_avc_stream_across_reception_outcomes(self):
        self.assertEqual((DURATION, PORT), (180, 18764))
        wires = []
        streams = []
        sessions = []
        speakers = []
        wall = [datetime(2026, 12, 23, 12, tzinfo=timezone.utc).timestamp()]
        source = Mock()
        source.snapshot.return_value = {"rule": None, "revision": 0, "status": "waiting"}

        def fake_model(**options):
            wire = ScriptedSocket()
            wires.append(wire)
            return OmniSession(ws_connect=wire.connect).connect(**options)

        class TrackedSpeaker(RealtimeSpeaker):
            def __enter__(self):
                super().__enter__()
                speakers.append(self)
                return self

        class SessionWithPrivateFields(DeliverySession):
            def status(self):
                return {**super().status(), "transcript": SPOKEN, "secret": MODEL_PRIVATE, "media": LATE_AUDIO,
                        "progress_frame_at": 7654321, "progress_evidence": MODEL_PRIVATE}

        def session_factory(camera, **options):
            session = SessionWithPrivateFields(
                camera, **options, owner_timezone=timezone.utc, wall_clock=lambda: wall[0],
                speaker_factory=TrackedSpeaker,
            )
            sessions.append((camera, session))
            return session

        console = DeliveryConsole(hardware=False, stream=self.synthetic_preview(streams), realtime_factory=fake_model,
                                  rule_source=source, session_factory=session_factory)
        with self.serve_console(console) as port:
            self.exercise_console(console, port, wires, streams, sessions, speakers, wall, source)

    def synthetic_preview(self, streams):
        def stream(stop, publish, *, agent_camera, **options):
            ended = Event()
            streams.append((agent_camera, options, ended))
            try:
                with agent_camera.subscription() as publish_jpeg:
                    count = 0
                    while not stop.is_set():
                        count += 1
                        now = monotonic()
                        publish(AccessUnit(now, AVC, True, count, count, .001, now, 30, 30))
                        picture = self.pictures[count % len(self.pictures)]
                        publish_jpeg(JpegFrame(now, count, 640, 360, picture))
                        stop.wait(.02)
            finally:
                ended.set()

        return stream

    def test_owner_command_stops_pending_packaging_without_interrupting_preview_or_prior_playback(self):
        wires = []
        streams = []
        sessions = []
        pushes = []
        marks = []
        packaging = Event()
        released = Event()
        clip_closed = Event()
        runner = Mock(side_effect=AssertionError("cancelled package must not invoke Feishu"))
        source = Mock()

        def command(kind, command_id, *, revision=1, at=None):
            source.snapshot.return_value = {
                "rule": RULE, "revision": revision, "status": "ready", "command": kind,
                "command_id": command_id, "command_at": monotonic() if at is None else at,
            }
            source.paired_owner.side_effect = lambda version: (
                (OwnerBinding("ou_fixture_live", "oc_fixture_live"), "cli_fixture_live") if version == revision else None
            )

        class BlockedPackage:
            def write_parts(self, folder, stop):
                packaging.set()
                if not stop.wait(5):
                    raise TimeoutError("test did not cancel pending packaging")
                return []

            def close(self):
                released.set()

        class TrackedPreviewClip:
            def __init__(self):
                self.frames = 0

            def offer(self, _unit):
                self.frames += 1

            def duration_seconds(self):
                return self.frames / 30

            def mark_start(self, at):
                marks.append(("start", at))
                return True

            def mark_end(self, at, *, include_latest):
                marks.append(("confirm", at))
                return include_latest

            def ready(self):
                return True

            def extract(self):
                return BlockedPackage()

            def reset_marks(self):
                pass

            def close(self):
                clip_closed.set()

        def fake_model(**options):
            wire = ScriptedSocket()
            wires.append(wire)
            return OmniSession(ws_connect=wire.connect).connect(**options)

        def session_factory(camera, **options):
            session = DeliverySession(camera, **options)
            sessions.append(session)
            return session

        def push_factory(*args):
            push = DeliveryPush(*args, runner=runner)
            pushes.append(push)
            return push

        def status():
            return console.snapshot(heartbeat=True)

        old = monotonic() - 1
        command("start", 1, at=old)
        console = DeliveryConsole(
            hardware=False, stream=self.synthetic_preview(streams), rule_source=source, push_video=True,
            realtime_factory=fake_model, session_factory=session_factory, clip_factory=TrackedPreviewClip,
            push_factory=push_factory,
        )
        try:
            self.assertEqual(status()["camera"], "paused")
            console.act("start")
            self.eventually(lambda: status()["camera"] == "live")
            self.eventually(lambda: status()["delivery"]["push_buffered_seconds"] > 0)
            self.assertTrue(status()["delivery"]["push_video"])
            command("start", 2, at=old)
            self.assertEqual(status()["delivery"]["state"], "idle")
            self.assertEqual((wires, pushes, marks), ([], [], []))
            reader = console.open_avc()
            _, first = reader.read(.6)
            self.assertEqual(first[0], AVC)

            command("start", 3)
            self.eventually(lambda: status()["delivery"].get("microphone"))
            camera = streams[0][0]
            session, = sessions
            push, = pushes
            wire, = wires
            self.expect_message(wire, "session.init")
            self.eventually(camera.latest)
            for _ in range(2):
                polled = Event()
                wire.incoming.put(polled)
                self.assertTrue(polled.wait(3))

            last_audio_at = 0

            def model_unit(unit, event, **arguments):
                nonlocal last_audio_at
                previous = camera.latest().seq
                self.eventually(lambda: camera.latest().seq > previous)
                for _ in range(50):
                    last_audio_at = max(monotonic(), last_audio_at + .000001)
                    session._microphone.publish(SAMPLES, at=last_audio_at)
                input_id = self.expect_message(wire, "input.append")["input"]["input_id"]
                wire.event("response.unit.started", input_id=input_id, unit_index=unit)
                wire.report(unit, event, event, **arguments)
                report = self.expect_message(wire, "input.tool_result")
                self.assertEqual(json.loads(report["content"]), {"accepted": True})
                wire.event("response.unit.committed", input_id=input_id, unit_index=unit)
                self.eventually(lambda: session.status()["observations"] == unit)

            model_unit(1, "arrived")
            self.assertEqual(marks, [])
            wire.event("response.spoken.delta", unit_index=1, audio=LATE_AUDIO, sample_rate=24000)
            self.eventually(lambda: len(marks) == 1)
            self.assertEqual(marks[0][0], "start")
            self.assertEqual(status()["delivery"]["playback_diagnostics"]["chunks"], 1)
            model_unit(2, "placement_update", progress="at_target", **PROOF)
            self.assertTrue(packaging.wait(3))
            self.assertEqual([kind for kind, _ in marks], ["start", "confirm"])
            self.assertGreater(marks[1][1], marks[0][1])
            self.assertEqual(status()["delivery"]["push_status"], "preparing")

            played = status()["delivery"]["playback_frames"]
            model_unit(3, "heard")
            wire.event("response.spoken.delta", unit_index=3, audio=LATE_AUDIO, sample_rate=24000)
            self.eventually(lambda: status()["delivery"]["playback_frames"] > played)
            self.assertTrue(status()["delivery"]["active"])
            self.assertFalse(status()["delivery"]["departed"])
            self.assertTrue(status()["delivery"]["push_busy"])
            frame_id = status()["frame_id"]

            command("stop", 4, revision=2)
            self.eventually(lambda: status()["delivery"]["state"] == "idle" and not push.busy())
            self.assertEqual(status()["delivery"]["end"], "stopped")
            self.assertEqual(status()["delivery"]["rule"], RULE)
            self.assertEqual(push.status(), "cancelled")
            self.assertTrue(released.is_set() and wire.closed.is_set())
            self.eventually(lambda: status()["frame_id"] > frame_id)
            _, current = reader.read(.6)
            self.assertGreater(current[1], first[1])
            self.assertEqual(len(streams), 1)
            self.assertFalse(clip_closed.is_set())

            command("start", 5, revision=2)
            self.eventually(lambda: status()["delivery"].get("microphone"))
            self.assertEqual(len(wires), 2)
            console.act("stop_reception")
            self.eventually(lambda: status()["delivery"]["state"] == "idle")
            self.assertEqual(len(wires), 2)
            self.assertEqual(status()["camera"], "live")
            console.act("pause")
            self.eventually(lambda: status()["camera"] == "paused")
            self.assertTrue(clip_closed.is_set())
            self.assertTrue(reader.read(.1)[0])
            runner.assert_not_called()
        finally:
            self.eventually(lambda: console.maintain(shutdown=True))

    @contextmanager
    def serve_console(self, console):
        with Server(0, console) as server:
            port = server.server_address[1]
            server.authority = f"127.0.0.1:{port}"
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
            thread.start()
            try:
                yield port
            finally:
                try:
                    self.eventually(lambda: console.maintain(shutdown=True))
                finally:
                    server.shutdown()
                    thread.join(timeout=3)

    def exercise_console(self, console, port, wires, streams, sessions, speakers, wall, source):
        authority = f"127.0.0.1:{port}"
        allowed = {"Origin": f"http://{authority}", "Content-Type": "application/json", "X-Yingmen": "1"}

        def request(method, path, *, headers=None, body=None):
            connection = HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                connection.request(method, path, body=body, headers=headers or {})
                response = connection.getresponse()
                return response.status, response.headers, response.read()
            finally:
                connection.close()

        def post(action, headers=allowed, body=b"{}"):
            return request("POST", f"/api/{action}", headers=headers, body=body)[0]

        def status():
            code, headers, raw = request("GET", "/api/status")
            self.assertEqual(code, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            for private in (SPOKEN, MODEL_PRIVATE, LATE_AUDIO):
                self.assertNotIn(private.encode(), raw)
            self.assertNotIn(b"progress_frame_at", raw)
            self.assertNotIn(b"progress_evidence", raw)
            return json.loads(raw)

        def open_preview(cleanup):
            connection = HTTPConnection("127.0.0.1", port, timeout=3)
            cleanup.callback(connection.close)
            connection.request("GET", "/stream.avc")
            response = connection.getresponse()
            cleanup.callback(response.close)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], CONTENT_TYPE)
            return response

        def next_packet(response):
            after = round(monotonic() * 1_000_000)
            deadline = monotonic() + 3
            while monotonic() < deadline:
                header = response.read(PACKET_HEADER.size)
                self.assertEqual(len(header), PACKET_HEADER.size)
                size, timestamp, flags = PACKET_HEADER.unpack(header)
                self.assertEqual(size, len(AVC))
                self.assertEqual(response.read(size), AVC)
                self.assertTrue(flags & KEYFRAME)
                if timestamp > after:
                    return timestamp
            self.fail("The existing AVC connection did not publish a fresh frame")

        def set_rule(revision, rule=None, state="ready"):
            source.snapshot.return_value = {"rule": rule, "revision": revision, "status": state}

        def start_reception(expected_rule=RULE):
            speaker_count = len(speakers)
            self.assertEqual(post("reception"), 202)
            self.eventually(lambda: status()["delivery"].get("microphone"))
            current = status()["delivery"]
            self.assertEqual(current["state"], "running")
            self.assertTrue(current["active"])
            self.assertGreater(current["remaining_seconds"], 0)
            self.assertLessEqual(current["remaining_seconds"], DURATION)
            self.assertEqual(post("reception"), 409)
            wire = wires[-1]
            instructions = self.expect_message(wire, "session.init")["payload"]["system"]["segments"][0]["text"]
            self.assertTrue(instructions.endswith(expected_rule))
            self.eventually(lambda: len(speakers) == speaker_count + 1)
            return wire, sessions[-1][1], speakers[-1]

        def assert_released(wire, session, speaker):
            self.assertTrue(wire.closed.is_set())
            self.assertFalse(session.status()["microphone"])
            self.assertFalse(session.status()["camera"])
            self.assertFalse(speaker.offer(bytes(FRAME_BYTES)))

        self.assertEqual(status()["camera"], "paused")
        self.assertEqual(status()["delivery"]["remaining_seconds"], 0)
        self.assertEqual(request("GET", "/stream.avc")[0], 404)
        self.assertEqual(request("GET", "/api/status", headers={"Host": "invalid"})[0], 403)
        self.assertEqual(post("start", headers={**allowed, "Origin": "http://other.invalid"}, body=None), 403)
        self.assertEqual(post("start", headers={**allowed, "Sec-Fetch-Site": "cross-site"}, body=None), 403)
        self.assertEqual(post("start", headers={"Content-Type": "application/json"}, body=None), 403)
        self.assertEqual(post("start", body=b'{"rule":"override"}'), 400)
        self.assertEqual(post("reception"), 409)
        for action in ("mic", "speaker", "dialog", "stop", "upload", "unlock"):
            self.assertEqual(post(action, body=None), 404)

        self.assertEqual(post("start"), 202)
        self.eventually(lambda: status()["camera"] == "live")
        self.assertEqual(post("start"), 409)
        self.assertEqual(post("reception", body=b'{"rule":"override"}'), 400)
        self.assertEqual(request("GET", "/frame.jpg")[0], 404)
        self.assertEqual(len(streams), 1)
        camera, stream_options, ended = streams[0]
        self.assertEqual((stream_options["width"], stream_options["height"], stream_options["fps"]),
                         (1920, 1080, 30))
        with ExitStack() as cleanup:
            response = open_preview(cleanup)
            timestamp = next_packet(response)
            frame_id = status()["frame_id"]
            self.eventually(lambda: status()["frame_id"] > frame_id)
            self.assertEqual(status()["delivery"]["state"], "idle")
            self.assertEqual(status()["delivery"]["remaining_seconds"], 0)
            self.assertFalse(status()["delivery"].get("microphone"))
            self.assertFalse(status()["delivery"].get("model_connected"))
            self.assertFalse(camera.running)
            self.assertEqual(status()["delivery"]["rule_status"], "waiting")
            self.assertIsNone(status()["delivery"]["rule"])
            self.assertEqual(post("reception"), 409)
            self.assertEqual((sessions, wires, speakers), ([], [], []))
            set_rule(1, RULE)
            self.assertEqual(status()["delivery"]["rule"], RULE)

            for index, outcome in enumerate(("manual", "session_error", "time_limit", "completed"), start=1):
                with self.subTest(outcome=outcome):
                    wire, session, speaker = start_reception()
                    self.assertEqual(len(wires), index)
                    self.assertIs(sessions[-1][0], camera)
                    self.assertIsNone(status()["delivery"]["progress"])
                    next_timestamp = next_packet(response)
                    self.assertGreater(next_timestamp, timestamp)
                    timestamp = next_timestamp
                    frame_id = status()["frame_id"]
                    if outcome == "manual":
                        self.assertEqual(post("stop_reception"), 202)
                    elif outcome == "session_error":
                        wire.event("error", message=MODEL_PRIVATE)
                    elif outcome == "time_limit":
                        wall[0] += DURATION + 1
                    else:
                        self.complete_reception(camera, session, wire, status)
                    self.eventually(lambda: status()["delivery"]["state"] == "idle")
                    self.eventually(lambda: status()["frame_id"] > frame_id)
                    current = status()
                    self.assertEqual(current["camera"], "live")
                    self.assertEqual(current["delivery"]["remaining_seconds"], 0)
                    if outcome != "manual":
                        self.assertEqual(current["delivery"]["end"], outcome)
                    if outcome == "completed":
                        self.assertEqual(current["delivery"]["placement"], "confirmed")
                    self.assertFalse(ended.is_set())
                    self.assertFalse(camera.running)
                    self.assertEqual(len(streams), 1)
                    assert_released(wire, session, speaker)
                    next_timestamp = next_packet(response)
                    self.assertGreater(next_timestamp, timestamp)
                    timestamp = next_timestamp

            wire, session, speaker = start_reception()
            for revision, rule, state in ((2, UPDATED_RULE, "ready"), (3, None, "cancelled")):
                with self.subTest(rule_state=state):
                    frame_id = status()["frame_id"]
                    set_rule(revision, rule, state)
                    self.eventually(lambda: status()["delivery"]["state"] == "idle")
                    current = status()["delivery"]
                    self.assertEqual((current["rule"], current["rule_status"], current["rule_revision"]),
                                     (rule, state, revision))
                    self.assertEqual(current["end"], "rule_changed")
                    assert_released(wire, session, speaker)
                    self.assertFalse(ended.is_set())
                    self.assertEqual(len(streams), 1)
                    self.eventually(lambda: status()["frame_id"] > frame_id)
                    next_timestamp = next_packet(response)
                    self.assertGreater(next_timestamp, timestamp)
                    timestamp = next_timestamp
                    if rule is not None:
                        wire, session, speaker = start_reception(rule)
                    else:
                        self.assertEqual(post("reception"), 409)

            set_rule(4, RULE)
            wire, session, speaker = start_reception()
            with console.lock:
                console.last_heartbeat = monotonic() - HEARTBEAT_SECONDS - .01
            console.maintain()
            self.eventually(lambda: status()["camera"] == "paused" and status()["delivery"]["state"] == "idle")
            self.assertEqual(status()["delivery"]["end"], "heartbeat_lost")
            self.assertTrue(ended.is_set())
            response.read()
            self.assertTrue(response.isclosed())
            assert_released(wire, session, speaker)

        for action in ("pause", "quit"):
            with self.subTest(action=action):
                self.assertEqual(post("start"), 202)
                self.eventually(lambda: status()["camera"] == "live")
                wire, session, speaker = start_reception()
                with ExitStack() as cleanup:
                    response = open_preview(cleanup)
                    next_packet(response)
                    self.assertEqual(post(action), 202)
                    self.eventually(lambda: status()["camera"] == "paused"
                                    and status()["delivery"]["state"] == "idle")
                    self.assertTrue(streams[-1][2].is_set())
                    response.read()
                    self.assertTrue(response.isclosed())
                self.assertEqual(request("GET", "/stream.avc")[0], 404)
                assert_released(wire, session, speaker)
        self.assertTrue(console.maintain())

    def complete_reception(self, camera, session, wire, status):
        self.eventually(camera.latest)
        for _ in range(2):
            polled = Event()
            wire.incoming.put(polled)
            self.assertTrue(polled.wait(3))
        last_audio_at = 0
        for unit, event in enumerate(("arrived", "placement_update", "heard", "departed"), start=1):
            previous = camera.latest().seq
            self.eventually(lambda: camera.latest().seq > previous)
            for _ in range(50):
                last_audio_at = max(monotonic(), last_audio_at + .000001)
                session._microphone.publish(SAMPLES, at=last_audio_at)
            input_id = self.expect_message(wire, "input.append")["input"]["input_id"]
            wire.event("response.unit.started", input_id=input_id, unit_index=unit)
            args = {}
            if event == "placement_update":
                args = {"progress": "at_target", **PROOF}
            elif event == "departed":
                args = {"placement": "confirmed", **PROOF}
            wire.report(unit, event, event, **args)
            result = self.expect_message(wire, "input.tool_result")
            self.assertEqual(json.loads(result["content"]), {"accepted": True})
            if event != "departed":
                wire.event("response.unit.committed", input_id=input_id, unit_index=unit)
                self.eventually(lambda: session.status()["observations"] == unit)
            if event == "placement_update":
                current = status()["delivery"]
                self.assertEqual(current["progress"], "at_target")
                self.assertIs(type(current["progress_age_ms"]), int)
                self.assertTrue(current["active"])
                self.assertFalse(current["departed"])
                self.assertIsNone(current["placement"])
            elif event == "heard":
                wire.event("response.spoken.delta", unit_index=unit, audio=LATE_AUDIO, sample_rate=24000)
                self.eventually(lambda: status()["delivery"]["playback_frames"] > 0)
                current = status()["delivery"]
                self.assertEqual(current["progress"], "at_target")
                self.assertEqual(current["listen_succeeded"], 1)
                self.assertTrue(current["active"])


if __name__ == "__main__":
    unittest.main()
