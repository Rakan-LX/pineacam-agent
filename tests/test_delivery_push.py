"""Send only synthetic, verified AVC clips through an injected Feishu CLI runner."""

import json
from pathlib import Path
from struct import unpack, unpack_from
from subprocess import CompletedProcess
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from core.delivery_push import DeliveryPush
from core.permissions import OwnerBinding
from native.audio.delivery import DeliveryAudio
from native.video.delivery_clip import DeliveryClip
from tests.test_avc_mp4 import FFMPEG, FFPROBE, ffmpeg, run
from tests.test_delivery_clip import FPS, offer_range, synthetic_units
from tests.test_delivery_clip_audio import RATE, pcm_tone
from tests.test_delivery_owner_intent import PICKUP_CODE, SUFFIX


BINDING = OwnerBinding("ou_clip_fixture", "oc_clip_fixture")
APP = "cli_clip_fixture"
RULE = "今天的快递放门旁架子上，放好后确认位置。"


class RuleSource:
    def __init__(self):
        self.revision = 1
        self.valid = True

    def snapshot(self):
        return {"rule": RULE if self.valid else None, "revision": self.revision}

    def paired_owner(self, revision):
        return (BINDING, APP) if self.valid and revision == self.revision else None


class FakeCLI:
    def __init__(self, *, block_upload=False, missing_receipt_at=None, decode_audio=False):
        self.calls = []
        self.folders = []
        self.videos = []
        self.audio = []
        self.images = 0
        self.deliveries = []
        self.upload_entered = Event()
        self.release_upload = Event()
        self.block_upload = block_upload
        self.missing_receipt_at = missing_receipt_at
        self.decode_audio = decode_audio

    def __call__(self, argv, *, cwd, timeout):
        self.calls.append(tuple(argv))
        folder = Path(cwd)
        self.folders.append(folder)
        action = argv[1:4]
        if action == ["im", "files", "create"]:
            if self.block_upload:
                self.upload_entered.set()
                if not self.release_upload.wait(4):
                    raise TimeoutError("synthetic upload blocked past test deadline")
            path = folder / argv[argv.index("--file") + 1]
            stream = json.loads(run(FFPROBE, "-v", "error", "-show_streams", "-of", "json", path))["streams"]
            self.videos.append(stream)
            if self.decode_audio:
                self.audio.append(ffmpeg("-xerror", "-i", path, "-map", "0:a:0", "-f", "s16le", "pipe:1"))
            data = {"file_key": f"file_fixture_{len(self.videos)}"}
        elif action == ["im", "images", "create"]:
            path = folder / argv[argv.index("--file") + 1]
            with path.open("rb") as image:
                if image.read(3) != b"\xff\xd8\xff":
                    raise ValueError("expected an encoded JPEG cover")
            self.images += 1
            data = {"image_key": f"img_fixture_{self.images}"}
        elif argv[1:3] == ["im", "+messages-send"]:
            self.deliveries.append(tuple(argv))
            data = {"chat_id": BINDING.chat_id}
            if len(self.deliveries) != self.missing_receipt_at:
                data["message_id"] = f"om_fixture_{len(self.deliveries)}"
        else:
            raise AssertionError("unexpected synthetic Feishu CLI operation")
        return CompletedProcess(argv, 0, stdout=json.dumps({"ok": True, "data": data}).encode(), stderr=b"")


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg and ffprobe tools are unavailable")
class TestDeliveryPush(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.units = synthetic_units()

    def setUp(self):
        self.source = RuleSource()
        self.clip = DeliveryClip(ffmpeg=FFMPEG)
        self.addCleanup(self.clip.close)

    def make_push(self, cli, *, timeout=20, **options):
        push = DeliveryPush(self.source, self.source.revision, self.clip, runner=cli,
                            timeout=timeout, poll_interval=.01, **options)
        self.addCleanup(self.clean_push, push, cli)
        return push

    def clean_push(self, push, cli):
        push.cancel()
        cli.release_upload.set()
        self.finished(push)

    def finished(self, push):
        deadline = monotonic() + 8
        while push.busy():
            if monotonic() >= deadline:
                self.fail("Delivery push worker did not stop")
            sleep(.01)
        return push.status()

    def confirm(self, push, *, start=6, end=8):
        offer_range(self.clip, self.units, 0, start * FPS + 1)
        self.assertTrue(push.start())
        self.assertEqual(push.status(), "buffering")
        self.assertFalse(push.start())
        # Handoff follows two seconds of speech and three seconds of local
        # post-roll. The confirmation itself refers to the earlier evidence.
        offer_range(self.clip, self.units, start * FPS + 1, (end + 5) * FPS + 1)
        self.assertTrue(push.confirm(100 + end))
        self.assertFalse(push.confirm())

    def tail(self, end=8):
        # Preview continues during upload but must not extend the handed-off clip.
        offer_range(self.clip, self.units, (end + 5) * FPS + 1, (end + 7) * FPS + 1)

    def test_one_verified_clip_is_confirmed_and_never_resent(self):
        cli = FakeCLI()
        push = self.make_push(cli)
        self.confirm(push)
        self.assertTrue(push.busy())
        self.assertEqual(cli.calls, [])
        push.finish()
        self.tail()
        self.assertEqual(self.finished(push), "sent")
        self.assertFalse(push.confirm())
        self.assertFalse(push.start())
        self.assertEqual(len(cli.deliveries), 2)
        self.assertEqual((len(cli.videos), cli.images), (1, 1))
        streams, = cli.videos
        stream, = streams
        self.assertEqual((stream["codec_type"], stream["codec_name"]), ("video", "h264"))
        # Confirm pins the latest frame. Later preview frames belong to the next window.
        self.assertAlmostEqual(float(stream["duration"]), 12 + 1 / FPS, delta=1 / FPS)
        summary, media = cli.deliveries
        self.assertIn("--content", summary)
        self.assertIn("--video", media)
        self.assertIn("--video-cover", media)
        for command in cli.deliveries:
            self.assertEqual(command[command.index("--user-id") + 1], BINDING.sender_id)
        keys = [command[command.index("--idempotency-key") + 1] for command in cli.deliveries]
        self.assertEqual(len(set(keys)), 2)
        self.assertTrue(all(not folder.exists() for folder in cli.folders))

    def test_pickup_clip_retains_captured_audio_and_silence_before_capture_for_the_paired_owner(self):
        cli = FakeCLI(decode_audio=True)
        audio = DeliveryAudio()
        push = self.make_push(cli, audio=audio, pickup=True)
        source_blocks = ((102, pcm_tone(500)), (104, pcm_tone(750)))
        expected = []
        for start, pcm in source_blocks:
            for index in range(30):
                at = start + index * .02
                push.on_audio(at, pcm)
                expected.append((at, pcm))
        self.assertEqual(audio.snapshot(101, 113), tuple(expected))
        self.assertEqual(cli.calls, [])

        self.confirm(push)
        push.finish()
        self.tail()
        self.assertEqual(self.finished(push), "sent")
        summary, media = cli.deliveries
        decoded, = cli.audio
        streams, = cli.videos
        video = next(stream for stream in streams if stream["codec_type"] == "video")
        duration = 5 + 2 + 5 + 1 / FPS  # Lead-in, interaction, and tail through the handoff frame.
        self.assertAlmostEqual(float(video["duration"]), duration, delta=1 / FPS + .000001)
        self.assertAlmostEqual(len(decoded) / (2 * RATE), duration, delta=.06)
        self.assertLess(max(map(abs, unpack_from(f"<{RATE * 9 // 10}h", decoded))), 200)
        for start, pcm in source_blocks:
            with self.subTest(capture_at=start):
                expected_wave = unpack("<960h", pcm)
                decoded_wave = unpack_from("<960h", decoded, (start - 101) * RATE * 2 + 10 * len(pcm))
                signal = sum(sample * expected for sample, expected in zip(decoded_wave, expected_wave))
                reference = sum(expected ** 2 for expected in expected_wave)
                self.assertGreater(signal / reference, .7)
        summary_text = summary[summary.index("--content") + 1]
        self.assertIn("上门取件现场视频", summary_text)
        self.assertIn("原声", summary_text)
        self.assertNotIn("静音", summary_text)
        self.assertIn("--video", media)
        for command in (summary, media):
            self.assertEqual(command[command.index("--user-id") + 1], BINDING.sender_id)
            serialized = " ".join(command)
            self.assertNotIn(SUFFIX, serialized)
            self.assertNotIn(PICKUP_CODE, serialized)

    def test_missing_media_receipt_keeps_the_result_unknown(self):
        cli = FakeCLI(missing_receipt_at=3)
        push = self.make_push(cli)
        with patch("native.video.delivery_clip._PART_FRAMES", 6 * FPS), \
                self.assertLogs("core.delivery_push", level="ERROR") as logs:
            self.confirm(push)
            self.tail()
            self.assertEqual(self.finished(push), "unknown")
        self.assertIn("stage=send batch=1 part=2/3", logs.output[0])
        self.assertIn("reason=send_unconfirmed", logs.output[0])
        self.assertNotIn("om_fixture", logs.output[0])
        self.assertGreater(len(cli.videos), 1)
        self.assertEqual(len(cli.deliveries), 3)
        self.assertFalse(push.confirm())
        self.assertTrue(all(not folder.exists() for folder in cli.folders))

    def test_missing_preview_or_uncaptured_evidence_permits_no_cli_activity(self):
        cli = FakeCLI()
        push = self.make_push(cli)
        self.assertFalse(push.start())
        self.assertEqual(self.finished(push), "failed")
        offer_range(self.clip, self.units, 0, FPS)
        push = self.make_push(cli)
        self.assertTrue(push.start())
        with self.assertLogs("core.delivery_push", level="ERROR") as logs:
            self.assertFalse(push.confirm(102))
        self.assertIn("stage=extract batch=1 reason=missing_evidence", logs.output[0])
        self.assertEqual(self.finished(push), "failed")
        self.assertEqual(cli.calls, [])

    def test_slow_upload_bounds_pending_ranges_and_pins_final_before_eviction(self):
        cli = FakeCLI(block_upload=True)
        push = self.make_push(cli, pickup=True)
        offer_range(self.clip, self.units, 0, 12 * FPS + 1)
        self.assertTrue(push.flush_batch(100, 102))
        self.assertTrue(cli.upload_entered.wait(5))
        deadline = push._deadline
        self.assertTrue(push.flush_batch(102, 104))
        with patch.object(self.clip, "extract_range") as extract:
            self.assertFalse(push.flush_batch(104, 106))
            extract.assert_not_called()
        self.assertTrue(push.start(109))
        self.assertTrue(push.confirm(109))
        self.assertEqual(push._deadline, deadline)
        self.clip.close()  # The worker can no longer consult the live ring.
        cli.release_upload.set()
        self.assertEqual(self.finished(push), "sent")
        self.assertEqual(len(cli.videos), 3)
        self.assertAlmostEqual(float(cli.videos[-1][0]["duration"]), 8, delta=1 / FPS + .000001)

    def test_thread_start_failure_releases_the_waiting_snapshot(self):
        cli = FakeCLI()
        push = self.make_push(cli)
        frozen = Mock()
        with (patch.object(self.clip, "extract_range", return_value=frozen),
              patch("core.delivery_push.Thread.start", side_effect=RuntimeError)):
            self.assertFalse(push.flush_batch(100, 101))
        frozen.close.assert_called_once_with()
        self.assertEqual(self.finished(push), "failed")
        self.assertEqual(cli.calls, [])

    def test_upload_timeout_logs_only_safe_fields(self):
        cli = FakeCLI()
        push = self.make_push(cli, pickup=True)
        with patch.object(FakeCLI, "__call__", side_effect=TimeoutError("private-cli-detail")), \
                self.assertLogs("core.delivery_push", level="ERROR") as logs:
            self.confirm(push)
            self.assertEqual(self.finished(push), "failed")
        self.assertIn("stage=upload batch=1 part=1/1 resource=video elapsed_ms=", logs.output[0])
        self.assertIn("reason=upload_timeout", logs.output[0])
        for private in ("private-cli-detail", BINDING.sender_id, BINDING.chat_id, RULE):
            self.assertNotIn(private, logs.output[0])

    def test_cli_failure_logs_exit_and_category_without_raw_response(self):
        cli = FakeCLI()
        push = self.make_push(cli, pickup=True)
        failure = CompletedProcess([], 4, b"", b'{"ok":false,"error":{"type":"network","message":"private"}}')
        with patch.object(FakeCLI, "__call__", return_value=failure), \
                self.assertLogs("tools.feishu", level="ERROR") as logs, \
                self.assertLogs("core.delivery_push", level="ERROR") as delivery:
            self.confirm(push)
            self.assertEqual(self.finished(push), "failed")
        self.assertIn("exit=4 result=unconfirmed category=network", logs.output[0])
        self.assertNotIn("private", logs.output[0])
        self.assertIn("reason=upload_unconfirmed", delivery.output[0])

    def test_memory_guard_stops_before_upload(self):
        cli = FakeCLI()
        push = self.make_push(cli)
        with patch("core.delivery_push._can_stage", return_value=False), \
                self.assertLogs("core.delivery_push", level="ERROR") as logs:
            self.confirm(push)
            self.assertEqual(self.finished(push), "failed")
        self.assertIn("stage=memory batch=1 parts=1 reason=insufficient_memory", logs.output[0])
        self.assertEqual(cli.calls, [])

    def test_cancel_expiry_and_replacement_during_upload_prevent_later_steps(self):
        for reason in ("cancel", "expiry", "replacement"):
            with self.subTest(reason=reason):
                self.clip.close()
                self.clip = DeliveryClip(ffmpeg=FFMPEG)
                self.addCleanup(self.clip.close)
                self.source = RuleSource()
                cli = FakeCLI(block_upload=True)
                push = self.make_push(cli)
                self.confirm(push)
                self.tail()
                self.assertTrue(cli.upload_entered.wait(5))
                if reason == "cancel":
                    push.cancel()
                elif reason == "expiry":
                    self.source.valid = False
                else:
                    self.source.revision += 1
                self.assertEqual(push.status(), "cancelled")
                cli.release_upload.set()
                self.assertEqual(self.finished(push), "cancelled")
                self.assertEqual(len(cli.calls), 1)
                self.assertEqual(cli.deliveries, [])
                self.assertTrue(all(not folder.exists() for folder in cli.folders))


if __name__ == "__main__":
    unittest.main()
