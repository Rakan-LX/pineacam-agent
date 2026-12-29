"""Bounded streaming playback and a time-aligned software echo reference."""

from array import array
from collections import deque
import os
import select
import subprocess
import sys
import threading
import time

from native.audio import FRAME_BYTES, FRAME_SAMPLES, INPUT_RATE
from native.busy import BUSY_PATH, BusyLease, DeviceBusy


_PERIOD = FRAME_SAMPLES / INPUT_RATE
_QUEUE_LIMIT = FRAME_BYTES * 500
_SILENCE = bytes(FRAME_BYTES)
_SOFTWARE_GAIN = .60
_TAIL_SECONDS = 1.50
_IO_TIMEOUT = 1.0
_CANCEL_POLL = .03
_APLAY = [
    "aplay", "-q", "-D", "plughw:0,1", "-c", "1", "-f", "S16_LE", "-r",
    str(INPUT_RATE), "-t", "raw", "--period-time=20000", "--buffer-time=80000",
    "--start-delay=40000",
]


def _attenuate(pcm):
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    output = array("h", (int(sample * _SOFTWARE_GAIN) for sample in samples))
    if sys.byteorder != "little":
        output.byteswap()
    return output.tobytes()


class RealtimeSpeaker:
    """Play streamed mono PCM16LE with a single cancellable writer."""

    def __init__(self, *, hardware, busy_path=BUSY_PATH):
        self._hardware = hardware
        self._busy_path = busy_path
        self._state = threading.Condition()
        self._queued = bytearray()
        self._history = deque(maxlen=128)
        self._thread = None
        self._closed = False
        self._generation = 0
        self._played_frames = 0
        self._drained_frames = 0
        self._batch_active = False
        self._error = None

    def __enter__(self):
        with self._state:
            if self._closed or self._thread is not None:
                raise RuntimeError("speaker cannot be started")
            thread = threading.Thread(target=self._run, name="realtime-speaker", daemon=True)
            thread.start()
            self._thread = thread
        return self

    def __exit__(self, *_):
        self.close()

    @property
    def played_frames(self):
        """Count 20 ms frames carrying accepted audio submitted for playback."""
        with self._state:
            return self._played_frames

    @property
    def drained_frames(self):
        """Count 20 ms audio frames from playback batches that drained successfully."""
        with self._state:
            return self._drained_frames

    @property
    def is_playing(self):
        """Include the frame being written and the final drain of the current batch."""
        with self._state:
            return bool(self._queued) or self._batch_active

    @property
    def error(self):
        with self._state:
            return self._error

    def offer(self, pcm48: bytes) -> bool:
        """Accept a sample-aligned chunk immediately if there is room."""
        if not isinstance(pcm48, bytes) or not pcm48 or len(pcm48) % 2:
            return False
        with self._state:
            if (self._thread is None or self._closed or self._error is not None
                    or len(self._queued) + len(pcm48) > _QUEUE_LIMIT):
                return False
            self._queued.extend(pcm48)
            self._state.notify()
            return True

    def interrupt(self):
        """Discard the current stream and allow subsequent offers to start a new one."""
        with self._state:
            self._discard()

    def close(self):
        with self._state:
            if not self._closed:
                self._closed = True
                self._discard()
            thread = self._thread
        if thread is not None:
            thread.join()

    def _discard(self):
        self._generation += 1
        self._queued.clear()
        self._history.clear()
        self._batch_active = False
        self._state.notify_all()

    def reference(self, at: float) -> bytes:
        """Estimate the 20 ms playback window starting at a monotonic timestamp."""
        with self._state:
            history = tuple(self._history)
        result = None
        for started, frame in reversed(history):
            offset = round((started - at) * INPUT_RATE) * 2
            if offset >= FRAME_BYTES:
                continue
            if offset <= -FRAME_BYTES:
                break
            if result is None:
                result = bytearray(FRAME_BYTES)
            start = max(0, offset)
            stop = min(FRAME_BYTES, offset + FRAME_BYTES)
            result[start:stop] = frame[start - offset:stop - offset]
        return _SILENCE if result is None else bytes(result)

    def _run(self):
        while True:
            with self._state:
                self._state.wait_for(lambda: self._closed or self._queued)
                if self._closed:
                    return
                generation = self._generation
                self._batch_active = True
                first_frame = self._played_frames
            try:
                if self._hardware:
                    with BusyLease(self._busy_path, device="speaker"):
                        with subprocess.Popen(
                            _APLAY, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        ) as player:
                            try:
                                self._feed(generation, player)
                                self._drain(generation, player)
                            finally:
                                if player.poll() is None:
                                    player.kill()
                else:
                    self._feed(generation, None)
            except DeviceBusy:
                error = "speaker_busy"
            except FileNotFoundError:
                error = "playback_unavailable"
            except TimeoutError:
                error = "playback_timeout"
            except Exception:
                error = "playback_failed"
            else:
                with self._state:
                    if generation == self._generation:
                        self._drained_frames += self._played_frames - first_frame
                        self._batch_active = False
                continue
            with self._state:
                if generation == self._generation:
                    self._error = error
                    self._discard()
                    return

    def _feed(self, generation, player):
        fd = None if player is None else player.stdin.fileno()
        if fd is not None:
            os.set_blocking(fd, False)
        # Submit one period ahead of its estimated playback time on ALSA.
        lead = _PERIOD if player is not None else 0
        next_at = None
        tail_until = None
        with self._state:
            if 0 < len(self._queued) < FRAME_BYTES:
                self._state.wait_for(
                    lambda: generation != self._generation or len(self._queued) >= FRAME_BYTES,
                    timeout=_PERIOD,
                )
        while True:
            with self._state:
                while generation == self._generation and next_at is not None:
                    delay = next_at - lead - time.monotonic()
                    if delay <= 0:
                        break
                    self._state.wait(delay)
                if generation != self._generation:
                    return
                has_audio = bool(self._queued)
                if has_audio:
                    frame = bytes(self._queued[:FRAME_BYTES])
                    del self._queued[:FRAME_BYTES]
                elif player is None or tail_until is None or next_at >= tail_until:
                    return
                else:
                    frame = _SILENCE
            if has_audio:
                frame = _attenuate(frame.ljust(FRAME_BYTES, b"\0"))
            if fd is not None and not self._write(generation, fd, frame):
                return
            with self._state:
                now = time.monotonic()
                if has_audio and (fd is not None or generation == self._generation):
                    self._played_frames += 1
                if generation != self._generation:
                    return
                started = now + lead if next_at is None or now > next_at + _PERIOD else next_at
                next_at = started + _PERIOD
                if has_audio:
                    self._history.append((started, frame))
                    tail_until = next_at + _TAIL_SECONDS

    def _write(self, generation, fd, frame):
        remaining = memoryview(frame)
        deadline = time.monotonic() + _IO_TIMEOUT
        while remaining:
            wait = deadline - time.monotonic()
            if wait <= 0:
                raise TimeoutError
            writable = select.select([], [fd], [], min(wait, _CANCEL_POLL))[1]
            with self._state:
                if generation != self._generation:
                    return False
                if not writable:
                    continue
                try:
                    written = os.write(fd, remaining)
                except BlockingIOError:
                    continue
            remaining = remaining[written:]
        return True

    def _drain(self, generation, player):
        with self._state:
            if generation != self._generation:
                return
        player.stdin.close()
        deadline = time.monotonic() + _IO_TIMEOUT
        while player.poll() is None:
            wait = deadline - time.monotonic()
            if wait <= 0:
                raise TimeoutError
            with self._state:
                if generation != self._generation:
                    return
                self._state.wait(min(wait, _CANCEL_POLL))
        if player.returncode != 0:
            raise OSError("playback failed")
