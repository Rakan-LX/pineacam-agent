"""Public data types for the isolated MaixCAM2 C++ video engine."""

from dataclasses import dataclass


MAX_AU_BYTES = 4 * 1024 * 1024
JPEG_UNAVAILABLE_CODES = frozenset({
    "jpeg_capture_failed", "jpeg_encode_failed",
    "jpeg_encoder_unavailable", "jpeg_frame_timeout", "jpeg_get_stream_failed",
    "jpeg_invalid_frame", "jpeg_invalid_response", "jpeg_invalid_stream", "jpeg_ivps_config_failed",
    "jpeg_transport_unavailable", "jpeg_unsupported", "jpeg_worker_exited",
})

AVC_FAILURE_KINDS = (
    "Exception", "ImportError", "AVCWorkerError", "TypeError",
    "ValueError", "OSError", "RuntimeError",
)
AVC_STAGES = (
    "worker", "initializing or running encoder", "capturing a frame",
    "preparing synthetic input", "normalizing H.264", "decoding H.264",
    "locking camera frame rate", "verifying camera read cadence",
    "opening camera", "reading initial ISP AE parameters",
    "applying fixed ISP timing", "reading back ISP AE parameters",
    "checking configured camera frame rate", "reading initial camera frames",
    "starting encoder", "encoding initial camera frames",
    "checking native VIN source", "configuring IVPS capture channel",
    "reading IVPS capture frame", "preparing JPEG preview channel",
    "starting JPEG preview", "configuring primary IVPS OSD", "updating primary IVPS OSD",
)
AVC_EXIT_SIGNALS = frozenset({
    "SIGABRT", "SIGALRM", "SIGBUS", "SIGFPE", "SIGHUP", "SIGILL",
    "SIGINT", "SIGKILL", "SIGPIPE", "SIGQUIT", "SIGSEGV", "SIGSYS",
    "SIGTERM", "SIGTRAP", "SIGXCPU", "SIGXFSZ",
})
_DIAGNOSTIC_CODES = frozenset({
    "avc_error", "avc_library_unavailable", "board_required", "decode_failed",
    "encode_failed", "invalid_decode_result", "invalid_packet_size",
    "invalid_worker_response", "launch_failed", "maix_unavailable", "reap_timeout",
    "request_failed", "response_timeout", "source_open_failed",
    "worker_disconnected", "worker_exited",
})
_DIAGNOSTIC_KINDS = frozenset((*AVC_FAILURE_KINDS, "ProcessExit", "ProcessSignal", "TimeoutError"))
_DIAGNOSTIC_STAGES = frozenset((*AVC_STAGES, "streaming access units"))


@dataclass(frozen=True, slots=True)
class AccessUnit:
    at: float
    data: bytes
    keyframe: bool
    captured: int
    encoded: int
    encode_seconds: float
    capture_at: float
    device_fps: float | None
    requested_fps: int
    source_width: int | None = None
    source_height: int | None = None
    read_return_at: float | None = None
    copy_done_at: float | None = None
    hardware_sequence: int | None = None
    hardware_pts: int | None = None


@dataclass(frozen=True, slots=True)
class DecodeResult:
    frames: int
    width: int
    height: int
    seconds: float
    pixel_format: str | None = None


@dataclass(frozen=True, slots=True)
class JpegFrame:
    at: float
    number: int
    width: int
    height: int
    data: bytes


@dataclass(frozen=True, slots=True)
class JpegUnavailable:
    code: str
    line: int | None = None


class AVCWorkerError(RuntimeError):
    def __init__(self, message, *, code="avc_error", kind=None, step=None, line=None,
                 signal=None, last_stage=None, source_width=None, source_height=None):
        super().__init__(message)
        self.code = code
        self.kind = kind
        self.step = step
        self.line = line
        self.signal = signal
        self.last_stage = last_stage
        self.source_width = source_width
        self.source_height = source_height

    def diagnostics(self):
        """Return fixed diagnostic labels and an optional protocol source line."""
        step = _allowed(self.step, _DIAGNOSTIC_STAGES)
        details = {
            "code": _allowed(self.code, _DIAGNOSTIC_CODES) or "avc_error",
            "kind": _allowed(self.kind, _DIAGNOSTIC_KINDS),
            "step": step or _allowed(self.last_stage, _DIAGNOSTIC_STAGES),
            "line": (self.line if step and type(self.line) is int
                     and 1 <= self.line <= 65535 else None),
            "signal": _allowed(self.signal, AVC_EXIT_SIGNALS),
        }
        if valid_vin_size(self.source_width, self.source_height):
            details.update(source_width=self.source_width, source_height=self.source_height)
        return details


def valid_vin_size(width, height):
    return all(type(size) is int and 64 <= size <= 16384 and size % 2 == 0
               for size in (width, height))


def _allowed(label, choices):
    return label if type(label) is str and label in choices else None
