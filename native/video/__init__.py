"""Bounded capture history and MP4 extraction for trusted timestamped inputs."""

from collections import deque
from dataclasses import dataclass
import math
from pathlib import Path
import threading
import time

from .codec import (
    AAC_DURATION, FPS, PCM_DURATION, PCM_FRAME_BYTES, RGB_BYTES, AudioEncoder, Encoder, mux,
)

BEFORE, AFTER = 10, 5
PART_SECONDS = 60
HISTORY_SECONDS = 303
_HISTORY_BYTES = 20 * 1024 * 1024
_MAX_VISITS = 8
_AUDIO_QUEUE_BLOCKS = 250
_MAX_PACKAGING_DELAY = .35
_EPSILON = 1e-6


def _time(at):
    if type(at) not in (int, float) or not math.isfinite(at):
        raise ValueError("expected a finite capture time in seconds")
    return at


@dataclass(frozen=True, slots=True)
class Clip:
    visit_id: str
    part: int
    start: float
    end: float
    final: bool
    incomplete: bool
    video: tuple[bytes, ...]
    audio: tuple[tuple[float, bytes], ...]


@dataclass(slots=True)
class _Visit:
    arrival: float
    next_start: float
    end: float | None = None
    part: int = 1
    incomplete: bool = False


class RecordingHistory:
    """Store one encoded copy of each packet on the common capture clock."""

    def __init__(self):
        self._video = deque()
        self._audio = deque()
        self._visits = {}
        self._finished = deque(maxlen=64)
        self._bytes = 0

    def start_visit(self, visit_id, at):
        if not isinstance(visit_id, str) or not 0 < len(visit_id) <= 256:
            raise ValueError("expected a stable visit ID")
        at = _time(at)
        if visit_id in self._visits:
            return self._visits[visit_id].arrival == at
        if visit_id in self._finished or len(self._visits) >= _MAX_VISITS:
            return False
        self._visits[visit_id] = _Visit(at, at - BEFORE)
        return True

    def finish_visit(self, visit_id, at):
        at = _time(at)
        visit = self._visits.get(visit_id)
        if visit is None:
            return visit_id in self._finished
        if at < visit.arrival:
            raise ValueError("departure preceded arrival")
        if visit.end is None:
            visit.end = at + AFTER
        return visit.end == at + AFTER

    def append_video(self, at, packet, keyframe):
        self._append(self._video, (_time(at), packet, keyframe is True), HISTORY_SECONDS * FPS)

    def append_audio(self, at, packet):
        self._append(self._audio, (_time(at), packet), math.ceil(HISTORY_SECONDS / AAC_DURATION))

    def _append(self, track, sample, max_packets):
        at, packet = sample[:2]
        if not isinstance(packet, bytes) or not 0 < len(packet) <= _HISTORY_BYTES:
            raise ValueError("expected a nonempty encoded packet within the memory limit")
        if track and at <= track[-1][0]:
            raise ValueError("capture time must advance within each track")
        track.append(sample)
        self._bytes += len(packet)
        if len(track) > max_packets:
            self._discard(track)
        while self._bytes > _HISTORY_BYTES:
            if self._video and (not self._audio or self._video[0][0] <= self._audio[0][0]):
                self._discard(self._video)
            else:
                self._discard(self._audio)
        self._trim(at)

    def _discard(self, track):
        self._bytes -= len(track.popleft()[1])

    def _trim(self, now):
        earliest = min((visit.next_start for visit in self._visits.values()), default=now - BEFORE)
        cutoff = max(now - HISTORY_SECONDS, min(earliest, now - BEFORE) - 1)
        for track in (self._video, self._audio):
            while track and track[0][0] < cutoff:
                self._discard(track)

    def take_ready(self, now):
        """Reserve at most one ready part without holding up capture for muxing."""
        return self._take_ready(now, None)

    def _take_ready(self, now, pending):
        now = _time(now)
        self._trim(now)
        for visit_id, visit in self._visits.items():
            clip = self._take_part(visit_id, visit, now, pending)
            if clip is None:
                continue
            if clip.final:
                del self._visits[visit_id]
                self._finished.append(visit_id)
            return clip
        return None

    def _take_part(self, visit_id, visit, now, pending):
        finish = visit.end if visit.end is not None else math.inf
        if now < min(visit.next_start + PART_SECONDS, finish) + _MAX_PACKAGING_DELAY:
            return None
        start = next((at for at, _, key in self._video
                      if key and at >= visit.next_start - _EPSILON), math.inf)
        if start >= finish - _EPSILON:
            if now < finish + _MAX_PACKAGING_DELAY or (pending is not None and pending(finish)):
                return None
            incomplete = visit.incomplete or visit.part == 1 or finish > visit.next_start + _EPSILON
            return Clip(visit_id, visit.part, finish, finish, True, incomplete, (), ())
        end = min(start + PART_SECONDS, finish)
        if now < end + _MAX_PACKAGING_DELAY or (pending is not None and pending(end)):
            return None

        frames = []
        for at, packet, _ in self._video:
            if at < start:
                continue
            if at >= end - _EPSILON or len(frames) == PART_SECONDS * FPS:
                break
            if abs(at - (start + len(frames) / FPS)) > .001:
                break
            frames.append(packet)
        actual_end = min(end, start + len(frames) / FPS)
        sound = tuple((at, packet) for at, packet in self._audio
                      if start - AAC_DURATION / 2 - _EPSILON <= at < actual_end)
        # A first part normally advances up to one second to its first IDR.
        allowed_gap = 1 + _EPSILON if visit.part == 1 else .001
        visit.incomplete |= (
            start > visit.next_start + allowed_gap or end - actual_end > 1 / FPS + _EPSILON
        )
        clip = Clip(
            visit_id, visit.part, start, actual_end, end >= finish - _EPSILON,
            visit.incomplete, tuple(frames), sound,
        )
        visit.next_start = end
        visit.part += 1
        return clip


def aligned_audio(sound, start, frames):
    """Keep AAC packets on the video clock and fill small gaps with silence."""
    count = int(frames / FPS / AAC_DURATION)
    slots = [None] * count
    for at, packet in sound:
        index = math.floor((at - start + _EPSILON) / AAC_DURATION + .5)
        if 0 <= index < count:
            slots[index] = packet
    missing = slots.count(None)
    if not count or missing > min(4, count * .05):
        raise ValueError("audio incomplete")
    if missing:
        encoder = AudioEncoder()
        samples = bytes(PCM_FRAME_BYTES)
        packets = [packet for index in range(16)
                   for _, packet in encoder.encode(index * PCM_DURATION, samples)]
        slots = [packet or packets[-1] for packet in slots]
    return slots


def mux_clip(clip, target, stop=None, *, ffmpeg="ffmpeg"):
    """Write the independently playable part atomically on a background worker."""
    if not isinstance(clip, Clip) or not clip.video:
        raise ValueError("video incomplete")
    if stop is None:
        stop = threading.Event()
    if stop.is_set():
        raise RuntimeError("video mux cancelled")
    audio = aligned_audio(clip.audio, clip.start, len(clip.video))
    mux(clip.video, audio, Path(target), stop, ffmpeg=ffmpeg)


class Recorder:
    """Feed one video and one audio encoder through bounded, nonblocking queues."""

    def __init__(self, *, video_encoder=Encoder, audio_encoder=AudioEncoder):
        self._make_video = video_encoder
        self._make_audio = audio_encoder
        self._history = RecordingHistory()
        lock = threading.RLock()
        self._condition = threading.Condition(lock)
        self._input_ready = {"video": self._condition, "audio": threading.Condition(lock)}
        self._video = deque(maxlen=2)
        self._audio = deque(maxlen=_AUDIO_QUEUE_BLOCKS)
        self._last_input = {}
        self._in_flight = {}
        self._next_video_at = None
        self._dropped_audio = 0
        self._dropped_video = 0
        self._generation = 0
        self._closed = False
        self._error = None
        self._workers = (
            threading.Thread(target=self._encode, args=("video", self._video),
                             name="video-encode", daemon=True),
            threading.Thread(target=self._encode, args=("audio", self._audio),
                             name="audio-encode", daemon=True),
        )
        try:
            for worker in self._workers:
                worker.start()
        except BaseException:
            self.close()
            raise

    @property
    def error(self):
        with self._condition:
            return self._error

    @property
    def dropped_audio_blocks(self):
        with self._condition:
            return self._dropped_audio

    @property
    def dropped_video_frames(self):
        with self._condition:
            return self._dropped_video

    def offer_video(self, at, rgb):
        return self._offer("video", self._video, at, rgb, RGB_BYTES)

    def offer_audio(self, at, pcm):
        return self._offer("audio", self._audio, at, pcm, PCM_FRAME_BYTES)

    def _offer(self, track, queue, at, data, size):
        at = _time(at)
        if not isinstance(data, bytes) or len(data) != size:
            raise ValueError(f"expected {size} bytes of capture data")
        with self._condition:
            if self._closed or self._error:
                return False
            if at <= self._last_input.get(track, -math.inf):
                return False
            if len(queue) == queue.maxlen:
                if track == "audio":
                    self._dropped_audio += 1
                else:
                    self._dropped_video += 1
            queue.append((at, data))
            self._last_input[track] = at
            self._input_ready[track].notify_all()
            return True

    def start_visit(self, visit_id, at):
        with self._condition:
            return not self._closed and not self._error and self._history.start_visit(visit_id, at)

    def finish_visit(self, visit_id, at):
        with self._condition:
            return not self._closed and self._history.finish_visit(visit_id, at)

    def take_ready(self, now):
        with self._condition:
            return self._history._take_ready(now, self._pending_before)

    def _pending_before(self, end):
        video_at = min(self._in_flight.get("video", math.inf),
                       self._video[0][0] if self._video else math.inf)
        next_video = self._next_video_at
        # The next input can fill earlier video ticks until the gap requires a new GOP.
        if next_video is not None and 0 <= video_at - next_video <= 2:
            video_at = next_video
        audio_at = min(self._in_flight.get("audio", math.inf),
                       self._audio[0][0] if self._audio else math.inf)
        # Already accepted PCM in the packaging window can emit delayed AAC.
        return video_at < end - _EPSILON or audio_at <= end + _MAX_PACKAGING_DELAY

    def _discard_input(self):
        self._generation += 1
        self._video.clear()
        self._audio.clear()
        self._in_flight.clear()
        self._next_video_at = None
        for ready in self._input_ready.values():
            ready.notify_all()

    def reset(self):
        """Drop history and queued input at a trusted capture boundary."""
        with self._condition:
            self._discard_input()
            self._last_input.clear()
            self._history = RecordingHistory()
            self._error = None

    def close(self):
        deadline = time.monotonic() + 3
        with self._condition:
            self._closed = True
            self.reset()
        for worker in self._workers:
            if worker.ident is not None and worker is not threading.current_thread():
                worker.join(timeout=max(0, deadline - time.monotonic()))

    def _encode(self, track, queue):
        is_video = track == "video"
        ready = self._input_ready[track]
        generation = -1
        while True:
            with ready:
                ready.wait_for(
                    lambda: self._closed or generation != self._generation or bool(queue)
                )
                if self._closed:
                    return
                reset = generation != self._generation
                generation = self._generation
                item = queue.popleft() if queue else None
                if item is not None:
                    self._in_flight[track] = item[0]
            if reset:
                codec = tick = last_rgb = None
                data = packet = packets = None
                video_origin, frame_index = None, 0
            if item is None:
                continue
            at, data = item
            try:
                if is_video:
                    if last_rgb is None or at - tick > 2:
                        codec, tick, last_rgb = self._make_video(), at, data
                        video_origin, frame_index = at, 0
                    while tick <= at + _EPSILON:
                        packet, key = codec.encode(last_rgb if at - tick > 1 / FPS else data)
                        with self._condition:
                            if self._generation != generation:
                                break
                            self._history.append_video(tick, packet, key)
                            frame_index += 1
                            tick = video_origin + frame_index / FPS
                            self._next_video_at = tick
                    last_rgb = data
                else:
                    if codec is None:
                        codec = self._make_audio()
                    packets = tuple(codec.encode(at, data))
                    with self._condition:
                        if self._generation == generation:
                            for packet_at, packet in packets:
                                self._history.append_audio(packet_at, packet)
            except Exception as exc:
                with self._condition:
                    if self._generation == generation:
                        self._error = type(exc).__name__
                        self._discard_input()
            finally:
                with self._condition:
                    if self._generation == generation:
                        self._in_flight.pop(track, None)
