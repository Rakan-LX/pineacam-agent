"""A Station observation slot fed by an externally owned AVC JPEG session."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from io import BytesIO
from threading import Lock
import time

from native.video.maix_avc import JPEG_UNAVAILABLE_CODES, JpegFrame, JpegUnavailable


_SIZE = (640, 360)
_MAX_BYTES = 128 * 1024
_SOF = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                  0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})


def _valid_jpeg(data):
    """Check the coded size before any consumer hands the packet to a decoder."""
    if (type(data) is not bytes or not 4 <= len(data) <= _MAX_BYTES
            or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9")):
        return False
    end = len(data) - 2
    pos = 2
    has_size = False
    while pos < end:
        if data[pos] != 0xFF:
            return False
        while pos < end and data[pos] == 0xFF:
            pos += 1
        if pos + 3 > end:
            return False
        marker = data[pos]
        pos += 1
        size = int.from_bytes(data[pos:pos + 2], "big")
        if marker < 0xC0 or 0xD0 <= marker <= 0xD9 or not 2 <= size <= end - pos:
            return False
        if marker in _SOF:
            if has_size or size < 8 or size != 8 + 3 * data[pos + 7]:
                return False
            width = int.from_bytes(data[pos + 5:pos + 7], "big")
            height = int.from_bytes(data[pos + 3:pos + 5], "big")
            if (width, height) != _SIZE:
                return False
            has_size = True
        if marker == 0xDA:
            return has_size and size >= 8 and size == 6 + 2 * data[pos + 2] and pos + size < end
        pos += size
    return False


@dataclass(frozen=True, slots=True)
class _Frame:
    seq: int
    at: float
    _data: bytes = field(repr=False)
    _generation: object = field(repr=False)

    def jpeg(self):
        return self._data

    def thumbnail(self):
        """Decode on the consumer's thread and return packed 64×36 grayscale."""
        try:
            from PIL import Image
        except (ImportError, OSError):
            raise RuntimeError("jpeg_thumbnail_unavailable") from None
        try:
            with Image.open(BytesIO(self._data), formats=("JPEG",)) as image:
                if image.size != _SIZE:
                    raise ValueError("unexpected JPEG dimensions")
                return image.convert("L").resize((64, 36)).tobytes()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
            raise ValueError("jpeg_thumbnail_decode_failed") from None


class AgentCamera:
    """Keep only the latest accepted JPEG while Station observation is enabled.

    The capture owner enters subscription() around avc_worker.stream(), passing
    receive as jpeg_callback. Station may start before or after that context.
    The clock must use the same monotonic timebase as JpegFrame.at.
    """

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._lock = Lock()
        self._session = None
        self._since = None
        self._closed = False
        self._terminal = False
        self._failure = None
        self._frame = None
        self._generation = object()
        self._seq = 0
        self._last_number = 0
        self._last_at = 0.0

    @property
    def running(self):
        """Whether Station has enabled observation, even while awaiting capture."""
        with self._lock:
            return self._since is not None

    @property
    def error(self):
        with self._lock:
            return self._failure.code if self._failure else None

    @property
    def error_line(self):
        with self._lock:
            return self._failure.line if self._failure else None

    def latest(self):
        with self._lock:
            return self._frame

    def current(self, frame):
        """Check that a sampled frame still belongs to the enabled capture session."""
        with self._lock:
            return isinstance(frame, _Frame) and frame._generation is self._generation

    def start(self):
        while True:
            with self._lock:
                if self._closed:
                    raise RuntimeError("agent camera closed")
                if self._since is not None:
                    return self
                generation = self._generation
            since = self._clock()
            with self._lock:
                if generation is self._generation:
                    self._since = since
                    self._clear_frame()
                    return self

    def pause(self):
        with self._lock:
            self._since = None
            self._clear_frame()

    def close(self):
        with self._lock:
            self._closed = True
            self._since = None
            self._session = None
            self._clear_frame()

    def _clear_frame(self):
        self._frame = None
        self._generation = object()

    @contextmanager
    def subscription(self):
        """Bind a callback to the sole external AVC stream for this context."""
        session = object()
        with self._lock:
            if self._closed:
                raise RuntimeError("agent camera closed")
            if self._session is not None:
                raise RuntimeError("agent camera already has a capture subscription")
            self._session = session
            self._terminal = False
            self._failure = None
            self._last_number = 0
            self._last_at = 0.0
            self._clear_frame()
        try:
            yield lambda update: self._receive(session, update)
        finally:
            with self._lock:
                if self._session is session:
                    self._session = None
                    self._clear_frame()

    def _receive(self, session, update):
        with self._lock:
            if self._session is not session or self._terminal:
                return
            if isinstance(update, JpegUnavailable):
                code, line = update.code, update.line
                if type(code) is not str or code not in JPEG_UNAVAILABLE_CODES:
                    code = "jpeg_unavailable"
                if code != "jpeg_ivps_config_failed" or type(line) is not int or not 1 <= line <= 65535:
                    line = None
                self._failure = JpegUnavailable(code, line)
                self._terminal = True
                self._clear_frame()
                return
            if self._since is None:
                return
            since = self._since
            generation = self._generation

        metadata_valid = (
            isinstance(update, JpegFrame)
            and type(update.number) is int and 0 < update.number < 2**64
            and type(update.at) in (int, float) and 0 < update.at <= 2**64 / 1e9
        )
        if metadata_valid and update.at < since:
            return
        valid = (metadata_valid and update.at <= self._clock()
                 and type(update.width) is int and type(update.height) is int
                 and (update.width, update.height) == _SIZE and _valid_jpeg(update.data))

        with self._lock:
            if generation is not self._generation:
                return
            if metadata_valid and (update.number <= self._last_number or update.at <= self._last_at):
                return
            if not valid:
                self._failure = JpegUnavailable("jpeg_invalid_frame")
                return
            self._last_number, self._last_at = update.number, update.at
            self._seq += 1
            self._frame = _Frame(self._seq, update.at, update.data, generation)
            self._failure = None
