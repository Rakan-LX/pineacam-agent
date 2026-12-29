"""Cancellable playback and a timestamped software echo reference."""

import os
import select
import subprocess
import threading
import time

from native.busy import BUSY_PATH, BusyLease


_RATE = 48_000
_REFERENCE_BYTES = _RATE // 50 * 2


class Speaker:
    def __init__(self, *, hardware=False, busy_path=BUSY_PATH):
        self._hardware = hardware
        self._busy_path = busy_path
        self._finished = None
        self._state = threading.Lock()
        self._closed = False
        self._cancel = threading.Event()
        self._reference = None

    def pause(self):
        """Cancel active playback and discard its echo reference."""
        with self._state:
            self._cancel.set()
            self._reference = None
            finished = self._finished
        if finished is not None:
            finished.wait()

    def close(self):
        with self._state:
            self._closed = True
        self.pause()

    def play(self, rate, pcm, *, stop=None, volume=60):
        """Play a signed mono PCM16LE clip and return whether it played in full."""
        if type(rate) is not int or not 8_000 <= rate <= 48_000:
            raise ValueError("unsupported PCM sample rate")
        if (not isinstance(pcm, bytes) or not pcm or len(pcm) % 2
                or len(pcm) > rate * 2 * 30):
            raise ValueError("invalid PCM buffer length")
        if type(volume) is not int or not 0 <= volume <= 100:
            raise ValueError("volume must be an integer from 0 to 100")
        with self._state:
            if self._closed:
                raise RuntimeError("speaker closed")
            if self._finished is not None:
                raise RuntimeError("speaker already playing")
            finished = self._finished = threading.Event()
            self._cancel.clear()
            self._reference = None
        try:
            if stop is not None and stop.is_set():
                return False
            if not self._hardware:
                return True
            with BusyLease(self._busy_path, device="speaker"):
                return self._play(rate, pcm, stop, volume)
        finally:
            with self._state:
                self._finished = None
                finished.set()

    def _play(self, rate, pcm, stop, volume):
        import numpy as np

        pcm = (np.frombuffer(pcm, dtype="<i2") * (volume / 100)).astype("<i2").tobytes()
        args = ["aplay", "-q", "-D", "plughw:0,1", "-c", "1", "-f", "S16_LE",
                "-r", str(rate), "-t", "raw"]
        deadline = time.monotonic() + len(pcm) / (rate * 2) + 3
        with subprocess.Popen(args, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                fd = proc.stdin.fileno()
                os.set_blocking(fd, False)
                remaining = memoryview(pcm)
                while remaining or proc.poll() is None:
                    if self._cancel.is_set() or (stop is not None and stop.is_set()):
                        return False
                    if time.monotonic() >= deadline:
                        raise TimeoutError("speaker stalled")
                    if remaining:
                        if not select.select([], [fd], [], .05)[1]:
                            continue
                        with self._state:
                            if self._cancel.is_set():
                                return False
                            if self._reference is None and rate == _RATE:
                                self._reference = (time.monotonic(), pcm)
                        written = os.write(fd, remaining[:4096])
                        remaining = remaining[written:]
                        if not remaining:
                            proc.stdin.close()
                    else:
                        self._cancel.wait(.04)
                return proc.returncode == 0
            except BrokenPipeError:
                return False
            finally:
                if proc.poll() is None:
                    proc.kill()
                if proc.returncode != 0:
                    with self._state:
                        self._reference = None

    def reference(self, at):
        """Return an estimated aligned 48 kHz reference, with zero padding."""
        with self._state:
            reference = self._reference
        if reference is None:
            return bytes(_REFERENCE_BYTES)
        started, pcm = reference
        offset = round((at - started) * _RATE) * 2
        stop = offset + _REFERENCE_BYTES
        if stop <= 0 or offset >= len(pcm):
            return bytes(_REFERENCE_BYTES)
        return (bytes(max(0, -offset)) + pcm[max(0, offset):stop]).ljust(
            _REFERENCE_BYTES, b"\0"
        )
