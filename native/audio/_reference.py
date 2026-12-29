"""Source-only fallback for offline clients and CAM_NATIVE=0 comparisons."""

from array import array
import math
import sys


def _little(data):
    if sys.byteorder != "little":
        data.byteswap()
    return data


def _samples(pcm):
    return _little(array("h", pcm))


def gain(pcm, factor):
    samples = _samples(pcm)
    output = array("h", (int(max(-32768, min(32767, s * factor))) for s in samples))
    return _little(output).tobytes()


def to_float(pcm):
    import numpy as np

    return (np.frombuffer(pcm, dtype="<i2").astype("<f4") / 32768).tobytes()


def float_24_to_48(data):
    import numpy as np

    if not data:
        return b""
    source = np.frombuffer(data, dtype="<f4")
    if not np.isfinite(source).all():
        raise ValueError("non-finite audio sample")
    source = np.clip(source, -1, 1)
    samples = np.empty(2 * source.size, dtype="f4")
    samples[::2] = source
    samples[1:-1:2] = (source[:-1] + source[1:]) * .5
    samples[-1] = source[-1]
    return np.clip(samples * 32768, -32768, 32767).astype("<i2").tobytes()


def asr_float(pcm, gate, min_scale):
    data = _samples(pcm)
    for start in range(0, len(data), 320):
        block = data[start:start + 320]
        n = len(block)
        power = sum(i * i for i in block) * n - sum(block) ** 2
        if power > (gate * n) ** 2:
            break
    else:
        return None
    mean = sum(data) / len(data)
    scale = max(min_scale, max(data) - mean, mean - min(data))
    return _little(array("f", ((value - mean) / scale for value in data))).tobytes()


def prompt_stats(pcm, quiet, trim_after, keep):
    samples = _samples(pcm)
    end = len(samples)
    while end and abs(samples[end - 1]) <= quiet:
        end -= 1
    if not end:
        return 0, 0.0, 0
    if len(samples) - end >= trim_after:
        del samples[end + keep:]
    mean = sum(samples) / len(samples)
    rms = math.sqrt(sum((s - mean) ** 2 for s in samples) / len(samples))
    return len(samples), rms, max(max(samples), -min(samples))
