"""Measure a complete 30-second AVC camera window with optional JPEG metadata."""

import argparse
import json
import math
from pathlib import Path
import signal
from statistics import median
import sys
from threading import Event, Lock, Timer
from time import monotonic

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from native.busy import BusyLease, DeviceBusy
from native.video import avc_worker
from native.video.maix_avc import AVCWorkerError, JPEG_UNAVAILABLE_CODES, JpegUnavailable
from tests.probe_avc import ProbeFailure, check_access_unit, release_status
from tests.probe_avc_startup import _BITRATE, _CameraMetrics, _FPS, _report_failure


_WINDOW_SECONDS = 30.0
_STARTUP_SECONDS = 3.0
_CAPTURE_DEADLINE = 33.5
_MAX_SECONDS = 38.0
_JPEG_SIZE = (640, 360)
_JPEG_SOF = frozenset({0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf})


def jpeg_dimensions(data):
    """Inspect markers before SOS and verify the declared dimensions without decoding."""
    if not (isinstance(data, bytes) and 4 <= len(data) <= 128 * 1024
            and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")):
        raise ProbeFailure("invalid JPEG envelope")
    dimensions = None
    pos = 2
    while pos < len(data) - 2:
        if data[pos] != 0xff:
            break
        while pos < len(data) and data[pos] == 0xff:
            pos += 1
        if pos + 3 > len(data):
            break
        marker = data[pos]
        length = int.from_bytes(data[pos + 1:pos + 3], "big")
        if not 2 <= length <= len(data) - pos - 1:
            break
        if marker in _JPEG_SOF:
            if dimensions is not None or length < 11 or data[pos + 3] != 8:
                break
            height = int.from_bytes(data[pos + 4:pos + 6], "big")
            width = int.from_bytes(data[pos + 6:pos + 8], "big")
            components = data[pos + 8]
            if not (width > 0 and height > 0 and 1 <= components <= 4 and length == 8 + 3 * components):
                break
            dimensions = width, height
        elif marker == 0xda and dimensions is not None:
            return dimensions
        elif marker in (0, 0x01, 0xd8, 0xd9, *range(0xd0, 0xd8)):
            break
        pos += 1 + length
    raise ProbeFailure("JPEG frame header not found")


class _IvpsTiming:
    def __init__(self):
        self.read_previous = None
        self.read_max_interval = None
        self.copy_count = 0
        self.copy_total = self.copy_max = 0.
        self.hardware_previous = None
        self.hardware_count = 0
        self.hardware_seq_breaks = 0
        self.hardware_pts_deltas = []

    def observe(self, unit):
        read_at = getattr(unit, "read_return_at", None)
        copy_at = getattr(unit, "copy_done_at", None)
        if (type(read_at) in (float, int) and type(copy_at) in (float, int)
                and 0 < read_at <= copy_at <= unit.capture_at):
            if self.read_previous is not None:
                self.read_max_interval = max(self.read_max_interval or 0., read_at - self.read_previous)
            self.read_previous = read_at
            copy_seconds = copy_at - read_at
            self.copy_count += 1
            self.copy_total += copy_seconds
            self.copy_max = max(self.copy_max, copy_seconds)
        else:
            self.read_previous = None

        seq = getattr(unit, "hardware_sequence", None)
        pts = getattr(unit, "hardware_pts", None)
        if (type(seq) is not int or type(pts) is not int
                or not (0 <= seq < 2**64 and 0 <= pts < 2**64) or seq == pts == 0):
            self.hardware_previous = None
            return
        if self.hardware_previous is not None:
            prior_seq, prior_pts = self.hardware_previous
            self.hardware_seq_breaks += int(seq != (prior_seq + 1) % 2**64)
            self.hardware_pts_deltas.append(pts - prior_pts)
        self.hardware_previous = (seq, pts)
        self.hardware_count += 1

    def summarize(self, frame_count):
        deltas = self.hardware_pts_deltas
        normal_delta = median(deltas) if deltas else None
        nonincreasing = sum(delta <= 0 for delta in deltas)
        late = sum(delta > 1.5 * normal_delta for delta in deltas) if normal_delta and normal_delta > 0 else None
        if self.hardware_seq_breaks or nonincreasing or late:
            status = "discontinuous"
        elif not self.hardware_count:
            status = "unavailable"
        elif frame_count < 2 or len(deltas) != frame_count - 1:
            status = "incomplete"
        else:
            status = "continuous"
        return {
            "ivps_timing_samples": self.copy_count,
            "ivps_read_max_interval_ms": round(self.read_max_interval * 1000, 3)
            if self.read_max_interval is not None else None,
            "ivps_copy_mean_ms": round(self.copy_total * 1000 / self.copy_count, 3)
            if self.copy_count else None,
            "ivps_copy_max_ms": round(self.copy_max * 1000, 3) if self.copy_count else None,
            "hardware_timing_samples": self.hardware_count,
            "hardware_timing_status": status,
            "hardware_sequence_discontinuities": self.hardware_seq_breaks if deltas else None,
            "hardware_pts_nonincreasing_intervals": nonincreasing if deltas else None,
            "hardware_pts_median_interval_ticks": normal_delta,
            "hardware_pts_max_interval_ticks": max(deltas) if deltas else None,
            "hardware_pts_over_1_5x_median": late,
        }


class _AvcWindow:
    def __init__(self, evidence, stop):
        self.evidence = evidence
        self.metrics = _CameraMetrics(evidence)
        self.ivps_timing = _IvpsTiming()
        self.stop = stop
        self.start = self.end = self.boundary = None
        self.second_idr = self.previous_idr = None
        self.post_gop_bytes = self.whole_bytes = 0
        self.maximum_idr_gap = 0
        self.problem = None

    def reject(self, code):
        self.problem = code
        self.stop.set()

    def receive(self, unit):
        if self.stop.is_set():
            return
        evidence = self.evidence
        if (unit.requested_fps != _FPS or not isinstance(unit.device_fps, (int, float))
                or not math.isfinite(unit.device_fps) or abs(unit.device_fps - _FPS) > .5):
            evidence["isp_fps_locked"] = False
            self.reject("camera_lock_unconfirmed")
            return
        evidence["device_fps"] = round(unit.device_fps, 2)
        evidence["isp_fps_locked"] = True
        keyframe = check_access_unit(unit)
        if self.start is None:
            if not keyframe:
                self.reject("first_unit_not_idr")
                return
            self.start = unit.capture_at
            self.end = self.start + _WINDOW_SECONDS
        if unit.capture_at >= self.end:
            # This frame confirms the window ended. Its bytes and any IDR belong
            # to the next window, even when it lands exactly on the boundary.
            capture, encoded_at, captured, encoded = self.metrics.previous
            if (not math.isfinite(unit.capture_at) or not math.isfinite(unit.at)
                    or not 0 < unit.capture_at - capture <= .050 or unit.at <= encoded_at
                    or unit.captured != captured + 1 or unit.encoded != encoded + 1):
                self.reject("nonconsecutive_boundary")
            else:
                self.boundary = unit.capture_at
                self.stop.set()
            return
        problem = self.metrics.receive(unit, keyframe=keyframe)
        if problem is not None:
            self.reject(problem)
            return
        self.ivps_timing.observe(unit)
        self.whole_bytes += len(unit.data)
        if keyframe:
            if self.previous_idr is not None:
                self.maximum_idr_gap = max(self.maximum_idr_gap, unit.encoded - self.previous_idr)
                if self.second_idr is None:
                    self.second_idr = unit.capture_at
            self.previous_idr = unit.encoded
        if self.second_idr is not None:
            self.post_gop_bytes += len(unit.data)

    def finish(self):
        timing = self.ivps_timing.summarize(self.evidence["frames"])
        self.evidence.update(timing)
        if self.problem is not None:
            return self.problem
        if self.boundary is None:
            return "incomplete_camera_window"
        problem = self.metrics.failure()
        self.evidence.update(
            window_seconds=_WINDOW_SECONDS, window_bytes=self.whole_bytes,
            window_bitrate_bps=round(self.whole_bytes * 8 / _WINDOW_SECONDS),
            startup_gop_seconds=None, post_startup_gop_bytes=None, post_startup_gop_bitrate_bps=None,
            maximum_idr_gap_frames=self.maximum_idr_gap,
        )
        if self.second_idr is None:
            return problem or "second_idr_missing"
        post_seconds = self.end - self.second_idr
        self.evidence.update(
            startup_gop_seconds=round(self.second_idr - self.start, 4),
            post_startup_gop_seconds=round(post_seconds, 4),
            post_startup_gop_bytes=self.post_gop_bytes,
            post_startup_gop_bitrate_bps=round(self.post_gop_bytes * 8 / post_seconds),
        )
        if max(self.maximum_idr_gap, self.metrics.previous[3] - self.previous_idr) > _FPS:
            return problem or "keyframe_interval_exceeded"
        if timing["hardware_timing_status"] == "discontinuous":
            return problem or "hardware_timing_discontinuity"
        return problem


class _JpegWindow:
    def __init__(self):
        self.lock = Lock()
        self.stamps = []
        self.problem = self.failure_line = None

    def receive(self, item):
        # The JPEG callback can run on an independent thread. Keep only numbers.
        with self.lock:
            if self.problem is not None:
                return
            if isinstance(item, JpegUnavailable):
                code = item.code
                self.problem = (code if type(code) is str and code in JPEG_UNAVAILABLE_CODES
                                else "jpeg_unavailable")
                if (self.problem == "jpeg_ivps_config_failed" and type(item.line) is int
                        and 1 <= item.line <= 65535):
                    self.failure_line = item.line
                return
            if len(self.stamps) >= 128:
                self.problem = "jpeg_sample_overrun"
                return
            data = getattr(item, "data", None)
            if data is None:
                self.problem = "jpeg_unavailable"
                return
            try:
                dimensions = jpeg_dimensions(data)
            except ProbeFailure:
                self.problem = "invalid_jpeg_header"
                return
            if dimensions != _JPEG_SIZE or dimensions != (item.width, item.height):
                self.problem = "jpeg_resolution_mismatch"
                return
            if (type(item.number) is not int or not 0 <= item.number < 2**64
                    or not math.isfinite(item.at)):
                self.problem = "invalid_jpeg_timing"
                return
            self.stamps.append((item.at, item.number))

    def finish(self, start, end):
        with self.lock:
            stamps = [value for value in self.stamps if start is not None and start <= value[0] < end]
            problem = self.problem
            failure_line = self.failure_line
        report = {"target_fps": 1, "width": _JPEG_SIZE[0], "height": _JPEG_SIZE[1],
                  "frames": len(stamps), "actual_fps": None, "max_interval_ms": None}
        pairs = list(zip(stamps, stamps[1:]))
        if pairs and problem is None:
            intervals = [after[0] - before[0] for before, after in pairs]
            span = stamps[-1][0] - stamps[0][0]
            if min(intervals) <= 0 or any(after[1] != before[1] + 1 for before, after in pairs):
                problem = "nonconsecutive_jpeg_frames"
            else:
                rate = (len(stamps) - 1) / span
                report.update(actual_fps=round(rate, 3), max_interval_ms=round(max(intervals) * 1000, 2))
                if not .9 <= rate <= 1.1 or max(intervals) > 1.5:
                    problem = "jpeg_cadence_out_of_range"
        if len(stamps) < 27 and problem is None:
            problem = "insufficient_jpeg_frames"
        report.update(status="failed" if problem else "passed", error=problem, line=failure_line)
        return report


def probe_session(*, jpeg, stop):
    started = monotonic()
    lease = BusyLease(device="camera")
    evidence = {
        "status": "failed", "input": "camera", "target_fps": _FPS, "frames": 0,
        "isp_fps_locked": None, "busy_acquired": False, "busy_released": None,
        "camera_error_code": None, "camera_error_kind": None, "camera_error_stage": None,
        "camera_error_line": None, "camera_error_signal": None,
    }
    avc = _AvcWindow(evidence, stop)
    secondary = _JpegWindow() if jpeg else None
    try:
        with lease:
            evidence["busy_acquired"] = True
            timer = Timer(max(0., _CAPTURE_DEADLINE - (monotonic() - started)), stop.set)
            options = {"jpeg_callback": secondary.receive} if secondary is not None else {}
            timer.start()
            try:
                avc_worker.stream(stop, avc.receive, fps=_FPS, bitrate=_BITRATE, gop=_FPS,
                                  startup_timeout=_STARTUP_SECONDS, **options)
            finally:
                timer.cancel()
                timer.join()
    except DeviceBusy:
        evidence["camera_error_code"] = "device_busy"
    except AVCWorkerError as error:
        _report_failure(evidence, error)
    except ProbeFailure:
        evidence["camera_error_code"] = "invalid_access_unit"
    except Exception:
        evidence["camera_error_code"] = "session_probe_failed"
    finally:
        if evidence["busy_acquired"]:
            try:
                evidence["busy_released"] = release_status(lease)
            except OSError:
                evidence["busy_released"] = False
    elapsed = monotonic() - started
    evidence["elapsed_seconds"] = round(elapsed, 3)
    sample_problem = avc.finish()
    if evidence["camera_error_code"] is None:
        evidence["camera_error_code"] = sample_problem
        if elapsed > _MAX_SECONDS:
            evidence["camera_error_code"] = evidence["camera_error_code"] or "session_deadline"
        if not evidence["busy_released"]:
            evidence["camera_error_code"] = evidence["camera_error_code"] or "busy_release_failed"
    if secondary is not None:
        evidence["jpeg"] = secondary.finish(avc.start, avc.end)
    if evidence["camera_error_code"] is None and (secondary is None or evidence["jpeg"]["status"] == "passed"):
        evidence["status"] = "passed"
    return evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--camera-avc", action="store_true")
    source.add_argument("--camera-avc-jpeg", action="store_true")
    args = parser.parse_args(argv)
    stop = Event()

    def interrupt(*_):
        stop.set()

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        evidence = probe_session(jpeg=args.camera_avc_jpeg, stop=stop)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    print(json.dumps(evidence, sort_keys=True))
    return 0 if evidence["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
