"""Independent station acceptance through synthetic camera and microphone inputs."""

from collections import deque
from importlib.util import find_spec
from math import sin, tau
from pathlib import Path
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest

from core.outbox import SendResult
from core.permissions import OwnerBinding, OwnerMessage
from core.station import Station
from core.storage import Store
from native.camera.jpeg import AVAILABLE, encode


OWNER = OwnerBinding("fixture-owner", "fixture-private-chat")
TASK_ID = "fixture-delivery"
GOAL = "  今天送来的资料放在玄关蓝色凳子上。人离开后确认并把结果发给我。 "
BEFORE = (25, 25, 25)
VISITOR = (25, 145, 55)
AFTER = (20, 45, 180)
FRAMES = {color: bytes(color) * (320 * 240) for color in (BEFORE, VISITOR, AFTER)}
QUESTIONS = ("我是送资料的，放在哪儿？", "压在蓝凳子上的夹子下行吗？")
PROMPTS = ("您好，请问您来做什么？", "请放在玄关蓝色凳子上。", "可以，请压在夹子下。")
FFMPEG = shutil.which("ffmpeg")
TONE = struct.pack(
    "<1920i",
    *(value for i in range(960) for value in (round(8_000 * 65536 * sin(tau * i / 48)), 0)),
)


def action(kind, **payload):
    return {"kind": kind, "payload": payload}


class ScriptedVoice:
    def __init__(self):
        self.questions = deque(QUESTIONS)
        self.played = []
        self.listen_entered = Event()
        self.cancelled = Event()
        self.block_listen = False

    def listen(self, *, stop):
        self.listen_entered.set()
        if self.block_listen:
            deadline = monotonic() + 4
            while monotonic() < deadline and not stop.is_set():
                sleep(.005)
            if stop.is_set():
                self.cancelled.set()
            return "已撤权的合成语音"
        return self.questions.popleft() if self.questions and not stop.is_set() else ""

    def speak(self, text, *, stop):
        if stop.is_set():
            return False
        self.played.append(text)
        return True


class SceneDecision:
    def __init__(self):
        self.arrived = set()
        self.calls = []
        self.closing = Event()

    def __call__(self, request):
        event = request["event"]
        if event["kind"] != "observation":
            return {"presence": "present"}
        frames = request["frames"]
        rgb_role = self.station.resolve_frame(request, "current", frames["current"])
        color = self.colors.get(rgb_role)
        visit = request["session_id"]
        speech = event.get("speech")
        self.calls.append((color, visit, speech, request["task"]["original_text"]))
        if color == BEFORE:
            return {"presence": "uncertain"}
        if color == VISITOR:
            actions = []
            if visit and visit not in self.arrived:
                self.arrived.add(visit)
                actions = [action("speak", text=PROMPTS[0]), action("listen")]
            elif speech == QUESTIONS[0]:
                actions = [action("speak", text=PROMPTS[1]), action("listen")]
            elif speech == QUESTIONS[1]:
                actions = [action("speak", text=PROMPTS[2])]
            return {"presence": "present", "actions": actions}
        if color == AFTER and visit:
            self.closing.set()
            return {
                "presence": "departed",
                "verification": {
                    "status": "confirmed",
                    "position": "at_target",
                    "reason": "离场后蓝凳子可见，资料留在夹子下。",
                    "target_visible": True,
                    "item_visible": True,
                    "item_matches_task": True,
                    "evidence_refs": [frames["baseline"], frames["current"]],
                },
                "summary": "资料已放在蓝凳子上。",
            }
        return {"presence": "uncertain"}


@unittest.skipUnless(AVAILABLE or find_spec("PIL"), "JPEG encoding is unavailable")
class StationAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.started_at = monotonic()
        self.clock_offset = 0
        self.store = self.enterContext(Store(self.root / "station.sqlite3", clock=self.wall_clock))
        self.decision, self.voice = SceneDecision(), ScriptedVoice()
        self.decision.colors = {encode(frame, 320, 240): color for color, frame in FRAMES.items()}
        self.sent = []

    def wall_clock(self):
        return 1_800_000_000 + monotonic() - self.started_at + self.clock_offset

    def owner(self, serial="grant", sender=OWNER.sender_id):
        return OwnerMessage(serial, sender, OWNER.chat_id, "p2p", GOAL)

    def station(self, *, media=False):
        def sender_factory(gate, resolve):
            def sender(delivery):
                allowed = gate.can_send(delivery)
                refs = delivery.payload.get("media_refs", ())
                attachments = [resolve(delivery, ref) for ref in refs]
                foreign = resolve(delivery, "fixture-foreign-reference")
                self.sent.append((delivery, allowed, attachments, foreign))
                return SendResult("sent", {"message_id": "fixture-receipt"})

            return sender

        station = Station(
            self.store, OWNER, decide=self.decision, speech_factory=lambda _mic, _speaker: self.voice,
            sender_factory=sender_factory, hardware=False, sample_interval=.06,
            media_root=self.root / "media" if media else None, ffmpeg=FFMPEG or "ffmpeg",
        )
        self.addCleanup(station.close)
        self.decision.station = station
        station.start()
        return station

    def grant(self, station, *caps):
        self.expires = self.wall_clock() + 45
        self.assertIsNone(station.authorize(
            self.owner("unbound", "fixture-other"), TASK_ID, capabilities=caps, expires_at=self.expires,
        ))
        self.assertFalse(station.camera.running)
        self.assertIsNotNone(station.authorize(
            self.owner(), TASK_ID, capabilities=caps, expires_at=self.expires,
        ))
        self.assertTrue(station.camera.running)

    def wait_for(self, predicate, *, timeout=4):
        finish = monotonic() + timeout
        while monotonic() < finish:
            if predicate():
                return
            sleep(.01)
        self.fail(f"station condition timed out: {self.decision.station.status()}")

    def scene(self, station, color):
        station.camera.publish(FRAMES[color])
        self.wait_for(lambda: any(call[0] == color for call in self.decision.calls))

    def test_owner_task_arrival_two_visitor_questions_departure_and_one_routed_summary(self):
        station = self.station()
        self.grant(station, "observe", "listen", "speak", "notify")
        self.scene(station, BEFORE)
        self.scene(station, VISITOR)
        self.wait_for(lambda: len(self.voice.played) >= 3)
        self.assertEqual(self.voice.played, list(PROMPTS))
        self.assertEqual(self.sent, [])
        self.scene(station, AFTER)
        self.wait_for(lambda: self.sent and station.runtime.get_delivery(
            self.sent[0][0].session_id, self.sent[0][0].action_id
        ).status == "sent")
        delivery, allowed, attachments, foreign = self.sent[0]
        self.assertTrue(allowed)
        self.assertEqual((delivery.recipient, delivery.payload["status"]), (OWNER.chat_id, "confirmed"))
        self.assertEqual(len(set(delivery.payload["evidence_refs"])), 2)
        self.assertEqual(attachments, [])
        self.assertIsNone(foreign)
        self.assertEqual([speech for _, _, speech, _ in self.decision.calls if speech], list(QUESTIONS))
        self.assertTrue(all(task_text == GOAL for _, _, _, task_text in self.decision.calls))
        self.assertEqual(set(self.decision.arrived), {delivery.session_id})
        station.camera.publish(FRAMES[AFTER])
        sleep(.25)
        self.assertEqual(len(self.sent), 1)

    def test_expiry_reclaims_live_capture_and_discards_late_transcription(self):
        self.check_cancelled_capture(expired=True)

    def test_revocation_reclaims_live_capture_and_discards_late_transcription(self):
        self.check_cancelled_capture(expired=False)

    def check_cancelled_capture(self, *, expired):
        station = self.station()
        self.voice.block_listen = True
        self.grant(station, "observe", "listen", "speak", "notify")
        self.scene(station, VISITOR)
        self.assertTrue(self.voice.listen_entered.wait(3))
        self.assertTrue(station.microphone.running)
        preview = self.enterContext(station.camera.subscribe())
        self.assertIsNotNone(station.camera.latest())
        if expired:
            self.clock_offset += 46
        else:
            self.assertTrue(station.revoke(self.owner("revoke"), TASK_ID))
        self.wait_for(lambda: self.voice.cancelled.is_set() and not station.camera.running
                      and not station.microphone.running)
        self.assertIsNone(preview.latest())
        self.assertIsNone(station.camera.latest())
        self.assertIsNone(station.microphone.latest())
        with self.assertRaises(RuntimeError):
            station.camera.publish(FRAMES[VISITOR])
        self.assertFalse(any(call[2] for call in self.decision.calls))
        self.assertEqual(self.sent, [])

    @unittest.skipUnless(FFMPEG and find_spec("av") and find_spec("numpy"), "PyAV, FFmpeg and NumPy required")
    def test_station_records_decodable_h264_aac_to_the_simulated_sender_and_expires_assets(self):
        import av

        station = self.station(media=True)
        self.grant(station, "observe", "record", "notify")
        done = Event()
        feed_errors = []
        current = [BEFORE]

        def feed():
            start = monotonic()
            index = 0
            try:
                while not done.is_set():
                    at = start + index / 50
                    if done.wait(max(0, at - monotonic())):
                        return
                    station.microphone.publish(TONE, at=at)
                    if index % 5 == 0:
                        station.camera.publish(FRAMES[current[0]], at=at)
                    index += 1
            except Exception as error:
                feed_errors.append(type(error).__name__)

        feeder = Thread(target=feed, daemon=True)
        feeder.start()
        try:
            self.wait_for(lambda: any(call[0] == BEFORE for call in self.decision.calls))
            current[0] = VISITOR
            self.wait_for(lambda: bool(self.decision.arrived))
            current[0] = AFTER
            self.assertTrue(self.decision.closing.wait(4))
            self.assertEqual(self.sent, [])
            self.wait_for(lambda: bool(self.sent), timeout=12)
        finally:
            done.set()
            feeder.join(3)
        self.assertEqual(feed_errors, [])
        self.assertFalse(feeder.is_alive())
        delivery, allowed, attachments, foreign = self.sent[0]
        self.assertTrue(allowed)
        self.assertIsNone(foreign)
        self.assertEqual(delivery.payload["status"], "confirmed")
        self.assertEqual(len(attachments), 1, station.status())
        attachment, = attachments
        self.assertIsNotNone(attachment, station.status())
        self.assertEqual(attachment.kind, "video")
        self.assertTrue(attachment.cover.read_bytes().startswith(b"\xff\xd8"))
        with av.open(str(attachment.path)) as recording:
            picture, audio = recording.streams.video[0], recording.streams.audio[0]
            self.assertEqual(picture.codec_context.name, "h264")
            self.assertEqual((audio.codec_context.name, audio.sample_rate, audio.channels), ("aac", 16_000, 1))
            self.assertLessEqual(abs(picture.duration * picture.time_base - audio.duration * audio.time_base), .1)
        decoded = subprocess.run(
            [FFMPEG, "-nostdin", "-loglevel", "error", "-i", str(attachment.path),
             "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
            capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(decoded.returncode, 0, decoded.stderr)
        ref, = delivery.payload["media_refs"]
        visit = delivery.session_id
        self.assertIsNotNone(station.media.attachment(visit, visit, ref))
        self.clock_offset += 46
        self.wait_for(lambda: not station.camera.running and not station.microphone.running)
        self.assertIsNone(station.media.attachment(visit, visit, ref))
        station.media.cleanup()
        self.assertFalse(attachment.path.exists())
        self.assertFalse(attachment.cover.exists())
        self.assertEqual(len(self.sent), 1)
