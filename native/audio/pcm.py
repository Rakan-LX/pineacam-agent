"""Optional PCM kernels and the corresponding NumPy implementations."""

from ctypes import POINTER, c_char_p, c_double, c_int, c_size_t, create_string_buffer
import math

from native import load

_lib = load("audio")
if _lib is not None and not all(hasattr(_lib, name) for name in (
        "audio_extract_left", "audio_prepare_vad", "audio_resample_48_to_16", "audio_gain",
        "audio_pcm_to_float", "audio_float_24_to_48", "audio_asr_float", "audio_prompt_stats",
        "audio_rms")):
    _lib = None
if _lib is not None:
    _lib.audio_extract_left.argtypes = [c_char_p, c_size_t, c_char_p]
    _lib.audio_extract_left.restype = None
    _lib.audio_prepare_vad.argtypes = [c_char_p, c_size_t, c_char_p]
    _lib.audio_prepare_vad.restype = c_int
    _lib.audio_resample_48_to_16.argtypes = [c_char_p, c_size_t, c_char_p]
    _lib.audio_resample_48_to_16.restype = None
    _lib.audio_gain.argtypes = [c_char_p, c_size_t, c_double, c_char_p]
    _lib.audio_gain.restype = None
    _lib.audio_pcm_to_float.argtypes = [c_char_p, c_size_t, c_char_p]
    _lib.audio_pcm_to_float.restype = None
    _lib.audio_float_24_to_48.argtypes = [c_char_p, c_size_t, c_char_p]
    _lib.audio_float_24_to_48.restype = c_int
    _lib.audio_asr_float.argtypes = [c_char_p, c_size_t, c_double, c_double, c_char_p]
    _lib.audio_asr_float.restype = c_int
    _lib.audio_prompt_stats.argtypes = [
        c_char_p, c_size_t, c_int, c_size_t, c_size_t, POINTER(c_double),
    ]
    _lib.audio_prompt_stats.restype = c_size_t
    _lib.audio_rms.argtypes = [c_char_p, c_size_t]
    _lib.audio_rms.restype = c_double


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
    _lib.audio_resample_48_to_16(bytes(pcm), frames, out)
    return out.raw


def _frames(data, width=2):
    if not isinstance(data, bytes) or len(data) % width:
        raise ValueError("expected sample-aligned audio bytes")
    return len(data) // width


def gain(pcm, factor):
    """Apply a finite linear gain to signed PCM16LE with saturating truncation."""
    frames = _frames(pcm)
    if not math.isfinite(factor):
        raise ValueError("invalid gain")
    if factor == 1:
        return pcm
    if _lib is None:
        from . import _reference
        return _reference.gain(pcm, factor)
    out = create_string_buffer(len(pcm))
    _lib.audio_gain(pcm, frames, factor, out)
    return out.raw


def rms_at_least(pcm, threshold):
    """Check AC level without generating a second, amplified VAD signal."""
    frames = _frames(pcm)
    if _lib is not None:
        level = _lib.audio_rms(pcm, frames)
        # Preserve the original float32 decision at a rounding boundary.
        if abs(level - threshold) > .001:
            return level >= threshold
    import numpy as np
    return bool(np.frombuffer(pcm, dtype="<i2").astype("f4").std() >= threshold)


def to_float(pcm):
    """Map PCM16LE to the little-endian float32 wire format."""
    frames = _frames(pcm)
    if _lib is None:
        from . import _reference
        return _reference.to_float(pcm)
    out = create_string_buffer(frames * 4)
    _lib.audio_pcm_to_float(pcm, frames, out)
    return out.raw


def float_24_to_48(data):
    """Convert a finite mono float32LE chunk at 24 kHz to PCM16LE at 48 kHz."""
    frames = _frames(data, 4)
    if _lib is None:
        from . import _reference
        return _reference.float_24_to_48(data)
    out = create_string_buffer(len(data))
    if not _lib.audio_float_24_to_48(data, frames, out):
        raise ValueError("non-finite audio sample")
    return out.raw


def asr_float(pcm, *, gate, min_scale):
    """Normalize one 16 kHz utterance, returning None when all windows are quiet."""
    frames = _frames(pcm)
    if not math.isfinite(gate) or gate < 0 or not math.isfinite(min_scale) or min_scale <= 0:
        raise ValueError("invalid normalization parameters")
    if _lib is None:
        from . import _reference
        return _reference.asr_float(pcm, gate, min_scale)
    out = create_string_buffer(frames * 4)
    if not _lib.audio_asr_float(pcm, frames, gate, min_scale, out):
        return None
    return out.raw


def prompt_stats(pcm, *, quiet, trim_after, keep):
    """Find retained sample count, AC RMS and peak, excluding a long quiet tail."""
    frames = _frames(pcm)
    if _lib is None:
        from . import _reference
        return _reference.prompt_stats(pcm, quiet, trim_after, keep)
    stats = (c_double * 2)()
    length = _lib.audio_prompt_stats(pcm, frames, quiet, trim_after, keep, stats)
    return length, stats[0], int(stats[1])
