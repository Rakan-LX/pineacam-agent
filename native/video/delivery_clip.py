"""Keep a short snapshot of the main hardware AVC stream."""

from bisect import bisect_left
from collections import deque
from dataclasses import dataclass, field
import logging
import math
from operator import attrgetter
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from native import trim_free_pages
from native.audio import INPUT_RATE
from native.audio.delivery import DeliveryAudio as DeliveryAudio, write_pcm

from .avc_mp4 import VIDEO_FPS, _inspect_access_unit
from .codec import _TIMEOUT, _check_stop
from .maix_avc import AccessUnit, MAX_AU_BYTES


_LOG = logging.getLogger(__name__)
_SECONDS = 130
_PADDING = 5
_MAX_FRAMES = (_SECONDS + 2) * VIDEO_FPS  # Allow one GOP of decoding preroll.
_MAX_BUFFER_BYTES = 78 * 1024 * 1024
_PART_FRAMES = 45 * VIDEO_FPS
_PART_BYTES = 26 * 1024 * 1024
# Leave room for AAC and the CLI's in-memory multipart buffers on the board.
_UPLOAD_TARGET = 11 * 1024 * 1024
_MAX_PARTS = 8
_MAX_MP4_BYTES = 28 * 1024 * 1024
_MAX_COVER_BYTES = 2 * 1024 * 1024
_SIZE = (1920, 1080)
_MAX_CAPTURE_GAP = 1.0


@dataclass(slots=True)
class _Gop:
    units: list[AccessUnit] = field(default_factory=list)
    size: int = 0


class DeliveryClip:
    """Collect AVC only during the caller's authorized reception window.

    One encoder callback offers immutable units. Hardware input counters may
    skip, so only encoded sequence numbers determine prediction continuity.
    Backward or duplicate capture times are ignored. A missing encoded unit,
    capture pause, or capacity overflow ends the contiguous suffix. Preserve
    the playable prefix until a new IDR arrives, then start a fresh suffix.
    Voiced clips use the capture span for both tracks, without re-encoding AVC.
    """

    def __init__(self, *, ffmpeg="ffmpeg"):
        self._ffmpeg = ffmpeg
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._frozen = False
        self._writing = False
        self._await_idr = False
        self._gops = deque()
        self._frames = 0
        self._bytes = 0
        self._start = self._end = None
        self._preroll = 0
        self._audio = None

    def offer(self, unit):
        """Retain one unit without waiting, parsing payloads or performing I/O."""
        if (not isinstance(unit, AccessUnit) or unit.requested_fps != VIDEO_FPS
                or type(unit.keyframe) is not bool or type(unit.encoded) is not int
                or unit.encoded < 1 or type(unit.capture_at) not in (int, float)
                or not -math.inf < unit.capture_at < math.inf
                or type(unit.data) is not bytes or not 0 < len(unit.data) <= MAX_AU_BYTES):
            return False
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._frozen or self._closed.is_set():
                return False
            if self._gops:
                previous = self._gops[-1].units[-1]
                elapsed = unit.capture_at - previous.capture_at
                if elapsed <= 0:
                    return False
                if unit.encoded != previous.encoded + 1 or elapsed > _MAX_CAPTURE_GAP:
                    self._await_idr = True
            if self._await_idr or not self._gops:
                if not unit.keyframe:
                    return False
                self._clear()

            # Retain the previous complete GOP when starting or extending the
            # current one. Evict older history only in whole GOPs.
            size = len(unit.data)
            minimum = 1 if unit.keyframe else 2
            cutoff = unit.capture_at - _SECONDS
            while len(self._gops) > minimum and (
                self._gops[1].units[0].capture_at <= cutoff or self._full(size)
            ):
                oldest = self._gops.popleft()
                self._bytes -= oldest.size
                self._frames -= len(oldest.units)
            if self._full(size):
                self._await_idr = True
                return False
            if unit.keyframe:
                self._gops.append(_Gop())
            gop = self._gops[-1]
            gop.units.append(unit)
            gop.size += size
            self._bytes += size
            self._frames += 1
            return True
        finally:
            self._lock.release()

    def _full(self, size):
        return self._bytes + size > _MAX_BUFFER_BYTES or self._frames >= _MAX_FRAMES

    def _clear(self):
        self._gops.clear()
        self._bytes = self._frames = 0
        self._await_idr = False

    def freeze(self):
        """Stop collection and keep the currently retained snapshot."""
        with self._lock:
            self._frozen = True

    def mark_start(self, at=None):
        """Mark the start on the preview's monotonic clock, defaulting to the tail."""
        with self._lock:
            if self._start is not None:
                return False
            self._start = self._mark_time(at)
            return self._start is not None

    def mark_end(self, at=None, *, include_latest=False):
        """End at the push handoff when requested, or use the evidence post-roll."""
        with self._lock:
            if self._start is None or self._end is not None:
                return False
            at = self._mark_time(at)
            if at is None or at < self._start:
                return False
            if include_latest:
                # Pin the last available frame now, never when the upload worker runs.
                latest = self._gops[-1].units[-1].capture_at
                if latest < at:
                    return False
                self._end = latest
            else:
                self._end = at + _PADDING
            return True

    def _mark_time(self, at):
        if self._frozen or self._closed.is_set() or not self._gops:
            return None
        if at is None:
            return self._gops[-1].units[-1].capture_at
        if type(at) in (int, float) and -math.inf < at < math.inf:
            return at
        return None

    def reset_marks(self):
        """Cancel the selection while leaving the preview history active."""
        with self._lock:
            self._start = self._end = None

    def ready(self):
        """Report when the preview has captured the end of the requested window."""
        with self._lock:
            return self._ready()

    def has_preroll(self):
        """Check whether the live, continuous AVC suffix covers the clip pre-roll."""
        with self._lock:
            if self._closed.is_set() or self._frozen or self._await_idr or not self._gops:
                return False
            first = self._gops[0].units[0].capture_at
            last = self._gops[-1].units[-1].capture_at
            return last - first >= _PADDING and 0 <= time.monotonic() - last <= _MAX_CAPTURE_GAP

    def duration_seconds(self):
        """Measure the actual monotonic span currently held by the preview ring."""
        with self._lock:
            if not self._gops:
                return 0.0
            first = self._gops[0].units[0].capture_at
            last = self._gops[-1].units[-1].capture_at
            return last - first + 1 / VIDEO_FPS

    def _ready(self):
        return bool(self._end is not None and self._gops
                    and self._gops[-1].units[-1].capture_at >= self._end)

    def extract(self, *, audio=None):
        """Take a frozen, independent view sharing the selected video and optional audio."""
        with self._lock:
            if not self._ready():
                raise ValueError("delivery video has not reached the end of the requested window")
            start, end = self._start - _PADDING, self._end
            self._start = self._end = None
            groups = list(self._gops)
            # Earlier GOPs are immutable once the next IDR arrives. Copy only
            # the active group before releasing the preview callback lock.
            groups[-1] = _Gop(groups[-1].units.copy(), groups[-1].size)
        return self._slice_groups(groups, start, end, audio=audio)

    def extract_range(self, start, end, *, audio=None):
        """Take a frozen snapshot for an explicit [start, end] monotonic window without touching marks."""
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            raise ValueError("delivery video window is invalid")
        with self._lock:
            if self._closed.is_set() or not self._gops:
                raise ValueError("delivery video is unavailable")
            groups = list(self._gops)
            groups[-1] = _Gop(groups[-1].units.copy(), groups[-1].size)
        return self._slice_groups(groups, start, end, audio=audio)

    def _slice_groups(self, groups, start, end, *, audio=None):
        if groups[0].units[0].capture_at > start:
            if groups[0].units[0].capture_at > end:
                raise ValueError("delivery video start is unavailable")
            start = groups[0].units[0].capture_at
        if groups[-1].units[-1].capture_at < start:
            raise ValueError("delivery video start is unavailable")

        selected = DeliveryClip(ffmpeg=self._ffmpeg)
        capture_at = attrgetter("capture_at")
        first_group = bisect_left(groups, start, key=lambda g: g.units[-1].capture_at)
        preroll = bisect_left(groups[first_group].units, start, key=capture_at)
        for group in groups[first_group:]:
            # Complete groups are immutable and can be shared. Only the final
            # group may need a partial copy, including its first frame >= end.
            if group.units[-1].capture_at > end:
                stop = bisect_left(group.units, end, key=capture_at) + 1
                if stop < len(group.units):
                    units = group.units[:stop]
                    group = _Gop(units, sum(len(unit.data) for unit in units))
            selected._gops.append(group)
            selected._frames += len(group.units)
            selected._bytes += group.size
            if group.units[-1].capture_at >= end:
                break
        selected._preroll = preroll
        if audio is not None:
            first = selected._gops[0].units[preroll].capture_at
            last = selected._gops[-1].units[-1].capture_at
            selected._audio = audio.snapshot(first, last + 1 / VIDEO_FPS)
        selected.freeze()
        return selected

    def close(self):
        """Release the snapshot and signal cancellation to any active writer."""
        with self._lock:
            # Only the live ring owns the long-lived capture history. Frozen
            # upload views can be released while a new capture is in progress.
            trim = not self._frozen and self._bytes >= _PART_BYTES
            self._closed.set()
            self._clear()
            self._start = self._end = None
            self._audio = None
        if trim:
            trim_free_pages()

    def write(self, folder, stop=None):
        """On a worker, mux the frozen snapshot and return absolute MP4 and JPEG paths."""
        return self._write(folder, stop, multiple=False)[0]

    def write_parts(self, folder, stop=None):
        """Write the entire snapshot as one or more transport-sized video and cover pairs."""
        return self._write(folder, stop, multiple=True)

    def _write(self, folder, stop, *, multiple):
        if stop is None:
            stop = threading.Event()
        with self._lock:
            self._check(stop)
            if not self._frozen or self._writing:
                raise RuntimeError("delivery video requires a frozen snapshot and one writer")
            if not self._gops:
                raise ValueError("delivery video has no playable frames")
            groups = tuple(self._gops)  # Frozen lists are safe to read without holding the lock.
            audio = self._audio
            self._writing = True
        try:
            parts = _split(groups, _UPLOAD_TARGET if multiple else _PART_BYTES)
            if not multiple and len(parts) != 1:
                raise ValueError("delivery video requires multiple parts")
            return self._package(Path(folder).resolve(strict=True), parts, audio, stop)
        finally:
            with self._lock:
                self._writing = False

    def _package(self, folder, parts, audio, stop):
        with tempfile.TemporaryDirectory(dir=folder, prefix=".delivery-clip-") as directory:
            staging = Path(directory)
            result = staging / "media"
            result.mkdir(mode=0o700)
            outputs = []
            preroll = self._preroll
            for number, groups in enumerate(parts, 1):
                # The caller's stop signal still enforces the overall delivery deadline.
                self._check(stop)
                started = time.monotonic()
                deadline = started + _TIMEOUT
                part = result
                if len(parts) > 1:
                    part = result / f"part-{number}"
                    part.mkdir(mode=0o700)
                video, cover = part / "clip.mp4", part / "cover.jpg"
                # Adjacent parts share one boundary so no microphone samples get lost.
                end = (parts[number][0].units[0].capture_at if number < len(parts)
                       else groups[-1].units[-1].capture_at + 1 / VIDEO_FPS)
                try:
                    size = self._write_part(groups, preroll, audio, staging, video, cover, stop, deadline, end)
                    self._check(stop, deadline)
                except Exception as exc:
                    if not self._closed.is_set() and not stop.is_set():
                        _LOG.error(
                            "delivery_video stage=package part=%d/%d elapsed_ms=%.0f error=%s",
                            number, len(parts), (time.monotonic() - started) * 1000, type(exc).__name__,
                        )
                    raise
                _LOG.info("delivery_video stage=package part=%d/%d elapsed_ms=%.0f bytes=%d",
                          number, len(parts), (time.monotonic() - started) * 1000, size)
                outputs.append((video.relative_to(result), cover.relative_to(result)))
                preroll = 0

            destination = folder / staging.name.removeprefix(".")
            with self._lock:
                self._check(stop)
                result.rename(destination)
            return [(destination / video, destination / cover) for video, cover in outputs]

    def _write_part(self, groups, preroll, audio, staging, video, cover, stop, deadline, end):
        raw = staging / "source.h264"
        thumbnail_frame = staging / "cover.h264"
        video.touch(mode=0o600)
        cover.touch(mode=0o600)

        parameters = None
        with raw.open("wb") as stream:
            for gop in groups:
                for unit in gop.units:
                    self._check(stop, deadline)
                    keyframe, headers = _inspect_access_unit(unit.data)
                    if keyframe != unit.keyframe or (parameters and headers and headers != parameters):
                        raise ValueError("delivery video parameter sets or IDR flag changed")
                    if parameters is None:
                        parameters = headers
                    stream.write(unit.data)

        audio_input = []
        audio_output = ["-an"]
        movie_timescale = VIDEO_FPS
        timing = f"setts=ts=N-{preroll}:duration=1:time_base=1/{VIDEO_FPS}"
        if audio is not None:
            source = staging / "source.pcm"
            source.touch(mode=0o600)
            # Anchor each part at its first displayed frame, after any decoder preroll.
            start = groups[0].units[preroll].capture_at
            frames = sum(len(group.units) for group in groups) - preroll
            # A busy encoder can deliver fewer than 30 frames per second.
            # Counting those frames at nominal FPS would cut off the last words.
            samples = round((end - start) * INPUT_RATE)
            step = f"{samples}/{frames}"
            timing = (f"setts=ts=round((N-{preroll})*{step}):"
                      f"duration=round({step}):time_base=1/{INPUT_RATE}")
            with source.open("wb") as stream:
                write_pcm(stream, audio, start, samples,
                          lambda: self._check(stop, deadline))
            audio_input = ["-f", "s16le", "-ar", str(INPUT_RATE), "-ac", "1", "-i", str(source)]
            audio_output = ["-map", "1:a:0", "-c:a", "aac", "-b:a", "64k", "-threads:a", "1"]
            movie_timescale = INPUT_RATE

        # Negative timestamps retain decoder reference pictures in the MP4.
        # The edit list starts the displayed timeline at the requested frame.
        self._run_ffmpeg(stop, deadline, [
            "-framerate", str(VIDEO_FPS), "-f", "h264", "-i", str(raw),
            *audio_input, "-map", "0:v:0", "-c:v", "copy", *audio_output,
            "-bsf:v", timing,
            "-video_track_timescale", str(movie_timescale), "-movie_timescale", str(movie_timescale),
            "-avoid_negative_ts", "disabled", "-use_editlist", "1", "-movflags", "+faststart",
            "-f", "mp4", str(video),
        ])
        raw.unlink()
        if audio is not None:
            source.unlink()
        size = video.stat().st_size
        if not 0 < size < _MAX_MP4_BYTES:
            raise ValueError("delivery MP4 is empty or exceeds the size limit")

        # Use the last IDR unless this part has only one GOP that begins in
        # preroll. In that case decode just through the first displayed frame.
        cover_offset = preroll if len(groups) == 1 else 0
        with thumbnail_frame.open("wb") as stream:
            for unit in groups[-1].units[:cover_offset + 1]:
                self._check(stop, deadline)
                stream.write(unit.data)
        self._run_ffmpeg(stop, deadline, [
            "-threads", "1", "-f", "h264", "-i", str(thumbnail_frame),
            "-map", "0:v:0", "-filter_threads", "1", "-vf", f"select=eq(n\\,{cover_offset})",
            "-frames:v", "1", "-threads", "1", "-c:v", "mjpeg",
            "-q:v", "4", "-f", "image2", "-update", "1", str(cover),
        ])
        thumbnail_frame.unlink()
        if not 0 < cover.stat().st_size <= _MAX_COVER_BYTES:
            raise ValueError("delivery JPEG is empty or exceeds the size limit")
        # The cover uses the same size as the copied AVC, with no resize.
        if _jpeg_size(cover) != _SIZE:
            raise ValueError("delivery video must be 1920x1080")
        return size

    def _check(self, stop, deadline=math.inf):
        if self._closed.is_set():
            raise RuntimeError("delivery video closed")
        _check_stop(stop, deadline)

    def _run_ffmpeg(self, stop, deadline, args):
        self._check(stop, deadline)
        process = subprocess.Popen(
            [self._ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-xerror", *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            while process.poll() is None:
                self._check(stop, deadline)
                stop.wait(.05)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)
        self._check(stop, deadline)
        if process.returncode:
            raise RuntimeError(f"ffmpeg delivery video failed (exit status {process.returncode})")


def _split(groups, target=_PART_BYTES):
    parts, current = [], []
    size = frames = 0
    for group in groups:
        count = len(group.units)
        if group.size > _PART_BYTES or count > _PART_FRAMES:
            raise ValueError("delivery GOP exceeds the part limit")
        if current and (size + group.size > target or frames + count > _PART_FRAMES):
            parts.append(current)
            current = []
            size = frames = 0
        current.append(group)
        size += group.size
        frames += count
    parts.append(current)
    if len(parts) > _MAX_PARTS:
        # Preserve complete, unusually large GOPs and the eight-attachment limit.
        if target < _PART_BYTES:
            return _split(groups, min(target + 1024 * 1024, _PART_BYTES))
        raise ValueError("delivery video exceeds the part count limit")
    return parts


def _jpeg_size(path):
    """Read the dimensions from FFmpeg's baseline JPEG without decoding it."""
    with path.open("rb") as stream:
        if stream.read(2) != b"\xff\xd8":
            return None
        while stream.read(1) == b"\xff":
            marker = stream.read(1)
            while marker == b"\xff":
                marker = stream.read(1)
            if not marker or marker in (b"\xd9", b"\xda"):
                break
            segment_size = int.from_bytes(stream.read(2), "big")
            if segment_size < 2:
                break
            if marker == b"\xc0" and segment_size >= 7:
                dimensions = stream.read(5)
                if len(dimensions) == 5:
                    width = int.from_bytes(dimensions[3:5], "big")
                    height = int.from_bytes(dimensions[1:3], "big")
                    return width, height
                break
            stream.seek(segment_size - 2, 1)
    return None
