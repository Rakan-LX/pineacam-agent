"""Optional SpeexDSP echo cancellation for aligned 20 ms PCM frames."""

from ctypes import c_char_p, c_int, c_void_p, create_string_buffer
from threading import Lock
from weakref import finalize

from native import load

_lib = load("echo")
if _lib is not None and not all(hasattr(_lib, name) for name in (
        "echo_create", "echo_process", "echo_destroy")):
    _lib = None
if _lib is not None:
    _lib.echo_create.argtypes = []
    _lib.echo_create.restype = c_void_p
    _lib.echo_process.argtypes = [c_void_p, c_char_p, c_char_p, c_char_p]
    _lib.echo_process.restype = c_int
    _lib.echo_destroy.argtypes = [c_void_p]
    _lib.echo_destroy.restype = None

AVAILABLE = _lib is not None
FRAME_BYTES = 960 * 2


class Echo:
    """One stream of mic and speaker PCM. Use a fresh instance after a seek."""

    def __init__(self):
        if _lib is None:
            raise RuntimeError("native echo cancellation is unavailable")
        self._lock = Lock()
        self._state = _lib.echo_create()
        if not self._state:
            raise RuntimeError("could not initialize echo cancellation")
        self._process = _lib.echo_process
        self._destroy = finalize(self, _lib.echo_destroy, self._state)

    def process(self, mic, reference):
        """Return cleaned PCM and whether to run VAD on it.

        Both inputs are 20 ms of 48 kHz signed mono PCM16LE. Supply the
        speaker samples played during this mic frame (zeros for silence).
        Call with consecutive frames so acoustic delay stays causal.
        """
        if not isinstance(mic, (bytes, bytearray)) or not isinstance(
                reference, (bytes, bytearray)):
            raise TypeError("mic and reference must be PCM bytes")
        mic, reference = bytes(mic), bytes(reference)
        if len(mic) != FRAME_BYTES or len(reference) != FRAME_BYTES:
            raise ValueError("echo cancellation needs two 20 ms PCM frames")
        with self._lock:
            if not self._destroy.alive:
                raise RuntimeError("echo cancellation is closed")
            out = create_string_buffer(FRAME_BYTES)
            eligible = self._process(self._state, mic, reference, out)
        return out.raw, bool(eligible)

    def close(self):
        with self._lock:
            self._destroy()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
