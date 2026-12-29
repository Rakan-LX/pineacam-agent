"""Offline checks of the 30-second camera sessions with mock callbacks."""

from contextlib import redirect_stderr
from functools import partial
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from native.busy import BusyLease
from native.video.maix_avc import JpegUnavailable
from tests import probe_avc_session as session
from tests.test_avc_ivps import _DELTA, _HD, _IDR


def _jpeg(width=640, height=360):
    # A structural JPEG fixture. No encoded picture is needed for marker parsing.
    return (
        b"\xff\xd8\xff\xe0\x00\x04\x00\x00\xff\xc0\x00\x0b\x08"
        + height.to_bytes(2, "big") + width.to_bytes(2, "big")
        + b"\x01\x01\x11\x00\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\xff\xd9"
    )


class SessionTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.busy = root / "busy"
        self.enterContext(patch.object(session, "BusyLease", partial(BusyLease, self.busy)))

    def test_explicit_camera_mode_required(self):
        with patch.object(session.avc_worker, "stream") as stream, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as refused:
                session.main([])
        self.assertEqual(refused.exception.code, 2)
        stream.assert_not_called()

    def run_session(self, *, jpeg=False, jpeg_payload=None, jpeg_interval=1.,
                    cut_short=False, gap_at=None, jpeg_error=None, hardware=None):
        def scripted(stop, publish, **options):
            self.assertTrue(self.busy.exists())
            jpeg_publish = options.get("jpeg_callback")
            self.assertEqual(jpeg_publish is not None, jpeg)
            if jpeg_publish is not None and jpeg_error is not None:
                jpeg_publish(jpeg_error)
            elif jpeg_publish is not None:
                for index in range(32):
                    jpeg_publish(SimpleNamespace(
                        width=640, height=360, at=100 + index * jpeg_interval, number=index + 1,
                        data=_jpeg() if jpeg_payload is None else jpeg_payload,
                    ))
            last = 700 if cut_short else 902
            for index in range(last):
                stamp = 100 + index / 30
                if gap_at is not None and index >= gap_at:
                    stamp += .021
                idr = index % 30 == 0
                data = _DELTA
                if idr:
                    data = _HD + _IDR + (b"\xde" * 300 if index == 0 else b"")
                metrics = {}
                if hardware is not None:
                    skip = int(hardware == "gap" and index >= 300)
                    metrics = {
                        "read_return_at": stamp - .002, "copy_done_at": stamp - .001,
                        "hardware_sequence": index + skip, "hardware_pts": 1 + (index + skip) * 33333,
                    }
                publish(SimpleNamespace(
                    source_width=2560, source_height=1440, data=data, keyframe=idr,
                    requested_fps=30, device_fps=30., capture_at=stamp, at=stamp + .004,
                    captured=index + 2, encoded=index + 1, encode_seconds=.004, **metrics,
                ))
                if stop.is_set():
                    return
        with patch.object(session.avc_worker, "stream", scripted):
            result = session.probe_session(jpeg=jpeg, stop=Event())
        self.assertTrue(result["busy_acquired"])
        self.assertTrue(result["busy_released"])
        self.assertFalse(self.busy.exists())
        return result

    def test_half_open_window_excludes_terminal_idr_and_removes_first_gop(self):
        first = len(_HD + _IDR) + 300 + 29 * len(_DELTA)
        each = len(_HD + _IDR) + 29 * len(_DELTA)
        result = self.run_session()
        self.assertEqual(result["status"], "passed")
        self.assertEqual((result["window_seconds"], result["frames"], result["keyframes"]), (30., 900, 30))
        self.assertEqual((result["startup_gop_seconds"], result["post_startup_gop_seconds"]), (1., 29.))
        self.assertEqual(result["window_bytes"], first + 29 * each)
        self.assertEqual(result["window_bitrate_bps"], round((first + 29 * each) * 8 / 30.))
        self.assertEqual(result["post_startup_gop_bitrate_bps"], each * 8)
        self.assertEqual(result["maximum_idr_gap_frames"], 30)
        self.assertNotIn("jpeg", result)

    def test_jpeg_probe_reads_actual_dimensions_and_preserves_primary_metrics(self):
        result = self.run_session(jpeg=True)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["jpeg"], {
            "target_fps": 1, "width": 640, "height": 360, "frames": 30, "actual_fps": 1.,
            "max_interval_ms": 1000., "status": "passed", "error": None, "line": None,
        })
        mismatch = self.run_session(jpeg=True, jpeg_payload=_jpeg(width=320, height=240))
        self.assertEqual(mismatch["status"], "failed")
        self.assertEqual(mismatch["jpeg"]["error"], "jpeg_resolution_mismatch")
        self.assertIsNone(mismatch["camera_error_code"])
        self.assertEqual(mismatch["frames"], 900)
        self.assertEqual(mismatch["window_bitrate_bps"], result["window_bitrate_bps"])

    def test_complete_window_keeps_both_bitrates_despite_single_slow_interval(self):
        result = self.run_session(gap_at=300)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["camera_error_code"], "capture_interval_exceeded")
        self.assertEqual(result["capture_intervals_over_50ms"], 1)
        self.assertEqual((result["window_seconds"], result["frames"]), (30., 900))
        self.assertGreater(result["window_bitrate_bps"], 0)
        self.assertGreater(result["post_startup_gop_bitrate_bps"], 0)

    def test_ivps_deadline_distinguishes_driver_timing_and_software_jitter(self):
        old = self.run_session()
        self.assertEqual(old["hardware_timing_status"], "unavailable")
        self.assertIsNone(old["hardware_sequence_discontinuities"])
        self.assertIsNone(old["ivps_copy_max_ms"])

        software = self.run_session(gap_at=300, hardware="continuous")
        self.assertEqual(software["camera_error_code"], "capture_interval_exceeded")
        self.assertEqual(software["hardware_timing_status"], "continuous")
        self.assertEqual(software["hardware_timing_samples"], software["frames"])
        self.assertEqual(software["hardware_sequence_discontinuities"], 0)
        self.assertEqual(software["hardware_pts_max_interval_ticks"], 33333)
        self.assertEqual(software["ivps_copy_mean_ms"], 1.)

        skipped = self.run_session(hardware="gap")
        self.assertEqual(skipped["capture_intervals_over_50ms"], 0)
        self.assertEqual(skipped["camera_error_code"], "hardware_timing_discontinuity")
        self.assertEqual(skipped["hardware_sequence_discontinuities"], 1)
        self.assertEqual(skipped["hardware_pts_over_1_5x_median"], 1)
        self.assertEqual(skipped["hardware_pts_max_interval_ticks"], 66666)
        self.assertGreater(skipped["window_bitrate_bps"], 0)

    def test_jpeg_failure_exposes_only_safe_code_and_ivps_line(self):
        cases = (
            (JpegUnavailable("jpeg_ivps_config_failed", 234), "jpeg_ivps_config_failed", 234),
            (JpegUnavailable("jpeg_encoder_unavailable", 234), "jpeg_encoder_unavailable", None),
            (JpegUnavailable("jpeg_ivps_config_failed", 70000), "jpeg_ivps_config_failed", None),
            (JpegUnavailable("jpeg_ivps_config_failed", True), "jpeg_ivps_config_failed", None),
            (JpegUnavailable("private SDK message", 123), "jpeg_unavailable", None),
        )
        for notice, expected_code, expected_line in cases:
            with self.subTest(notice=notice):
                result = self.run_session(jpeg=True, jpeg_error=notice)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["jpeg"]["error"], expected_code)
                self.assertEqual(result["jpeg"]["line"], expected_line)
                self.assertIsNone(result["camera_error_code"])
                self.assertEqual(result["frames"], 900)
                self.assertNotIn("private SDK message", repr(result))

    def test_jpeg_slow_or_primary_partial_fail_independently(self):
        slow = self.run_session(jpeg=True, jpeg_interval=1.2)
        self.assertEqual(slow["jpeg"]["error"], "jpeg_cadence_out_of_range")
        self.assertEqual(slow["frames"], 900)
        abbreviated = self.run_session(cut_short=True)
        self.assertEqual(abbreviated["status"], "failed")
        self.assertEqual(abbreviated["camera_error_code"], "incomplete_camera_window")
        self.assertNotIn("window_bitrate_bps", abbreviated)


if __name__ == "__main__":
    unittest.main()
