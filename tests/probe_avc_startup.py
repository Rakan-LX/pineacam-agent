"""Report AVC startup or short camera metrics without displaying or retaining a frame."""

import argparse
import json
import math
from pathlib import Path
import re
import sys
from threading import Event, Timer
from time import monotonic

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from native.busy import BusyLease, DeviceBusy
from native.video import avc_worker
from native.video.maix_avc import AVCWorkerError
from tests.probe_avc import ProbeFailure, check_access_unit, release_status


_ACQUISITION_SECONDS = 3.0
_MAX_SECONDS = 8.0
_METRICS_COLLECT_SECONDS = 5.2
_METRICS_MAX_SECONDS = 10.0
_METRICS_SAMPLE_SECONDS = 3.0
_FPS = 30
_BITRATE = 4_000_000


_ANNEX_B_START = re.compile(rb"\x00\x00(?:\x00)?\x01")
_HIGH_PROFILES = frozenset({44, 83, 86, 100, 110, 118, 122, 128, 134, 135, 138, 139, 144, 244})
_EXPECTED_SIZE = (1920, 1080)


class _Bits:
    def __init__(self, data):
        self.data = data
        self.position = 0

    def read(self, count=1):
        if self.position + count > len(self.data) * 8:
            raise ProbeFailure("truncated SPS")
        value = 0
        for _ in range(count):
            byte, offset = divmod(self.position, 8)
            value = (value << 1) | ((self.data[byte] >> (7 - offset)) & 1)
            self.position += 1
        return value

    def ue(self):
        zeros = 0
        while self.read() == 0:
            zeros += 1
            if zeros > 31:
                raise ProbeFailure("invalid SPS Exp-Golomb code")
        return (1 << zeros) - 1 + self.read(zeros)

    def se(self):
        code = self.ue()
        return (code + 1) // 2 if code & 1 else -(code // 2)


def _sps_dimensions(data):
    starts = _ANNEX_B_START.finditer(data)
    current = next(starts, None)
    while current is not None:
        following = next(starts, None)
        end = following.start() if following is not None else len(data)
        if current.end() < end and data[current.end()] & 31 == 7:
            payload = data[current.end() + 1:end]
            break
        current = following
    else:
        raise ProbeFailure("missing SPS")

    # Only the sequence header is needed. No encoded pictures are retained or decoded.
    bits = _Bits(payload[:1024].replace(b"\0\0\3", b"\0\0"))
    profile = bits.read(8)
    bits.read(16)
    bits.ue()
    chroma, separate_plane = 1, 0
    if profile in _HIGH_PROFILES:
        chroma = bits.ue()
        if chroma > 3:
            raise ProbeFailure("invalid SPS chroma format")
        separate_plane = bits.read() if chroma == 3 else 0
        bits.ue()
        bits.ue()
        bits.read()
        if bits.read():
            for index in range(12 if chroma == 3 else 8):
                if bits.read():
                    last = current_scale = 8
                    for _ in range(16 if index < 6 else 64):
                        if current_scale:
                            current_scale = (last + bits.se()) % 256
                        last = current_scale or last

    bits.ue()
    order = bits.ue()
    if order == 0:
        bits.ue()
    elif order == 1:
        bits.read()
        bits.se()
        bits.se()
        cycle = bits.ue()
        if cycle > 255:
            raise ProbeFailure("invalid SPS picture order")
        for _ in range(cycle):
            bits.se()
    elif order != 2:
        raise ProbeFailure("invalid SPS picture order")
    bits.ue()
    bits.read()
    coded_width = 16 * (bits.ue() + 1)
    height_in_units = bits.ue() + 1
    progressive = bits.read()
    if not progressive:
        bits.read()
    field_factor = 2 - progressive
    coded_height = 16 * height_in_units * field_factor
    bits.read()
    crop_x, crop_y = ((1, 1), (2, 2), (2, 1), (1, 1))[chroma if not separate_plane else 0]
    left, right, top, bottom = (bits.ue() for _ in range(4)) if bits.read() else (0, 0, 0, 0)
    width = coded_width - (left + right) * crop_x
    height = coded_height - (top + bottom) * crop_y * field_factor
    if not 0 < width <= 8192 or not 0 < height <= 8192:
        raise ProbeFailure("invalid SPS display dimensions")
    return width, height


class _CameraMetrics:
    def __init__(self, evidence):
        self.evidence = evidence
        self.evidence.update(
            source_width=None, source_height=None, width=None, height=None,
            captured_fps=None, encoded_fps=None, max_capture_interval_ms=None,
            capture_intervals_over_50ms=0, keyframes=0, sample_seconds=0,
            requested_bitrate_bps=_BITRATE, stream_bitrate_bps=None,
        )
        self.first = self.previous = None
        self.total_bytes = self.max_interval = 0

    def receive(self, unit, *, keyframe):
        evidence = self.evidence
        width, height = getattr(unit, "source_width", None), getattr(unit, "source_height", None)
        if type(width) is not int or type(height) is not int or not (0 < width <= 8192 and 0 < height <= 8192):
            return "source_resolution_unverified"
        evidence.update(source_width=width, source_height=height)
        if width < _EXPECTED_SIZE[0] or height < _EXPECTED_SIZE[1]:
            return "source_resolution_unverified"
        if keyframe:
            evidence["width"], evidence["height"] = _sps_dimensions(unit.data)
            if (evidence["width"], evidence["height"]) != _EXPECTED_SIZE:
                return "encoded_resolution_mismatch"
            evidence["keyframes"] += 1

        capture, encoded_at, captured, encoded = sample = (unit.capture_at, unit.at, unit.captured, unit.encoded)
        if (not all(math.isfinite(value) for value in (capture, encoded_at, unit.encode_seconds))
                or capture > encoded_at or unit.encode_seconds < 0
                or not 0 < encoded <= captured):
            return "invalid_stream_timing"
        if self.first is None:
            self.first = sample
        if self.previous is not None:
            last_capture, last_at, last_captured, last_encoded = self.previous
            interval = capture - last_capture
            if interval <= 0 or encoded_at <= last_at or captured != last_captured + 1 or encoded != last_encoded + 1:
                return "nonconsecutive_frames"
            self.max_interval = max(self.max_interval, interval)
            evidence["max_capture_interval_ms"] = round(1000 * self.max_interval, 2)
            evidence["capture_intervals_over_50ms"] += int(interval > .050)
        self.previous = sample
        evidence["frames"] += 1
        self.total_bytes += len(unit.data)
        captured_span = capture - self.first[0]
        if captured_span > 0:
            capture_fps = (captured - self.first[2]) / captured_span
            encoded_fps = (encoded - self.first[3]) / (encoded_at - self.first[1])
            evidence.update(
                sample_seconds=round(captured_span, 3), captured_fps=round(capture_fps, 2),
                encoded_fps=round(encoded_fps, 2),
                stream_bitrate_bps=round(self.total_bytes * 8 / (captured_span + 1 / capture_fps)),
            )
        return None

    def complete(self):
        return self.first is not None and self.previous[0] - self.first[0] >= _METRICS_SAMPLE_SECONDS - 1e-6

    def failure(self):
        if not self.complete():
            return "insufficient_sample"
        if not (28.5 <= self.evidence["captured_fps"] <= 31.5 and 28.5 <= self.evidence["encoded_fps"] <= 31.5):
            return "cadence_out_of_range"
        if self.evidence["capture_intervals_over_50ms"]:
            return "capture_interval_exceeded"
        if self.evidence["keyframes"] < 3:
            return "insufficient_keyframes"
        return None


def _report_failure(evidence, error):
    diagnosis = error.diagnostics()
    for key in ("code", "kind", "line", "signal"):
        evidence[f"camera_error_{key}"] = diagnosis[key]
    stage = evidence["camera_error_stage"] = diagnosis["step"]
    if evidence["input"] != "camera":
        return
    if "source_width" in diagnosis:
        evidence.update(source_width=diagnosis["source_width"], source_height=diagnosis["source_height"])
    if stage in {
        "locking camera frame rate", "reading initial ISP AE parameters",
        "applying fixed ISP timing", "reading back ISP AE parameters",
        "checking configured camera frame rate",
    }:
        evidence["isp_fps_locked"] = False
    elif stage in {
        "verifying camera read cadence", "starting encoder", "reading initial camera frames",
        "encoding initial camera frames", "checking native VIN source",
        "configuring IVPS capture channel", "reading IVPS capture frame",
    }:
        evidence["isp_fps_locked"] = True


def probe(*, synthetic, metrics=False):
    """Acquire only AVC and stop after the requested bounded camera sample."""
    start = monotonic()
    lease = BusyLease(device="avc_encoder" if synthetic else "camera")
    stop = Event()
    evidence = {
        "status": "failed", "input": "synthetic" if synthetic else "camera", "target_fps": _FPS,
        "frames": 0, "device_fps": None, "isp_fps_locked": None,
        "busy_acquired": False, "busy_released": None,
        "camera_error_code": None, "camera_error_kind": None,
        "camera_error_stage": None, "camera_error_line": None, "camera_error_signal": None,
    }

    sample = _CameraMetrics(evidence) if metrics else None

    def receive(unit):
        if stop.is_set():
            return
        if sample is None:
            stop.set()
        keyframe = check_access_unit(unit)
        if not evidence["frames"] and not keyframe:
            raise ProbeFailure("first access unit must be an IDR")
        if not synthetic:
            evidence["isp_fps_locked"] = (
                unit.requested_fps == _FPS and type(unit.device_fps) in (float, int)
                and math.isfinite(unit.device_fps) and abs(unit.device_fps - _FPS) <= .5
            )
            if not evidence["isp_fps_locked"]:
                raise ProbeFailure("camera did not confirm the fixed frame rate")
            evidence["device_fps"] = round(unit.device_fps, 2)
        if not evidence["frames"]:
            evidence["first_frame_seconds"] = round(monotonic() - start, 3)
        if sample is None:
            evidence["frames"] = 1
        else:
            error = sample.receive(unit, keyframe=keyframe)
            if error is not None or sample.complete():
                evidence["camera_error_code"] = error
                stop.set()

    try:
        with lease:
            evidence["busy_acquired"] = True
            remaining = _ACQUISITION_SECONDS - (monotonic() - start)
            if remaining <= 0:
                raise AVCWorkerError("first access unit deadline expired", code="response_timeout",
                                     kind="TimeoutError", step="worker")
            # The worker reports its last checkpoint on timeout and then closes
            # the socket and reaps the child before this lease is released.
            timer = None
            if metrics:
                collect_remaining = max(0., _METRICS_COLLECT_SECONDS - (monotonic() - start))
                timer = Timer(collect_remaining, stop.set)
                timer.start()
            try:
                avc_worker.stream(stop, receive, fps=_FPS, bitrate=_BITRATE, gop=_FPS,
                                  synthetic=synthetic, startup_timeout=remaining)
            finally:
                if timer is not None:
                    timer.cancel()
                    timer.join()
    except DeviceBusy:
        evidence["camera_error_code"] = "device_busy"
    except AVCWorkerError as error:
        _report_failure(evidence, error)
    except ProbeFailure:
        evidence["camera_error_code"] = "invalid_access_unit"
    except Exception:
        evidence["camera_error_code"] = "startup_probe_failed"
    finally:
        if evidence["busy_acquired"]:
            try:
                evidence["busy_released"] = release_status(lease)
            except OSError:
                evidence["busy_released"] = False

    elapsed = monotonic() - start
    evidence["elapsed_seconds"] = round(elapsed, 3)
    if evidence["camera_error_code"] is None:
        if elapsed > (_METRICS_MAX_SECONDS if metrics else _MAX_SECONDS):
            evidence["camera_error_code"] = "startup_deadline"
        elif not evidence["busy_released"]:
            evidence["camera_error_code"] = "busy_release_failed"
        elif sample is not None:
            evidence["camera_error_code"] = sample.failure()
        elif not evidence["frames"]:
            evidence["camera_error_code"] = "worker_exited"
        if evidence["camera_error_code"] is None:
            evidence["status"] = "passed"
    return evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--camera-first-frame", action="store_true")
    source.add_argument("--camera-metrics", action="store_true")
    source.add_argument("--synthetic", action="store_true")
    args = parser.parse_args(argv)
    result = probe(synthetic=args.synthetic, metrics=args.camera_metrics)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
