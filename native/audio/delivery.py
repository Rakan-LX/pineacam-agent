"""Retain a bounded microphone history for one authorized reception."""

from bisect import bisect_left, bisect_right
from collections import deque
import math
from operator import itemgetter
import threading

from . import FRAME_BYTES, FRAME_SAMPLES, INPUT_RATE


_FRAME_SECONDS = FRAME_SAMPLES / INPUT_RATE
_HISTORY_SECONDS = 132
_SILENCE = bytes(FRAME_BYTES)


class DeliveryAudio:
    """Collect immutable 20 ms blocks stamped at their first sample."""

    def __init__(self):
        self._frames = deque(maxlen=_HISTORY_SECONDS * 50)
        self._lock = threading.Lock()
        self._closed = False

    def offer(self, at, pcm):
        """Retain one microphone block without I/O or waiting for a consumer."""
        if (type(at) not in (int, float) or not -math.inf < at < math.inf
                or type(pcm) is not bytes or len(pcm) != FRAME_BYTES):
            return False
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._closed or (self._frames and at <= self._frames[-1][0]):
                return False
            cutoff = at - _HISTORY_SECONDS
            while self._frames and self._frames[0][0] <= cutoff:
                self._frames.popleft()
            self._frames.append((at, pcm))
            return True
        finally:
            self._lock.release()

    def snapshot(self, start, end):
        """Share the original blocks overlapping the selected interval."""
        with self._lock:
            # Copy references only. Do not filter up to 6,600 blocks under the
            # nonblocking microphone callback's lock.
            frames = tuple(self._frames)
        first = bisect_right(frames, start, key=lambda frame: frame[0] + _FRAME_SECONDS)
        last = bisect_left(frames, end, key=itemgetter(0))
        if first >= last:
            raise ValueError("delivery audio is unavailable for the requested window")
        return frames[first:last]

    def close(self):
        """Stop collection and release all retained microphone blocks."""
        with self._lock:
            self._closed = True
            self._frames.clear()


def write_pcm(stream, frames, start, samples, check):
    """Write fixed-length mono PCM on the video timeline, filling capture gaps."""
    position = 0
    for at, pcm in frames:
        offset = round((at - start) * INPUT_RATE)
        first = max(position, offset)
        last = min(samples, offset + FRAME_SAMPLES)
        if offset >= samples:
            break
        if last <= first:
            continue
        _write_silence(stream, first - position, check)
        check()
        stream.write(pcm[2 * (first - offset):2 * (last - offset)])
        position = last
    _write_silence(stream, samples - position, check)


def _write_silence(stream, samples, check):
    while samples > 0:
        check()
        block = min(samples, FRAME_SAMPLES)
        stream.write(_SILENCE[:block * 2])
        samples -= block
