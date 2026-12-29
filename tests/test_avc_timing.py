"""Verify fixed camera cadence with controlled SDK, codec and clock substitutes."""

from contextlib import contextmanager
import ctypes
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
from threading import Event
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from native.video import avc_worker


_ROOT = Path(__file__).resolve().parents[1]
_FIXTURE = _ROOT / "tests" / "fixtures" / "avc_timing"
_LOCK_STEP = "locking camera frame rate"
_CADENCE_STEP = "verifying camera read cadence"
_INITIAL_AE_STEP = "reading initial ISP AE parameters"
_SET_AE_STEP = "applying fixed ISP timing"
_READBACK_AE_STEP = "reading back ISP AE parameters"
_CAMERA_FPS_STEP = "checking configured camera frame rate"
_KEYFRAME = b"\x00\x00\x00\x01\x67\x64\x00\x28\x00\x00\x01\x68\xee\x00\x00\x01\x65\x88"
_DELTA = b"\x00\x00\x01\x41\x92"
_ENCODE_NS = 4_000_000


def consume_worker_reply(reply, *, frames=None, **options):
    """Feed a worker's binary reply through the real Python stream parser."""
    reply = BytesIO(reply)

    @contextmanager
    def worker(mode, *parameters):
        assert mode == "encode"
        fps = options.get("fps", 30)
        assert parameters == (1920, 1080, fps, 4_000_000, fps, int(options.get("synthetic", False)))
        with reply:
            yield SimpleNamespace(
                sendall=lambda command: None,
                recv=reply.read,
                recv_into=reply.readinto,
            )

    stop = Event()
    units = []

    def publish(unit):
        units.append(unit)
        if len(units) == frames:
            stop.set()

    with patch.object(avc_worker, "_worker", worker):
        avc_worker.stream(stop, publish, **options)
    return units


class DiagnosticTest(unittest.TestCase):
    def test_live_fps_is_rejected_before_starting_a_worker(self):
        with patch.object(avc_worker, "_worker") as worker:
            with self.assertRaises(ValueError):
                avc_worker.stream(Event(), Mock(), fps=15)
        worker.assert_not_called()

    def test_lock_and_cadence_failures_have_distinct_redacted_steps(self):
        for stage, step in ((6, _LOCK_STEP), (7, _CADENCE_STEP)):
            with self.subTest(step=step):
                message = b"!E" + bytes((6, stage)) + b"\x01\x02"
                with self.assertRaises(avc_worker.AVCWorkerError) as raised:
                    consume_worker_reply(message)
                self.assertEqual(raised.exception.code, "encode_failed")
                self.assertEqual(raised.exception.kind, "RuntimeError")
                self.assertEqual(raised.exception.step, step)
                self.assertEqual(raised.exception.line, 258)


@unittest.skipUnless(sys.platform in ("linux", "win32"), "C++ fixture supports Linux and Windows")
class NativeTimingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which(os.environ.get("CXX", "g++"))
        if compiler is None:
            raise unittest.SkipTest("g++ unavailable for C++ timing fixture")
        try:
            subprocess.run([compiler, "--version"], capture_output=True, check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            if "CXX" in os.environ:
                raise
            raise unittest.SkipTest(f"g++ unavailable for C++ timing fixture ({type(error).__name__})")

        include = Path(sysconfig.get_path("include"))
        if not (include / "Python.h").exists():
            raise unittest.SkipTest("Python C headers unavailable for C++ timing fixture")
        directory = Path(cls.enterClassContext(TemporaryDirectory()))
        target = directory / ("timing.dll" if sys.platform == "win32" else "timing.so")
        command = [
            compiler, "-std=c++17", "-O0", "-shared", "-DPINEACAM_USE_AX_ISP",
            "-I", str(_FIXTURE / "include"), "-I", str(include),
            "-I", str(_ROOT / "native/video"), str(_FIXTURE / "native_fixture.cpp"),
            "-o", str(target),
        ]
        if sys.platform == "win32":
            # Stable ABI import library supplied with Python on Windows.
            library = Path(sys.base_prefix) / "libs" / "python3.lib"
            if not library.is_file():
                raise unittest.SkipTest("Python stable ABI import library unavailable")
            command.append(str(library))
        else:
            # Resolve the fixture socket and loader functions within this library.
            command += ["-fPIC", "-pthread", "-Wl,-Bsymbolic-functions"]
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=30)
        if result.returncode:
            raise AssertionError(result.stderr or result.stdout)
        cls.sdk = ctypes.PyDLL(str(target))
        cls.sdk.door_avc_encode.argtypes = (ctypes.c_int,) * 7
        cls.sdk.door_avc_encode.restype = ctypes.c_int
        cls.sdk.fixture_reset.argtypes = (ctypes.c_int,) * 3
        cls.sdk.fixture_reset.restype = None
        cls.sdk.fixture_advance.argtypes = (ctypes.c_longlong,)
        cls.sdk.fixture_advance.restype = None
        cls.sdk.fixture_enable_slow_shutter.argtypes = ()
        cls.sdk.fixture_enable_slow_shutter.restype = None
        cls.sdk.fixture_gets.argtypes = ()
        cls.sdk.fixture_gets.restype = ctypes.c_int
        cls.sdk.fixture_sets.argtypes = ()
        cls.sdk.fixture_sets.restype = ctypes.c_int
        cls.sdk.fixture_reply_data.argtypes = ()
        cls.sdk.fixture_reply_data.restype = ctypes.c_void_p
        cls.sdk.fixture_reply_size.argtypes = ()
        cls.sdk.fixture_reply_size.restype = ctypes.c_size_t
        if sys.platform == "win32":
            # Release the loaded DLL before TemporaryDirectory deletes it.
            cls.addClassCleanup(ctypes.windll.kernel32.FreeLibrary, ctypes.c_void_p(cls.sdk._handle))

    def run_worker(self, *, requests=100, fps=30, rate=30, nominal=30, mode=1, fault=0,
                   drift=False, synthetic=False, startup_fault=None):
        self.sdk.fixture_reset(mode, fault, requests)
        self.reads = 0
        self.encodes = 0
        self.close_replies = []
        self.closed = Mock(side_effect=lambda: self.close_replies.append(self.raw_reply()))
        read_ns = round(1_000_000_000 / rate) - _ENCODE_NS
        fmt = object()
        profile = object()
        pixels = SimpleNamespace(width=lambda: 1920, height=lambda: 1080, format=lambda: fmt)

        def read(*, block_ms):
            self.assertGreater(block_ms, 0)
            self.reads += 1
            if startup_fault == "read":
                raise RuntimeError("fixture camera driver path")
            self.sdk.fixture_advance(read_ns)
            if drift and self.reads == 40:
                self.sdk.fixture_enable_slow_shutter()
            return pixels

        def encode(frame):
            self.assertIs(frame, pixels)
            self.encodes += 1
            if startup_fault == "encode":
                raise RuntimeError("fixture camera driver path")
            self.sdk.fixture_advance(_ENCODE_NS)
            if self.encodes == 1 and not synthetic:
                return None
            data = _KEYFRAME if self.encodes <= 2 else _DELTA
            return SimpleNamespace(is_valid=lambda: True, size=lambda: len(data), to_bytes=lambda: data)

        self.camera = Mock(return_value=SimpleNamespace(
            is_opened=lambda: True, close=self.closed, read=read, fps=lambda: nominal,
        ))
        self.encoder = Mock(return_value=SimpleNamespace(encode=encode))
        if startup_fault == "encoder":
            self.encoder.side_effect = RuntimeError("fixture camera driver path")
        maix = ModuleType("maix")
        maix.__path__ = []
        maix.camera = SimpleNamespace(Camera=self.camera)
        maix.image = SimpleNamespace(Format=SimpleNamespace(FMT_YVU420SP=fmt),
                                     from_bytes=lambda *args, **kwargs: pixels)
        maix.video = SimpleNamespace(Encoder=self.encoder, VideoType=SimpleNamespace(VIDEO_H264_CBR=profile))
        driver = ModuleType("maix._maix")
        driver.__file__ = str(_FIXTURE / "_maix_fake.so")

        with patch.dict(sys.modules, {"maix": maix, "maix._maix": driver}):
            status = self.sdk.door_avc_encode(0, 1920, 1080, fps, 4_000_000, fps, int(synthetic))

        if self.camera.called:
            self.camera.assert_called_once_with(1920, 1080, fmt, fps=fps)
        if self.encoder.called:
            self.encoder.assert_called_once_with(
                path="", width=1920, height=1080, format=fmt, type=profile, framerate=fps,
                gop=fps, bitrate=4_000_000, capture=False, block=True,
            )
        return status, self.raw_reply()

    def raw_reply(self):
        return ctypes.string_at(self.sdk.fixture_reply_data(), self.sdk.fixture_reply_size())

    def assert_worker_failure(self, status, reply, step):
        self.assertEqual(status, 1)
        with self.assertRaises(avc_worker.AVCWorkerError) as raised:
            consume_worker_reply(reply)
        self.assertEqual(raised.exception.code, "encode_failed")
        self.assertEqual(raised.exception.step, step)
        self.assertGreater(raised.exception.line, 0)
        self.assertNotIn("fixture camera driver path", str(raised.exception))
        self.closed.assert_called_once_with()
        self.assertEqual(self.close_replies, [reply], "emit the failure before closing the camera")

    def test_camera_packets_use_real_frame_arrivals_and_keep_fixed_isp(self):
        status, reply = self.run_worker()
        self.assertEqual(status, 0)
        units = consume_worker_reply(reply, frames=100)
        self.assertEqual(self.sdk.fixture_sets(), 1)
        self.assertGreaterEqual(self.sdk.fixture_gets(), 4)  # Initial read, readback, startup and periodic checks.
        first, last = units[0], units[-1]
        self.assertEqual((first.captured, first.encoded), (2, 1))
        self.assertEqual((last.captured, last.encoded), (101, 100))
        self.assertTrue(first.keyframe)
        self.assertFalse(last.keyframe)
        self.assertEqual((last.requested_fps, last.device_fps), (30, 30.0))
        measured = (last.captured - first.captured) / (last.capture_at - first.capture_at)
        self.assertAlmostEqual(measured, 30, places=5)
        self.assertAlmostEqual(last.at - last.capture_at, .004, places=6)
        self.assertAlmostEqual(last.encode_seconds, .004, places=6)
        self.camera.assert_called_once()
        self.encoder.assert_called_once()
        self.closed.assert_called_once_with()

    def test_camera_started_with_fixed_mode_requires_no_write(self):
        status, reply = self.run_worker(requests=1, mode=0)
        self.assertEqual(status, 0)
        self.assertEqual(len(consume_worker_reply(reply, frames=1)), 1)
        self.assertEqual(self.sdk.fixture_sets(), 0)
        self.closed.assert_called_once_with()

    def test_measured_throughput_can_vary_with_isp_still_locked(self):
        for rate in (15, 40):
            with self.subTest(rate=rate):
                status, reply = self.run_worker(requests=150, rate=rate)
                self.assertEqual(status, 0)
                units = consume_worker_reply(reply, frames=150)
                self.assertEqual(self.sdk.fixture_sets(), 1)
                self.assertGreaterEqual(self.sdk.fixture_gets(), 4)
                first, last = units[0], units[-1]
                self.assertEqual((last.captured, last.encoded), (151, 150))
                self.assertEqual((last.requested_fps, last.device_fps), (30, 30.0))
                measured = (last.captured - first.captured) / (last.capture_at - first.capture_at)
                self.assertAlmostEqual(measured, rate, places=5)
                self.closed.assert_called_once_with()

    def test_mode_becomes_adaptive_during_capture(self):
        status, reply = self.run_worker(drift=True, rate=15)
        self.assert_worker_failure(status, reply, _LOCK_STEP)
        self.assertEqual(self.sdk.fixture_sets(), 1)
        self.assertGreater(self.reads, 40)

    def test_configuration_failures_close_without_starting_the_encoder(self):
        faults = {
            "AE read error": (1, _INITIAL_AE_STEP),
            "AE write error": (2, _SET_AE_STEP),
            "adaptive mode in readback": (3, _READBACK_AE_STEP),
            "missing write symbol": (4, _SET_AE_STEP),
            "missing loaded SDK": (5, _INITIAL_AE_STEP),
            "auto-exposure changed": (6, _READBACK_AE_STEP),
            "AE readback error": (7, _READBACK_AE_STEP),
        }
        for label, (fault, step) in faults.items():
            with self.subTest(fault=label):
                status, reply = self.run_worker(fault=fault)
                self.assert_worker_failure(status, reply, step)
                self.encoder.assert_not_called()
                self.assertEqual(self.reads, 0)

    def test_incorrect_camera_readback_fails_before_frames(self):
        status, reply = self.run_worker(nominal=15)
        self.assert_worker_failure(status, reply, _CAMERA_FPS_STEP)
        self.encoder.assert_not_called()
        self.assertEqual(self.reads, 0)

        status, reply = self.run_worker(requests=1)
        self.assertEqual(status, 0)
        unit, = consume_worker_reply(reply, frames=1)
        self.assertEqual((unit.requested_fps, unit.device_fps), (30, 30.))
        self.closed.assert_called_once_with()

    def test_worker_requires_first_request_before_opening_hardware(self):
        status, reply = self.run_worker(requests=0)
        self.assertEqual((status, reply), (0, b""))
        self.camera.assert_not_called()
        self.encoder.assert_not_called()
        self.closed.assert_not_called()
        self.assertEqual((self.sdk.fixture_gets(), self.sdk.fixture_sets()), (0, 0))

    def test_driver_exceptions_keep_the_startup_boundary(self):
        for fault, step in (
            ("encoder", "starting encoder"),
            ("read", "reading initial camera frames"),
            ("encode", "encoding initial camera frames"),
        ):
            with self.subTest(fault=fault):
                status, reply = self.run_worker(startup_fault=fault)
                self.assert_worker_failure(status, reply, step)

    def test_native_live_fps_other_than_thirty_fails_before_camera(self):
        status, reply = self.run_worker(fps=15, requests=1)
        self.assertEqual(status, 1)
        with self.assertRaises(avc_worker.AVCWorkerError) as raised:
            consume_worker_reply(reply)
        self.assertEqual(raised.exception.code, "encode_failed")
        self.camera.assert_not_called()
        self.encoder.assert_not_called()
        self.closed.assert_not_called()

    def test_synthetic_encoder_keeps_profile_and_never_touches_camera_or_isp(self):
        for fps in (15, 30):
            with self.subTest(fps=fps):
                status, reply = self.run_worker(requests=1, fps=fps, fault=5, synthetic=True)
                self.assertEqual(status, 0)
                unit, = consume_worker_reply(reply, frames=1, fps=fps, synthetic=True)
                self.assertEqual(unit.requested_fps, fps)
                self.assertIsNone(unit.device_fps)
                self.assertEqual(self.sdk.fixture_gets(), 0)
                self.assertEqual(self.sdk.fixture_sets(), 0)
                self.camera.assert_not_called()
                self.closed.assert_not_called()


if __name__ == "__main__":
    unittest.main()
