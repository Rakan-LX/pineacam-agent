"""Optional PCM kernels and the corresponding NumPy implementations."""

from ctypes import POINTER, c_char_p, c_double, c_int, c_size_t, create_string_buffer
from functools import lru_cache

from native import load

_lib = load("audio")
if _lib is not None and not all(hasattr(_lib, name) for name in (
        "audio_extract_left", "audio_prepare_vad", "audio_speech_copy")):
    _lib = None
if _lib is not None:
    _lib.audio_extract_left.argtypes = [c_char_p, c_size_t, c_char_p]
    _lib.audio_extract_left.restype = None
    _lib.audio_prepare_vad.argtypes = [c_char_p, c_size_t, c_char_p]
    _lib.audio_prepare_vad.restype = c_int
    _lib.audio_speech_copy.argtypes = [c_char_p, c_size_t, POINTER(c_double), c_char_p]
    _lib.audio_speech_copy.restype = None


AVAILABLE = _lib is not None


def mono_python(block):
    import numpy as np

    stereo = np.frombuffer(block, dtype="<i4").reshape(-1, 2)
    return (stereo[:, 0] >> 16).astype("<i2").tobytes()


def extract_left(block):
    if _lib is None or not isinstance(block, (bytes, bytearray)) or len(block) % 8:
        return mono_python(block)
    out = create_string_buffer(len(block) // 4)
    _lib.audio_extract_left(bytes(block), len(block) // 8, out)
    return out.raw


def vad_python(block):
    import numpy as np

    samples = np.frombuffer(block, dtype="<i2").astype("f4")
    signal = np.clip((samples - samples.mean()) * 5, -32768, 32767)
    return signal.astype("<i2").tobytes(), samples


def prepare_vad(block):
    """Return the detector input and volume gate, or request the NumPy path."""
    if _lib is None or not isinstance(block, (bytes, bytearray)) or len(block) != 1920:
        return None
    out = create_string_buffer(len(block))
    result = _lib.audio_prepare_vad(bytes(block), len(block) // 2, out)
    if result == 0:
        return None
    return out.raw, result == 2


def _taps():
    import numpy as np

    taps = np.sinc(np.arange(-30, 31) * .29) * np.hamming(61)
    return taps / taps.sum()


@lru_cache(maxsize=1)
def _native_taps():
    return (c_double * 31)(*_taps()[30:])


def speech_python(pcm):
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2").astype("f4")
    filtered = np.convolve(samples, _taps(), mode="same")
    return np.clip(filtered[::3], -32768, 32767).astype("<i2").tobytes()


def speech_copy(pcm):
    if (_lib is None or not isinstance(pcm, (bytes, bytearray))
            or len(pcm) < 122 or len(pcm) % 2):
        return speech_python(pcm)
    frames = len(pcm) // 2
    out = create_string_buffer(2 * ((frames + 2) // 3))
    _lib.audio_speech_copy(bytes(pcm), frames, _native_taps(), out)
    return out.raw
