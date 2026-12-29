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
_PERIOD_US = round(_PERIOD * 1_000_000)
_START_PERIODS = 9  # 160 ms of write-ahead once playback starts
_BUFFER_PERIODS = 12
_QUEUE_LIMIT = FRAME_BYTES * 500
# Give a short, unfinished first chunk one input unit plus jitter to grow.
# A quiet ending or enough queued speech can start much earlier.
_PREFILL_TARGET = FRAME_BYTES * 75  # 1.5 seconds at 20 ms per frame
_PREFILL_LIMIT = 1.30
_QUIET_PREFILL = .16
_QUIET_TAIL = FRAME_BYTES * 3
_QUIET_PEAK = 128  # about -48 dBFS before the speaker gain
_SILENCE = bytes(FRAME_BYTES)
_SOFTWARE_GAIN = .60
_TAIL_SECONDS = 1.50
_IO_TIMEOUT = 1.0
_CANCEL_POLL = .03
_APLAY = [
    "aplay", "-q", "-D", "plughw:0,1", "-c", "1", "-f", "S16_LE", "-r",
    str(INPUT_RATE), "-t", "raw", f"--period-time={_PERIOD_US}",
    f"--buffer-time={_PERIOD_US * _BUFFER_PERIODS}", f"--start-delay={_PERIOD_US * _START_PERIODS}",
]


def _samples(pcm):
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _quiet_ending(pcm):
    if len(pcm) < _QUIET_TAIL:
        return False
    tail = _samples(pcm[-_QUIET_TAIL:])
    return max(tail) <= _QUIET_PEAK and min(tail) >= -_QUIET_PEAK


def _attenuate(pcm):
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2")
    return (samples * _SOFTWARE_GAIN).astype("<i2").tobytes()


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
        self._queued_at = None
        self._last_offer = None
        self._stats = {
            "chunks": 0, "max_chunk_interval_ms": 0, "max_prefill_ms": 0,
            "resumed_gaps": 0, "max_gap_ms": 0, "max_write_lag_ms": 0,
            "first_prefill_ms": None, "late_playback_frames": 0, "interruptions": 0,
        }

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

    @property
    def playback_diagnostics(self):
        """Anonymous timing counters. A normal trailing drain is not a gap."""
        with self._state:
            queued_ms = round(len(self._queued) / FRAME_BYTES * _PERIOD * 1000)
            return dict(self._stats, queued_ms=queued_ms)

    def offer(self, pcm48: bytes) -> bool:
        """Accept a sample-aligned chunk immediately if there is room."""
        if not isinstance(pcm48, bytes) or not pcm48 or len(pcm48) % 2:
            return False
        with self._state:
            if (self._thread is None or self._closed or self._error is not None
                    or len(self._queued) + len(pcm48) > _QUEUE_LIMIT):
                return False
            now = time.monotonic()
            if self._last_offer is not None and (self._queued or self._batch_active):
                self._stats["max_chunk_interval_ms"] = max(
                    self._stats["max_chunk_interval_ms"], round((now - self._last_offer) * 1000),
                )
            if not self._queued:
                self._queued_at = now
            self._last_offer = now
            self._stats["chunks"] += 1
            self._queued.extend(pcm48)
            self._state.notify()
            return True

    def interrupt(self):
        """Discard the current stream and allow subsequent offers to start a new one."""
        with self._state:
            if self._queued or self._batch_active:
                self._stats["interruptions"] += 1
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
        self._queued_at = self._last_offer = None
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

    def _prefill(self, generation):
        # Only the writer waits. offer(), interrupt() and close() wake it up.
        # The deadline belongs to the first chunk, even if more deltas arrive.
        with self._state:
            while generation == self._generation and len(self._queued) < _PREFILL_TARGET:
                limit = _QUIET_PREFILL if _quiet_ending(self._queued) else _PREFILL_LIMIT
                remaining = self._queued_at + limit - time.monotonic()
                if remaining <= 0:
                    break
                self._state.wait(remaining)
            if generation != self._generation:
                return False
            elapsed_ms = round((time.monotonic() - self._queued_at) * 1000)
            if self._stats["first_prefill_ms"] is None:
                self._stats["first_prefill_ms"] = elapsed_ms
            self._stats["max_prefill_ms"] = max(self._stats["max_prefill_ms"], elapsed_ms)
            return True

    def _feed(self, generation, player):
        if not self._prefill(generation):
            return
        fd = None if player is None else player.stdin.fileno()
        if fd is not None:
            os.set_blocking(fd, False)
        # Prime all but the trigger period immediately. ALSA starts at the
        # usual 20 ms point. Echo references stay on the playout clock.
        start_delay = _PERIOD if player is not None else 0
        lead = (_START_PERIODS - 1) * start_delay
        first_write = None
        next_at = None
        tail_until = None
        silence_frames = 0
        while True:
            with self._state:
                while generation == self._generation and next_at is not None:
                    # Give a late chunk until the usual deadline before padding.
                    # After a sustained gap refill the device during the silent
                    # drain too, so a scheduling stall cannot starve its tail.
                    if self._queued:
                        due = max(first_write, self._queued_at, next_at - lead)
                    elif silence_frames * _PERIOD >= 2 * lead:
                        due = next_at - lead
                    else:
                        due = next_at - start_delay
                    delay = due - time.monotonic()
                    if delay <= 0:
                        break
                    self._state.wait(delay)
                if generation != self._generation:
                    return
                has_audio = bool(self._queued)
                if has_audio:
                    frame = bytes(self._queued[:FRAME_BYTES])
                    del self._queued[:FRAME_BYTES]
                    if silence_frames:
                        self._stats["resumed_gaps"] += 1
                        self._stats["max_gap_ms"] = max(
                            self._stats["max_gap_ms"], round(silence_frames * _PERIOD * 1000),
                        )
                        silence_frames = 0
                elif player is None or tail_until is None or next_at >= tail_until:
                    return
                else:
                    frame = _SILENCE
                    silence_frames += 1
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
                if next_at is None:
                    first_write = now
                elif has_audio:
                    self._stats["max_write_lag_ms"] = max(
                        self._stats["max_write_lag_ms"], round((now - due) * 1000),
                    )
                    if player is not None and now > next_at:
                        self._stats["late_playback_frames"] += 1
                started = now + start_delay if next_at is None or now > next_at + _PERIOD else next_at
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
