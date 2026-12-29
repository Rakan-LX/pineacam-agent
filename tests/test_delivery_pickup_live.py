"""Exercise one pickup session through the real realtime and audio boundaries offline."""

import base64
from datetime import datetime, timezone
import json
from queue import Empty, Queue
import struct
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

from core.delivery_session import DeliverySession
from native.audio import FRAME_SAMPLES
from native.audio.realtime import RealtimeSpeaker
from native.camera.agent import AgentCamera
from native.camera.jpeg import encode
from native.video.maix_avc import JpegFrame
from skills.delivery.intent import PickupGrant
from tests.test_delivery_cards_live import OfflineCase
from tests.test_delivery_live import SAMPLES, ScriptedSocket
from tests.test_delivery_owner_intent import CONTEXT, PICKUP_CODE, SUFFIX
from tools.omni import OmniSession, UNIT_BYTES


SILENT_UNIT = bytes(UNIT_BYTES * 2)
CAPTURED_PCM = struct.pack("<h", 2048) * FRAME_SAMPLES
MIC_PLAYBACK_PCM = struct.pack("<h", 310) * FRAME_SAMPLES
MIC_PLAYBACK_CAPTURE = struct.pack("<ii", 310 << 16, 0) * FRAME_SAMPLES
SPOKEN_PCM = struct.pack("<h", 8192) * FRAME_SAMPLES
CODE_WORDS = "零，四，五，六。"


class PickupFixture(OfflineCase):
    @classmethod
    def setUpClass(cls):
        cls.picture = encode(bytes((80, 40, 20)) * (640 * 360), 640, 360)
        cls.after_picture = encode(bytes((20, 40, 80)) * (640 * 360), 640, 360)

    def eventually(self, predicate):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            result = predicate()
            if result:
                return result
            sleep(.01)
        self.fail("The synthetic pickup did not reach the expected state")

    def setUp(self):
        super().setUp()
        self.wire = ScriptedSocket()
        self.stop = Event()
        self.now = 1000.0
        self.unit = 1
        self.tool_call = 0
        self.recorded = Queue()
        self.dialogue = Mock()
        self.confirmed = Mock()
        self.echo_at = None
        self.grant = PickupGrant(SUFFIX, PICKUP_CODE)
        self.played = Queue()
        self.camera = AgentCamera(clock=lambda: self.now)
        self.addCleanup(self.camera.close)
        self.publish = self.enterContext(self.camera.subscription())
        self.wall = datetime(2026, 12, 23, 12, tzinfo=timezone.utc).timestamp()

    def start_session(self, video_preroll_ready):
        self.session = self.enterContext(DeliverySession(
            self.camera, rule=CONTEXT, pickup_grant=self.grant,
            realtime_factory=OmniSession(ws_connect=self.wire.connect).connect, hardware=False,
            duration=None, expires_at=self.wall + 300, stop=self.stop, clock=lambda: self.now,
            wall_clock=lambda: self.wall, on_dialogue=self.dialogue, on_confirmed=self.confirmed,
            on_audio=lambda at, pcm: self.recorded.put((at, pcm)), speaker_factory=self.speaker,
            video_preroll_ready=video_preroll_ready,
        ))
        self.init = self.message("session.init")["payload"]
        self.eventually(lambda: self.session.status()["microphone"])

    def enroll_camera(self):
        self.now += .1
        self.publish(JpegFrame(self.now, self.unit, 640, 360, self.picture))
        self.sync_wire()
        self.sync_wire()

    def speaker(self, **options):
        output = RealtimeSpeaker(**options)
        self.output = output
        offer = output.offer
        reference = output.reference

        def record(pcm):
            accepted = offer(pcm)
            if accepted:
                self.played.put(pcm)
            return accepted

        def reference_at(at):
            return MIC_PLAYBACK_PCM if at == self.echo_at else reference(at)

        output.offer = record
        output.reference = Mock(side_effect=reference_at)
        return output

    def message(self, type_):
        message = self.wire.sent.get(timeout=3)
        self.assertEqual(message["type"], type_)
        return message

    def capture_unit_audio(self, *, audible):
        pcm = SAMPLES if audible else bytes(len(SAMPLES))
        for index in range(50):
            self.session._microphone.publish(pcm, at=self.now - (49 - index) * .02)

    def publish_input(self, *, audible=True, picture=None):
        self.unit += 1
        self.now += 1
        self.publish(JpegFrame(self.now, self.unit, 640, 360, self.picture if picture is None else picture))
        self.capture_unit_audio(audible=audible)

    def start_unit(self, *, audible=True, picture=None):
        self.publish_input(audible=audible, picture=picture)
        payload = self.message("input.append")["input"]
        expected = self.picture if picture is None else picture
        self.assertEqual(payload["video_frames"], [base64.b64encode(expected).decode("ascii")])
        self.input_id = payload["input_id"]
        self.wire.event("response.unit.started", input_id=self.input_id, unit_index=self.unit)
        return base64.b64decode(payload["audio_base64"])

    def commit(self):
        self.wire.event("response.unit.committed", input_id=self.input_id, unit_index=self.unit)
        self.eventually(lambda: self.session.status()["observations"] == self.unit - 1)

    def inject_tool(self, name, fields, *, unit=None):
        self.tool_call += 1
        call_id = f"pickup-fixture-{self.tool_call}"
        self.wire.event(
            "response.tool_call.done", unit_index=self.unit if unit is None else unit,
            tool_call_id=call_id, call={"name": name, "arguments": fields},
        )
        return call_id

    def tool(self, name, fields, *, unit=None):
        call_id = self.inject_tool(name, fields, unit=unit)
        reply = self.message("input.tool_result")
        self.assertEqual(reply["tool_call_id"], call_id)
        result = json.loads(reply["content"])
        self.assertIs(type(result["ok" if name == "get_pickup_code" else "accepted"]), bool)
        return result

    def verify(self, candidate, *, unit=None, **changes):
        return self.tool("get_pickup_code", {"phone_suffix": candidate, **changes}, unit=unit)

    def complete(self, *, unit=None, **changes):
        return self.tool("complete_pickup", changes, unit=unit)

    def assert_rejected(self, result):
        self.assertIs(result.get("accepted", result.get("ok")), False)
        self.assertNotIn("pickup_code", result)

    def sync_wire(self):
        processed = Event()
        self.wire.incoming.put(processed)
        self.assertTrue(processed.wait(3))

    def speak(self, text):
        audio = base64.b64encode(struct.pack("<f", .25) * (FRAME_SAMPLES // 2)).decode("ascii")
        self.wire.event("response.spoken.delta", unit_index=self.unit, audio=audio, sample_rate=24000,
                        steps=[{"kind": "text", "text": text}])

    def end_speech(self, text):
        self.wire.event("response.spoken.end", unit_index=self.unit, reason="turn_eos", full_text=text)

    def greet(self):
        self.start_unit(audible=False)
        greeting = "您好，请问您来做什么？"
        self.speak(greeting)
        self.end_speech(greeting)
        self.assertEqual(self.played.get(timeout=3), SPOKEN_PCM)
        self.commit()


class PickupColdStartupTest(PickupFixture):
    def setUp(self):
        super().setUp()
        self.preroll = Event()
        self.start_session(self.preroll.is_set)
        self.eventually(lambda: self.session.status()["model_connected"])

    def test_connected_cold_cache_blocks_media_until_preroll_is_ready(self):
        self.publish_input(audible=False)
        self.publish_input(audible=False)
        with self.assertRaises(Empty):
            self.wire.sent.get(timeout=.2)
        status = self.session.status()
        self.assertFalse(status["active"])
        startup = status["pickup_startup_ms"]
        self.assertIsNotNone(startup["model_connected"])
        self.assertIsNone(startup["preroll_ready"])
        self.assertIsNone(startup["first_unit"])

        self.preroll.set()
        self.eventually(lambda: self.session.status()["pickup_startup_ms"]["preroll_ready"] is not None)
        self.sync_wire()
        self.publish_input(audible=False)
        payload = self.message("input.append")["input"]
        self.assertEqual(payload["video_frames"], [base64.b64encode(self.picture).decode("ascii")])
        self.assertEqual(base64.b64decode(payload["audio_base64"]), SILENT_UNIT)
        self.eventually(lambda: self.session.status()["pickup_startup_ms"]["first_unit"] is not None)
        startup = self.session.status()["pickup_startup_ms"]
        self.assertLessEqual(startup["preroll_ready"], startup["first_unit"])
        self.assertEqual(len(self.wire.requests), 1)

    def test_stop_while_waiting_for_preroll_closes_connection_without_media(self):
        self.publish_input()
        self.stop.set()
        self.assertTrue(self.wire.closed.wait(3))
        self.eventually(lambda: self.session.status()["end"] == "stopped")
        self.preroll.set()
        self.assertIsNone(self.session.status()["pickup_startup_ms"]["first_unit"])
        while not self.wire.sent.empty():
            self.assertEqual(self.wire.sent.get_nowait()["type"], "session.close")
        self.confirmed.assert_not_called()
        self.assertFalse(self.grant.available)


class PickupLiveTest(PickupFixture):
    def setUp(self):
        super().setUp()
        self.start_session(lambda: True)
        self.enroll_camera()

    def test_first_prompt_timing_includes_the_wait_for_model_audio(self):
        self.start_unit(audible=False)
        self.sync_wire()
        self.now += .35
        self.speak("您好")
        self.sync_wire()
        timing = self.session.status()["pickup_startup_ms"]
        self.assertEqual(timing["first_prompt_submitted"] - timing["first_unit"], 350)

    def test_one_session_checks_current_visitor_evidence_and_releases_code_once(self):
        rendered = json.dumps(self.init, ensure_ascii=False)
        self.assertIn(CONTEXT, rendered)
        self.assertNotIn(SUFFIX, rendered)
        self.assertNotIn(PICKUP_CODE, rendered)
        tools = {tool["function"]["name"]: tool["function"]["parameters"] for tool in self.init["system"]["tools"]}
        self.assertEqual(set(tools), {"get_pickup_code", "complete_pickup"})
        for name, fields in (("get_pickup_code", {"phone_suffix"}), ("complete_pickup", set())):
            self.assertEqual(set(tools[name]["properties"]), fields)
            self.assertEqual(set(tools[name]["required"]), fields)
            self.assertFalse(tools[name]["additionalProperties"])

        self.greet()
        self.start_unit()
        self.assert_rejected(self.verify(SUFFIX, unit=0))
        self.assert_rejected(self.verify(SUFFIX, unexpected=True))
        self.assert_rejected(self.verify("9999"))
        self.assert_rejected(self.complete())
        self.assertTrue(self.grant.available)
        retry = "尾号不符，请再说一次。"
        self.speak(retry)
        self.end_speech(retry)
        self.assertEqual(self.played.get(timeout=3), SPOKEN_PCM)
        self.commit()

        self.start_unit()
        self.assertEqual(self.verify(SUFFIX), {"ok": True, "pickup_code": PICKUP_CODE})
        self.assert_rejected(self.verify(SUFFIX))
        self.assertFalse(self.grant.available)
        self.assertEqual(len(self.wire.requests), 1)
        self.assertNotIn(PICKUP_CODE, json.dumps(self.session.status()))
        self.assertNotIn(SUFFIX, json.dumps(self.session.status()))

    def test_three_wrong_attempts_close_the_duty_without_release(self):
        self.greet()
        for i in range(3):
            self.start_unit()
            self.assert_rejected(self.verify("9999"))
            if i < 2:
                self.commit()
        self.eventually(lambda: self.session.status()["end"] == "pickup_invalid")
        self.assertFalse(self.grant.available)
        self.confirmed.assert_not_called()

    def test_delayed_verification_accepts_recent_unit_but_not_expired_evidence(self):
        self.greet()
        self.start_unit()
        expired = self.unit
        self.commit()
        self.now += 4.2
        self.start_unit()
        recent = self.unit
        self.assert_rejected(self.verify(SUFFIX, unit=expired))
        self.commit()
        self.start_unit(audible=False)
        self.assertEqual(self.verify(SUFFIX, unit=recent), {"ok": True, "pickup_code": PICKUP_CODE})
        self.assert_rejected(self.verify(SUFFIX))
        self.assertEqual(self.session.status()["listen_succeeded"], 1)
        self.assertFalse(self.grant.available)

    def test_verified_pickup_requires_fresh_visual_completion_and_preserves_recording(self):
        self.greet()
        self.start_unit()
        self.assert_rejected(self.complete())
        self.assertEqual(self.verify(SUFFIX), {"ok": True, "pickup_code": PICKUP_CODE})
        self.assert_rejected(self.complete())

        self.speak(CODE_WORDS)
        self.end_speech(CODE_WORDS)
        self.assertEqual(self.played.get(timeout=3), SPOKEN_PCM)

        self.echo_at = self.now + .01
        self.session._microphone.publish(MIC_PLAYBACK_CAPTURE, at=self.echo_at)
        self.eventually(lambda: self.output.reference.call_args == ((self.echo_at,), {}))
        self.commit()

        self.start_unit(audible=False, picture=self.after_picture)
        self.assert_rejected(self.complete(unit=0))
        self.assert_rejected(self.complete(unit=self.unit - 1))
        self.commit()
        self.start_unit(audible=False, picture=self.after_picture)
        self.assert_rejected(self.complete(same_visitor=False))
        self.confirmed.assert_not_called()
        self.commit()
        self.start_unit(audible=False, picture=self.after_picture)
        self.assertEqual(self.complete(), {"accepted": True})
        verified_at = self.now
        self.eventually(lambda: self.session.status()["placement"] == "taken")
        self.assertFalse(self.stop.is_set())
        self.speak("再见")
        self.end_speech("再见")
        self.sync_wire()
        self.eventually(lambda: self.output.drained_frames == 3)
        self.eventually(lambda: self.session.status()["playback_diagnostics"].get("chunks") == 3)

        self.now = verified_at + 4.99
        self.session._microphone.publish(SAMPLES, at=self.now)
        raw = {}
        while self.now not in raw:
            at, samples = self.recorded.get(timeout=2)
            raw[at] = samples
        self.output.reference.assert_any_call(self.echo_at)
        self.assertEqual(raw[self.echo_at], MIC_PLAYBACK_PCM)
        self.assertEqual(raw[self.now], CAPTURED_PCM)
        self.assertNotIn(SPOKEN_PCM, raw.values())
        self.assertFalse(self.stop.is_set())

        self.now = verified_at + 5.2
        self.assertTrue(self.wire.closed.wait(3))
        self.assertTrue(self.session.status()["microphone"])
        self.confirmed.assert_not_called()
        self.assertFalse(self.stop.is_set())

        def advance_postroll():
            self.now += .1
            return self.stop.is_set()

        self.eventually(advance_postroll)
        self.assertGreaterEqual(self.now - verified_at, 8.2)
        self.assertEqual(self.session.status()["end"], "completed")
        self.confirmed.assert_called_once_with(verified_at)
        self.dialogue.assert_called_once()
        self.assertEqual(len(self.wire.requests), 1)
        self.assertNotIn(CODE_WORDS, json.dumps(self.session.status(), ensure_ascii=False))

    def test_stop_during_exact_match_does_not_release_code_or_complete(self):
        self.greet()
        self.start_unit()
        verify = PickupGrant.verify

        def match_then_stop(grant, candidate):
            code = verify(grant, candidate)
            self.stop.set()
            return code

        with patch.object(PickupGrant, "verify", autospec=True, side_effect=match_then_stop) as match:
            self.inject_tool("get_pickup_code", {"phone_suffix": SUFFIX})
            self.eventually(lambda: self.session.status()["end"] == "stopped")
            match.assert_called_once_with(self.grant, SUFFIX)
        while not self.wire.sent.empty():
            message = self.wire.sent.get_nowait()
            self.assertNotIn(PICKUP_CODE, json.dumps(message))
        self.confirmed.assert_not_called()
        self.assertTrue(self.played.empty())
        self.assertFalse(self.grant.available)
