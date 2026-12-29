from importlib.util import find_spec
from io import BytesIO
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

from native.busy import DeviceBusy
from native.camera import Camera, jpeg


RGB = b"\x20\xa0\xd0" * (320 * 240)
SECOND_RGB = b"\xe0\x20\x50" * (320 * 240)

FAKE_MAIX = """
import os
import time
from types import SimpleNamespace

def record(kind):
    with open(os.environ["DOOR_CAMERA_TEST_LOG"], "a", encoding="utf-8") as log:
        print(kind, os.getpid(), file=log, flush=True)

class Camera:
    def __init__(self, width, height, pixel_format):
        assert (width, height, pixel_format) == (320, 240, "rgb888")
        record("open")

    def is_opened(self):
        return True

    def read(self, *, block_ms):
        assert block_ms > 0
        if os.environ.get("DOOR_CAMERA_TEST_MODE") == "blocked":
            record("blocked")
            time.sleep(60)
        return SimpleNamespace(to_bytes=lambda: bytes((32, 160, 208)) * (320 * 240))

    def close(self):
        record("close")

camera = SimpleNamespace(Camera=Camera)
image = SimpleNamespace(Format=SimpleNamespace(FMT_RGB888="rgb888"))
"""


class SharedCameraTest(unittest.TestCase):
    def test_slow_subscriber_receives_latest_and_jpeg_is_shared_per_frame(self):
        with Camera() as camera:
            fast = self.enterContext(camera.subscribe())
            slow = self.enterContext(camera.subscribe())
            rate_limited = self.enterContext(camera.subscribe(interval=.5))
            first = camera.publish(RGB, at=50)
            self.assertIs(fast.take(0), first)
            self.assertIs(rate_limited.take(0), first)

            middle = camera.publish(SECOND_RGB, at=50.25)
            self.assertIs(fast.take(0), middle)
            self.assertIsNone(rate_limited.take(0))
            final = camera.publish(SECOND_RGB, at=50.5)
            self.assertIs(fast.take(0), final)
            self.assertIs(slow.take(0), final)
            self.assertIs(rate_limited.take(0), final)
            self.assertIs(camera.latest(), final)
            self.assertEqual((final.seq - first.seq, final.at), (2, 50.5))
            self.assertIsNone(slow.take(0))

            with patch("native.camera.encode", side_effect=[b"final-jpeg", b"next-jpeg"]) as encode:
                self.assertIs(camera.snapshot(), final.jpeg())
                self.assertEqual(encode.call_count, 1)
                camera.publish(RGB, at=50.75)
                self.assertEqual(camera.snapshot(), b"next-jpeg")
                self.assertEqual(encode.call_count, 2)

    def test_backlogged_recorder_does_not_block_preview_or_keep_stale_work_after_pause(self):
        started, release = Event(), Event()
        calls = Queue()

        def record(at, rgb):
            calls.put((at, rgb))
            started.set()
            release.wait(8)

        camera = Camera(on_record=record).start()
        self.addCleanup(camera.close)
        self.addCleanup(release.set)
        subscription = camera.subscribe()
        first = camera.publish(RGB, at=100)
        self.assertTrue(started.wait(3))
        self.assertEqual(calls.get(timeout=1), (100, RGB))

        outcome = Queue()

        def publish():
            try:
                for index in range(1, 41):
                    camera.publish(SECOND_RGB, at=100 + index / 20)
                outcome.put(subscription.take(0))
            except Exception as exc:
                outcome.put(exc)

        producer = Thread(target=publish, daemon=True)
        producer.start()
        result = outcome.get(timeout=3)
        self.assertIs(result, camera.latest(), result)
        self.assertEqual((result.seq, result.at), (first.seq + 40, 102))
        self.assertGreater(camera.record_dropped, 0)

        waiter = Queue()
        Thread(target=lambda: waiter.put(subscription.take()), daemon=True).start()
        # Release the active callback only once the capture generation has stopped.
        Thread(target=self.release_on_pause, args=(camera, release), daemon=True).start()
        camera.pause()
        self.assertTrue(release.is_set())
        self.assertIsNone(waiter.get(timeout=2))
        self.assertIsNone(camera.latest())
        self.assertTrue(calls.empty())

        camera.start()
        fresh = camera.subscribe()
        resumed = camera.publish(RGB, at=103)
        self.assertIs(fresh.take(0), resumed)
        self.assertEqual(resumed.seq, result.seq + 1)
        self.assertIsNone(subscription.take(0))

    @staticmethod
    def release_on_pause(camera, release):
        deadline = time.monotonic() + 3
        while camera.running and time.monotonic() < deadline:
            time.sleep(.005)
        release.set()


class CameraWorkerTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.directory / "maix.py").write_text(FAKE_MAIX, encoding="utf-8")
        self.busy = self.directory / "busy"
        self.log = self.directory / "fake-camera.log"
        # The child always imports the test stand-in before its standard dependencies.
        self.enterContext(patch.dict(os.environ, {
            "PYTHONPATH": str(self.directory),
            "DOOR_CAMERA_TEST_LOG": str(self.log),
            "DOOR_CAMERA_TEST_MODE": "normal",
        }))

    def wait_for_log(self, token):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.log.exists() and token in self.log.read_text(encoding="utf-8"):
                return
            time.sleep(.01)
        self.fail(f"synthetic camera never recorded {token!r}")

    def test_single_camera_owner_and_pause_closes_worker(self):
        first = Camera(hardware=True, busy_path=self.busy)
        second = Camera(hardware=True, busy_path=self.busy)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        first.start()
        with first.subscribe() as feed:
            frame = feed.take(5)
            self.assertIsNotNone(frame, first.error)
            self.assertEqual(frame.rgb, RGB)
            self.assertGreater(frame.at, 0)
            self.assertEqual(int(self.busy.read_text()), os.getpid())
            first.start()
            with self.assertRaises(DeviceBusy):
                second.start()
            self.assertEqual(self.log.read_text().count("open "), 1)
            first.pause()
            self.assertIsNone(feed.take(0))
        self.assertIsNone(first.latest())
        self.assertFalse(self.busy.exists())
        self.assertIn("close ", self.log.read_text())

        second.start()
        with second.subscribe() as feed:
            self.assertIsNotNone(feed.take(5), second.error)
        second.pause()
        self.assertEqual(self.log.read_text().count("open "), 2)
        self.assertEqual(self.log.read_text().count("close "), 2)
        self.assertFalse(self.busy.exists())

    def test_pause_reaps_subprocess_blocked_in_camera_read(self):
        os.environ["DOOR_CAMERA_TEST_MODE"] = "blocked"
        camera = Camera(hardware=True, busy_path=self.busy).start()
        self.addCleanup(camera.close)
        self.wait_for_log("blocked ")
        with camera.subscribe() as feed:
            camera.pause()
            self.assertIsNone(feed.take(0))
        pid = int(self.log.read_text().splitlines()[0].split()[1])
        if os.name == "posix":
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.assertFalse(camera.running)
        self.assertFalse(self.busy.exists())
        self.assertIsNone(camera.error)
        self.assertNotIn("close ", self.log.read_text())


@unittest.skipUnless(find_spec("PIL"), "Pillow is unavailable")
class JpegBackendTest(unittest.TestCase):
    def test_explicit_disabled_native_uses_decodable_jpeg_fallback(self):
        program = """
from io import BytesIO
from PIL import Image
from native.camera import jpeg

raw = bytes((32, 160, 208)) * (320 * 240)
assert not jpeg.AVAILABLE
assert jpeg.encode_native(raw, 320, 240) is None
with Image.open(BytesIO(jpeg.encode(raw, 320, 240))) as photo:
    assert photo.format == "JPEG"
    assert photo.size == (320, 240)
    assert all(abs(actual - expected) < 8
               for actual, expected in zip(photo.getpixel((50, 80)), (32, 160, 208)))
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", program],
            env={**os.environ, "CAM_NATIVE": "0"}, capture_output=True, text=True,
            timeout=5, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_compiled_jpeg_emits_the_expected_color_and_dimensions(self):
        if not jpeg.AVAILABLE:
            self.skipTest("compiled JPEG kernel is unavailable")
        from PIL import Image

        output = jpeg.encode_native(RGB, 320, 240)
        self.assertIsInstance(output, bytes)
        with Image.open(BytesIO(output)) as image:
            self.assertEqual(image.size, (320, 240))
            self.assertEqual(image.format, "JPEG")
            for actual, expected in zip(image.getpixel((70, 120)), (32, 160, 208)):
                self.assertAlmostEqual(actual, expected, delta=8)
