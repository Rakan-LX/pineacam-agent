"""A shared QVGA RGB stream and demand-driven JPEG snapshots."""

from dataclasses import dataclass, field
import threading

from native.busy import BUSY_PATH
from native.camera.jpeg import encode
from native.stream import Capture


WIDTH, HEIGHT = 320, 240
RGB_BYTES = WIDTH * HEIGHT * 3


@dataclass(frozen=True, slots=True)
class Frame:
    seq: int
    at: float
    rgb: bytes
    _jpeg: bytes | None = field(default=None, init=False, repr=False, compare=False)
    _lock: object = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def jpeg(self):
        """Encode the full frame once, on the consumer's thread."""
        with self._lock:
            if self._jpeg is None:
                object.__setattr__(self, "_jpeg", encode(self.rgb, WIDTH, HEIGHT))
            return self._jpeg


class Camera(Capture):
    _device = "camera"
    _supports_jpeg = True
    _record_capacity = 4

    def __init__(self, *, hardware=False, on_record=None, busy_path=BUSY_PATH):
        super().__init__(hardware=hardware, on_record=on_record, busy_path=busy_path)

    def publish(self, rgb, at=None):
        """Inject one packed RGB888 frame when using the synthetic backend."""
        run = self._synthetic()
        if not isinstance(rgb, bytes) or len(rgb) != RGB_BYTES:
            raise ValueError("expected 320×240 packed RGB888 bytes")
        return run.publish(Frame, at, rgb)

    def snapshot(self):
        frame = self.latest()
        return None if frame is None else frame.jpeg()

    def _capture(self, run):
        from native.camera.worker import capture

        capture(run.stop, lambda at, rgb: run.publish(Frame, at, rgb))

    @staticmethod
    def _record_frame(frame):
        return frame.rgb
