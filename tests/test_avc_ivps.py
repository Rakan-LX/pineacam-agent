"""Independently verify the IVPS path and its privacy-preserving camera probe."""

import ctypes
from functools import partial
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from native.busy import BusyLease
from native.video.maix_avc import AVCWorkerError
from tests import probe_avc_startup
from tests.test_avc_timing import consume_worker_reply


# SPS/PPS from synthetic black x264 sources. 1080p uses 1088 coded rows.
_HD = bytes.fromhex("000000016742c028da01e0089f970110000003001000000303c0f1832a")
_SMALL = bytes.fromhex("000000016742c00dda0507ec0440000003004000000f03c50aa8")
_IDR = bytes.fromhex("0000000168ce0fc80000016588")
_DELTA = bytes.fromhex("0000014192")


class CameraProbeTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.busy = directory / "busy"
        self.enterContext(patch.object(probe_avc_startup, "BusyLease", partial(BusyLease, self.busy)))

    def sample(self, *, source=(2560, 1440), sps=_HD, rate=30, gap_at=None):
        def stream(stop, publish, **profile):
            self.assertTrue(self.busy.exists())
            self.assertFalse(profile["synthetic"])
            self.assertEqual((profile["fps"], profile["bitrate"], profile["gop"]), (30, 4_000_000, 30))
            for index in range(130):
                keyframe = index % 30 == 0
                stamp = 1 + index / rate
                if gap_at is not None and index >= gap_at:
                    stamp += .025
                publish(SimpleNamespace(
                    source_width=source[0], source_height=source[1],
                    data=sps + _IDR if keyframe else _DELTA, keyframe=keyframe,
                    requested_fps=30, device_fps=30., at=stamp + .004, capture_at=stamp,
                    captured=index + 2, encoded=index + 1, encode_seconds=.004,
                ))
                if stop.is_set():
                    return

        with patch.object(probe_avc_startup.avc_worker, "stream", stream):
            evidence = probe_avc_startup.probe(synthetic=False, metrics=True)
        self.assertTrue(evidence["busy_released"])
        self.assertFalse(self.busy.exists())
        return evidence

    def test_real_source_and_cropped_sps_dimensions_are_both_required(self):
        evidence = self.sample()
        self.assertEqual(evidence["status"], "passed")
        self.assertEqual((evidence["source_width"], evidence["source_height"]), (2560, 1440))
        self.assertEqual((evidence["width"], evidence["height"]), (1920, 1080))
        self.assertEqual((evidence["captured_fps"], evidence["encoded_fps"]), (30., 30.))
        self.assertTrue(evidence["isp_fps_locked"])
        self.assertEqual(evidence["keyframes"], 4)
        self.assertGreater(evidence["stream_bitrate_bps"], 0)

        for dimensions in ((320, 240), (None, None)):
            with self.subTest(dimensions=dimensions):
                rejected = self.sample(source=dimensions)
                self.assertEqual(rejected["status"], "failed")
                self.assertEqual(rejected["camera_error_code"], "source_resolution_unverified")
        rejected = self.sample(sps=_SMALL)
        self.assertEqual((rejected["width"], rejected["height"]), (320, 240))
        self.assertEqual(rejected["camera_error_code"], "encoded_resolution_mismatch")

    def test_failed_configuration_preserves_validated_vin_dimensions(self):
        for source, expected in (((2560, 1440), (2560, 1440)), ((9000, True), (None, None))):
            with self.subTest(source=source):
                error = AVCWorkerError(
                    "sdk fixture private details", code="encode_failed", kind="RuntimeError",
                    step="configuring IVPS capture channel", line=454,
                    source_width=source[0], source_height=source[1],
                )
                with patch.object(probe_avc_startup.avc_worker, "stream", side_effect=error):
                    evidence = probe_avc_startup.probe(synthetic=False, metrics=True)
                self.assertEqual((evidence["source_width"], evidence["source_height"]), expected)
                self.assertEqual(evidence["camera_error_stage"], "configuring IVPS capture channel")
                self.assertEqual(evidence["camera_error_line"], 454)
                self.assertTrue(evidence["isp_fps_locked"])
                self.assertTrue(evidence["busy_released"])
                self.assertNotIn("private details", str(evidence))

    def test_report_rejects_slow_cadence_and_an_interrupted_interval(self):
        slow = self.sample(rate=24)
        self.assertEqual(slow["camera_error_code"], "cadence_out_of_range")
        self.assertEqual(slow["captured_fps"], 24.)
        gap = self.sample(gap_at=40)
        self.assertEqual(gap["camera_error_code"], "capture_interval_exceeded")
        self.assertEqual(gap["capture_intervals_over_50ms"], 1)


@unittest.skipUnless(sys.platform in ("linux", "win32"), "C++ fixture supports Linux and Windows")
class NativeIvpsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        fixture = root / "tests" / "fixtures" / "avc_ivps"
        compiler = shutil.which(os.environ.get("CXX", "g++"))
        include = Path(sysconfig.get_path("include"))
        if compiler is None or not (include / "Python.h").is_file():
            raise unittest.SkipTest("C++ compiler or Python headers unavailable")
        try:
            subprocess.run([compiler, "--version"], capture_output=True, check=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            if "CXX" in os.environ:
                raise
            raise unittest.SkipTest("C++ compiler unavailable")
        target = Path(cls.enterClassContext(TemporaryDirectory())) / (
            "ivps_fixture.dll" if sys.platform == "win32" else "ivps_fixture.so"
        )
        command = [compiler, "-std=c++17", "-O0", "-shared", "-DPINEACAM_USE_AX_ISP",
                   "-DPINEACAM_USE_AX_IVPS_CAPTURE"]
        if "AX_MSP_HEADERS" in os.environ:
            command += ["-DPINEACAM_FIXTURE_REAL_MSP", "-I", os.environ["AX_MSP_HEADERS"]]
        command += [
            "-I", str(fixture / "include"),
            "-I", str(root / "tests" / "fixtures" / "avc_timing" / "include"),
            "-I", str(root / "native" / "video"), "-I", str(include),
            str(fixture / "native_fixture.cpp"), "-o", str(target),
        ]
        if sys.platform == "win32":
            library = Path(sys.base_prefix) / "libs" / "python3.lib"
            if not library.is_file():
                raise unittest.SkipTest("Python stable ABI import library unavailable")
            command.append(str(library))
        else:
            command += ["-fPIC", "-pthread", "-Wl,-Bsymbolic-functions"]
        build = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=30)
        if build.returncode:
            raise AssertionError(build.stderr or build.stdout)

        cls.sdk = ctypes.PyDLL(str(target))
        cls.sdk.door_avc_encode.argtypes = (ctypes.c_int,) * 7
        cls.sdk.door_avc_encode.restype = ctypes.c_int
        cls.sdk.door_avc_encode_with_jpeg.argtypes = (ctypes.c_int,) * 8
        cls.sdk.door_avc_encode_with_jpeg.restype = ctypes.c_int
        cls.sdk.fixture_reset.argtypes = (ctypes.c_int,) * 4
        cls.sdk.fixture_reset.restype = None
        cls.sdk.fixture_advance_encode.argtypes = ()
        cls.sdk.fixture_advance_encode.restype = None
        cls.sdk.fixture_preview.argtypes = ()
        cls.sdk.fixture_preview.restype = ctypes.c_int
        cls.sdk.fixture_counter.argtypes = (ctypes.c_int,)
        cls.sdk.fixture_counter.restype = ctypes.c_int
        cls.sdk.fixture_jpeg_counter.argtypes = (ctypes.c_int,)
        cls.sdk.fixture_jpeg_counter.restype = ctypes.c_int
        cls.sdk.fixture_reply_data.argtypes = ()
        cls.sdk.fixture_reply_data.restype = ctypes.c_void_p
        cls.sdk.fixture_reply_size.argtypes = ()
        cls.sdk.fixture_reply_size.restype = ctypes.c_size_t
        if sys.platform == "win32":
            cls.addClassCleanup(ctypes.windll.kernel32.FreeLibrary, ctypes.c_void_p(cls.sdk._handle))
        luma = b"".join(bytes((10 + row % 80,)) * 1920 for row in range(1080))
        chroma = b"".join(bytes((150 + row % 80,)) * 1920 for row in range(540))
        cls.expected_pixels = luma + chroma

    def counters(self):
        keys = ("get", "release", "map", "invalidate", "unmap", "set", "invalid", "active", "mapped",
                "pipeline_sets", "disables", "enables", "channel_enabled", "final_filter_width",
                "preview_enables", "preview_disables", "preview_enabled", "preview_failure",
                "preview_primary_ready", "output_count")
        return {key: self.sdk.fixture_counter(index) for index, key in enumerate(keys)}

    def wire(self):
        return ctypes.string_at(self.sdk.fixture_reply_data(), self.sdk.fixture_reply_size())

    def run_worker(self, *, fault=0, queued=0, requests=1, tight_planes=False, encoder_error=False,
                   jpeg=False):
        self.sdk.fixture_reset(fault, requests, queued, int(tight_planes))
        self.closed = Mock(side_effect=lambda: self.closed_with.append(self.wire()))
        self.closed_with = []
        fmt, profile = object(), object()
        self.python_read = Mock(side_effect=AssertionError("bootstrap frame reached encoder"))
        self.camera = Mock(return_value=SimpleNamespace(
            is_opened=lambda: True, fps=lambda: 30., close=self.closed, read=self.python_read,
            get_channel=lambda: 0,
        ))
        self.frames = 0
        self.owned_at_encode = []
        self.owned_at_image_release = []
        held_by_fixture = {}
        owned_at_image_release = self.owned_at_image_release

        class MockImage(SimpleNamespace):
            def __del__(self):
                # The test retains one reference to inspect the count safely. The
                # temporary in getrefcount accounts for the second reference.
                owned_at_image_release.append(sys.getrefcount(held_by_fixture[self.index]) >= 3)
                del held_by_fixture[self.index]

        def from_bytes(width, height, format, data, *, copy):
            self.assertEqual((width, height, format, copy), (1920, 1080, fmt, False))
            self.assertEqual(len(data), 1920 * 1080 * 3 // 2)
            self.assertFalse(self.counters()["active"])
            self.assertFalse(self.counters()["mapped"])
            self.assertEqual(self.counters()["get"], self.counters()["release"])
            self.assertTrue(data == self.expected_pixels, "NV21 contents differ after stripping driver padding")
            self.frames += 1
            held_by_fixture[self.frames] = data
            return MockImage(index=self.frames, width=lambda: width, height=lambda: height,
                             format=lambda: format)

        def encode(frame):
            self.owned_at_encode.append(sys.getrefcount(held_by_fixture[frame.index]) >= 3)
            self.sdk.fixture_advance_encode()
            if encoder_error:
                raise RuntimeError("fixture encoder broke")
            if self.frames == 1:
                return None
            data = _HD + _IDR if self.frames == 2 else _DELTA
            return SimpleNamespace(is_valid=lambda: True, size=lambda: len(data), to_bytes=lambda: data)

        self.encoder = Mock(return_value=SimpleNamespace(encode=encode))
        maix = ModuleType("maix")
        maix.__path__ = []
        maix.camera = SimpleNamespace(Camera=self.camera)
        maix.image = SimpleNamespace(Format=SimpleNamespace(FMT_YVU420SP=fmt), from_bytes=from_bytes)
        maix.video = SimpleNamespace(Encoder=self.encoder, VideoType=SimpleNamespace(VIDEO_H264_CBR=profile))
        driver = ModuleType("maix._maix")
        driver.__file__ = "fixture-only-driver.so"
        with patch.dict(sys.modules, {"maix": maix, "maix._maix": driver}):
            if jpeg:
                status = self.sdk.door_avc_encode_with_jpeg(0, 1920, 1080, 30, 4_000_000, 30, 0, 7)
            else:
                status = self.sdk.door_avc_encode(0, 1920, 1080, 30, 4_000_000, 30, 0)

        self.camera.assert_called_once_with(320, 240, fmt, fps=30)
        self.python_read.assert_not_called()
        self.closed.assert_called_once_with()
        self.assertEqual(self.closed_with, [self.wire()])
        self.assertFalse(self.counters()["invalid"], self.counters())
        self.assertFalse(self.counters()["active"], self.counters())
        self.assertFalse(self.counters()["mapped"], self.counters())
        self.assertEqual(self.counters()["get"], self.counters()["release"], self.counters())
        self.assertFalse(held_by_fixture)
        self.assertEqual(self.owned_at_encode, [True] * self.frames)
        self.assertEqual(self.owned_at_image_release, [True] * self.frames)
        if self.encoder.called:
            self.encoder.assert_called_once_with(
                path="", width=1920, height=1080, format=fmt, type=profile, framerate=30,
                gop=30, bitrate=4_000_000, capture=False, block=True,
            )
        return status, self.wire()

    def assert_failure(self, status, reply, phase, *, source):
        self.assertEqual(status, 1)
        with self.assertRaises(AVCWorkerError) as raised:
            consume_worker_reply(reply)
        result = raised.exception.diagnostics()
        self.assertEqual(result["code"], "encode_failed")
        self.assertEqual(result["step"], phase)
        self.assertGreater(result["line"], 0)
        self.assertEqual((result["source_width"], result["source_height"]), source)
        return result["line"]

    def test_native_resolution_padded_planes_and_pending_bootstrap_frames(self):
        status, reply = self.run_worker(queued=3, requests=2)
        self.assertEqual(status, 0)
        units = consume_worker_reply(reply, frames=2)
        self.assertEqual(self.counters(), {
            "get": 6, "release": 6, "map": 3, "invalidate": 3, "unmap": 3, "set": 1,
            "invalid": 0, "active": 0, "mapped": 0, "pipeline_sets": 0,
            "disables": 0, "enables": 0, "channel_enabled": 1, "final_filter_width": 0,
            "preview_enables": 0, "preview_disables": 0, "preview_enabled": 0, "preview_failure": 0,
            "preview_primary_ready": 0, "output_count": 1,
        })
        self.assertEqual([(unit.source_width, unit.source_height) for unit in units],
                         [(2560, 1440), (2560, 1440)])
        self.assertEqual([(unit.captured, unit.encoded) for unit in units], [(2, 1), (3, 2)])
        self.assertEqual([unit.keyframe for unit in units], [True, False])
        self.assertAlmostEqual(units[1].capture_at - units[0].capture_at, 1 / 30)
        self.assertEqual([(unit.hardware_sequence, unit.hardware_pts) for unit in units],
                         [(1005, 1166665), (1006, 1199998)])
        for unit in units:
            self.assertLessEqual(unit.read_return_at, unit.copy_done_at)
            self.assertLessEqual(unit.copy_done_at, unit.capture_at)

    def test_tightly_packed_and_padded_planes_yield_same_nv21_bytes(self):
        for tight in (True, False):
            with self.subTest(tight=tight):
                status, reply = self.run_worker(fault=14, requests=2, tight_planes=tight)
                self.assertEqual(status, 0)
                self.assertEqual(self.frames, 3)
                self.assertEqual(len(consume_worker_reply(reply, frames=2)), 2)
                counters = self.counters()
                self.assertEqual((counters["get"], counters["map"], counters["unmap"], counters["release"]),
                                 (3, 3, 3, 3))

    def test_ivps_image_backing_remains_owned_on_encoder_error(self):
        status, reply = self.run_worker(encoder_error=True)
        self.assert_failure(status, reply, "encoding initial camera frames", source=(2560, 1440))
        self.assertEqual(self.frames, 1)
        self.assertEqual(self.owned_at_encode, [True])
        self.assertEqual(self.owned_at_image_release, [True])

    def test_native_path_rejects_scaled_source_topology_and_stale_configuration(self):
        configuration_lines = set()
        for fault, phase, size, called_set in (
            (1, "checking native VIN source", (320, 240), False),
            (2, "checking native VIN source", (1920, 1080), False),
            (3, "configuring IVPS capture channel", (2560, 1440), False),
            (4, "configuring IVPS capture channel", (2560, 1440), False),
            (5, "configuring IVPS capture channel", (2560, 1440), True),
            (6, "configuring IVPS capture channel", (2560, 1440), True),
            (22, "configuring IVPS capture channel", (2560, 1440), False),
        ):
            with self.subTest(fault=fault):
                status, reply = self.run_worker(fault=fault)
                line = self.assert_failure(status, reply, phase, source=size)
                if phase == "configuring IVPS capture channel":
                    self.assertNotIn(line, configuration_lines)
                    configuration_lines.add(line)
                self.assertIs(bool(self.counters()["set"]), called_set)
                self.assertEqual(self.counters()["get"], 0)
                self.encoder.assert_not_called()

    def test_factory_dual_pipeline_scales_both_filters_and_copies_offset_nv21(self):
        for fault in (14, 21):
            with self.subTest(fault=fault):
                status, reply = self.run_worker(fault=fault, queued=1, requests=2)
                self.assertEqual(status, 0)
                self.assertEqual(len(consume_worker_reply(reply, frames=2)), 2)
                counts = self.counters()
                self.assertEqual((counts["set"], counts["pipeline_sets"], counts["disables"], counts["enables"]),
                                 (0, 1, 1, 1))
                self.assertEqual(counts["final_filter_width"], 1920)
                self.assertTrue(counts["channel_enabled"])

    def test_factory_update_failure_restores_old_output_without_encoding(self):
        lines = set()
        for fault, expected_sets in ((15, 2), (16, 2), (17, 2), (20, 0)):
            with self.subTest(fault=fault):
                status, reply = self.run_worker(fault=fault)
                line = self.assert_failure(
                    status, reply, "configuring IVPS capture channel", source=(2560, 1440),
                )
                self.assertNotIn(line, lines)
                lines.add(line)
                counts = self.counters()
                self.assertEqual(counts["pipeline_sets"], expected_sets)
                self.assertEqual(counts["final_filter_width"], 320)
                self.assertTrue(counts["channel_enabled"])
                self.assertEqual(counts["get"], 0)
                self.encoder.assert_not_called()

    def test_preview_channel_is_optional_and_restores_primary_on_failure(self):
        for fault in (23, 24, 25, 26, 27):
            with self.subTest(fault=fault):
                self.sdk.fixture_reset(fault, 0, 0, 0)
                driver = ModuleType("maix._maix")
                driver.__file__ = "fixture-only-driver.so"
                maix = ModuleType("maix")
                maix.__path__ = []
                with patch.dict(sys.modules, {"maix": maix, "maix._maix": driver}):
                    status = self.sdk.fixture_preview()
                self.assertEqual(status, 0, self.counters())
                counts = self.counters()
                self.assertEqual(counts["invalid"], 0)
                self.assertTrue(counts["preview_primary_ready"])
                self.assertEqual(counts["get"], 1)
                self.assertEqual(counts["release"], 1)
                self.assertEqual(counts["final_filter_width"], 1920)
                self.assertFalse(counts["preview_enabled"])
                self.assertTrue(counts["channel_enabled"])
                if fault == 23:
                    self.assertEqual((counts["preview_enables"], counts["preview_disables"]), (1, 1))
                    self.assertEqual(counts["preview_failure"], 0)
                else:
                    self.assertGreater(counts["preview_failure"], 0)
                    self.assertEqual(counts["output_count"], 1)

    def test_jpeg_runtime_failure_disables_only_the_preview_channel(self):
        for fault, expected in ((28, (ord("C"), 0, 0)), (29, (ord("F"), 1, 1))):
            with self.subTest(fault=fault):
                status, reply = self.run_worker(fault=fault, requests=2, jpeg=True)
                self.assertEqual(status, 0)
                self.assertEqual(len(consume_worker_reply(reply, frames=2)), 2)
                self.assertEqual(tuple(self.sdk.fixture_jpeg_counter(i) for i in range(3)), expected)
                counters = self.counters()
                self.assertEqual(counters["preview_disables"], 1)
                self.assertFalse(counters["preview_enabled"])
                self.assertTrue(counters["channel_enabled"])

    def test_frame_failures_release_exactly_the_acquired_buffers_before_retry(self):
        cases = (
            (7, 0, 5, 0, 0, 0),  # Stale frame beyond advertised FIFO depth.
            (8, 0, 1, 0, 0, 0),  # Wrong output geometry.
            (9, 0, 1, 0, 0, 0),  # Inadequate pool block allocation.
            (10, 0, 1, 1, 0, 0),  # Failed mapping.
            (11, 0, 1, 1, 1, 1),  # Failed cache invalidation.
            (12, 0, 1, 1, 1, 1),  # A reported unmap error is not retried.
            (13, 0, 1, 1, 1, 1),  # Failed frame release reported once.
            (18, 0, 1, 0, 0, 0),  # Offset starting address overruns allocation.
            (19, 0, 1, 0, 0, 0),  # UV plane ends after the backing block.
        )
        for fault, queued, gets, maps, invalidations, unmaps in cases:
            with self.subTest(fault=fault, queued=queued):
                status, reply = self.run_worker(fault=fault, queued=queued)
                self.assert_failure(status, reply, "reading IVPS capture frame", source=(2560, 1440))
                counters = self.counters()
                self.assertEqual((counters["get"], counters["map"], counters["invalidate"], counters["unmap"]),
                                 (gets, maps, invalidations, unmaps))
                self.assertEqual(self.frames, 0)
        status, reply = self.run_worker()
        self.assertEqual(status, 0)
        self.assertEqual(len(consume_worker_reply(reply, frames=1)), 1)


if __name__ == "__main__":
    unittest.main()
