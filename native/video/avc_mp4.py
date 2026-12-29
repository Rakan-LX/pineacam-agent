"""Package a bounded hardware AVC and AAC snapshot for the media worker."""

from collections.abc import Iterable
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time

from . import PART_SECONDS, _EPSILON, _time
from .codec import AAC_DURATION, AUDIO_RATE, _ADTS_PREFIX, _AAC_SAMPLES, _TIMEOUT, _check_stop
from .maix_avc import AccessUnit, MAX_AU_BYTES


VIDEO_FPS = 30
# Match the existing MP4 limit of both the media store and the Feishu adapter.
MAX_MP4_BYTES = 28 * 1024 * 1024
_NAL_START = re.compile(rb"\x00\x00(?:\x00)?\x01")


def _slice_header(data, start, end):
    # The first two Exp-Golomb fields are first_mb_in_slice and slice_type.
    prefix = data[start:min(end, start + 8)].replace(b"\x00\x00\x03", b"\x00\x00")
    bits = "".join(f"{byte:08b}" for byte in prefix)
    fields = []
    for _ in range(2):
        leading = bits.find("1")
        length = 2 * leading + 1
        if leading < 0 or length > len(bits):
            raise ValueError("truncated H.264 slice header")
        fields.append(int(bits[leading:length], 2) - 1)
        bits = bits[length:]
    return fields


def _inspect_access_unit(data):
    starts = _NAL_START.finditer(data)
    current = next(starts, None)
    if current is None or data[:current.start()].strip(b"\x00"):
        raise ValueError("expected an Annex B access unit")

    picture = None
    headers = []
    while current is not None:
        following = next(starts, None)
        start = current.end()
        end = following.start() if following is not None else len(data)
        current = following
        if end - start < 2 or data[start] & 0x80:
            raise ValueError("invalid H.264 NAL unit")
        kind = data[start] & 31
        if kind in (7, 8):
            if picture is not None or kind != 7 + len(headers):
                raise ValueError("H.264 SPS and PPS must precede the picture in order")
            headers.append(data[start:end].rstrip(b"\x00"))
        elif kind in (1, 5):
            first_mb, slice_type = _slice_header(data, start + 1, end)
            if slice_type not in ((2, 7) if kind == 5 else (0, 2, 5, 7)):
                raise ValueError("expected H.264 I/P slices without frame reordering")
            if ((first_mb == 0) != (picture is None)
                    or picture is not None and picture != kind):
                raise ValueError("expected one H.264 picture per access unit")
            picture = kind
        elif kind in (6, 9):
            if picture is not None:
                raise ValueError("H.264 AUD and SEI must precede the picture")
        elif kind != 12:
            raise ValueError("unsupported H.264 NAL unit")

    if picture is None:
        raise ValueError("H.264 access unit has no picture")
    if (picture == 5 or headers) and len(headers) != 2:
        raise ValueError("H.264 access unit must carry both SPS and PPS")
    return picture == 5, headers


def _write_video(units, destination, stop, deadline, max_bytes):
    previous = None
    parameters = None
    first_capture = None
    count = 0
    with destination.open("wb") as stream:
        for count, unit in enumerate(units, 1):
            _check_stop(stop, deadline)
            if (not isinstance(unit, AccessUnit) or unit.requested_fps != VIDEO_FPS
                    or type(unit.encoded) is not int or unit.encoded <= 0
                    or type(unit.captured) is not int or unit.captured < unit.encoded
                    or type(unit.keyframe) is not bool
                    or not isinstance(unit.data, bytes) or not 0 < len(unit.data) <= MAX_AU_BYTES):
                raise ValueError("expected a complete 30 fps hardware AccessUnit")
            capture_at = _time(unit.capture_at)
            if previous is None:
                first_capture = capture_at
            elif (unit.encoded != previous.encoded + 1 or unit.captured != previous.captured + 1
                  or capture_at <= previous.capture_at):
                raise ValueError("H.264 capture or access unit sequence is discontinuous")
            if abs(capture_at - first_capture - (count - 1) / VIDEO_FPS) > AAC_DURATION:
                raise ValueError("H.264 capture drift exceeds one AAC frame")
            if count > PART_SECONDS * VIDEO_FPS:
                raise ValueError("H.264 clip duration exceeds the part limit")
            if stream.tell() + len(unit.data) > max_bytes:
                raise ValueError("encoded clip exceeds the byte limit")

            keyframe, headers = _inspect_access_unit(unit.data)
            if keyframe != unit.keyframe:
                raise ValueError("H.264 keyframe flag does not match IDR")
            if count == 1:
                if not keyframe:
                    raise ValueError("H.264 clip must start with an IDR")
                parameters = headers
            elif headers and headers != parameters:
                raise ValueError("H.264 SPS or PPS changed within the clip")
            stream.write(unit.data)
            previous = unit
        if not count:
            raise ValueError("H.264 clip is empty")
        return count, stream.tell()


def _valid_aac(packet):
    if (not isinstance(packet, bytes) or len(packet) <= 7 or packet[:3] != _ADTS_PREFIX
            or packet[3] >> 6 != 1 or packet[6] & 3):
        return False
    size = ((packet[3] & 3) << 11) | (packet[4] << 3) | (packet[5] >> 5)
    return len(packet) == size


def _write_audio(samples, destination, start, frames, stop, deadline, remaining_bytes):
    count = frames * AUDIO_RATE // (VIDEO_FPS * _AAC_SAMPLES)
    if not count:
        raise ValueError("clip is too short for an AAC frame")
    previous = -math.inf
    written = 0
    with destination.open("wb") as stream:
        for at, packet in samples:
            _check_stop(stop, deadline)
            at = _time(at)
            if at <= previous:
                raise ValueError("AAC capture time must advance")
            previous = at
            offset = (at - start + _EPSILON) / AAC_DURATION + 0.5
            if not 0 <= offset < count:
                continue
            if int(offset) != written:
                raise ValueError("AAC clip has missing or duplicate packets")
            if not _valid_aac(packet):
                raise ValueError("expected one mono 16 kHz AAC-LC frame in ADTS")
            if stream.tell() + len(packet) > remaining_bytes:
                raise ValueError("encoded clip exceeds the byte limit")
            stream.write(packet)
            written += 1
        if written != count:
            raise ValueError("AAC clip has missing packets")


def mux_access_units(
    video: Iterable[AccessUnit],
    audio: Iterable[tuple[float, bytes]],
    output: Path,
    stop: threading.Event | None = None,
    *,
    start_at: float,
    max_bytes: int = MAX_MP4_BYTES,
    ffmpeg: str = "ffmpeg",
) -> None:
    """Stream copy contiguous AVC and AAC into an independently playable MP4.

    The caller supplies the capture time of the first IDR on the audio clock.
    Call on a background worker with finite snapshots from a single encoder.
    """
    if type(max_bytes) is not int or not 0 < max_bytes <= MAX_MP4_BYTES:
        raise ValueError("invalid MP4 byte limit")
    start = _time(start_at)
    if stop is None:
        stop = threading.Event()
    deadline = time.monotonic() + _TIMEOUT
    _check_stop(stop, deadline)
    output = Path(output)

    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".avc-mp4-") as directory:
        path = Path(directory)
        raw_video, raw_audio = path / "video.h264", path / "audio.aac"
        frames, video_bytes = _write_video(video, raw_video, stop, deadline, max_bytes)
        _write_audio(audio, raw_audio, start, frames, stop, deadline, max_bytes - video_bytes)
        staged = path / "clip.mp4"
        staged.touch(mode=0o600, exist_ok=False)
        args = [
            ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-xerror",
            "-framerate", str(VIDEO_FPS), "-f", "h264", "-i", str(raw_video),
            "-f", "aac", "-i", str(raw_audio),
            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
            "-bsf:v", f"setts=ts=N:duration=1:time_base=1/{VIDEO_FPS}",
            "-bsf:a", "aac_adtstoasc", "-video_track_timescale", str(VIDEO_FPS),
            "-movflags", "+faststart", "-f", "mp4", str(staged),
        ]
        _check_stop(stop, deadline)
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        try:
            while process.poll() is None:
                _check_stop(stop, deadline)
                stop.wait(.05)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)

        _check_stop(stop, deadline)
        if process.returncode:
            raise RuntimeError(f"ffmpeg failed to mux hardware video (exit status {process.returncode})")
        size = staged.stat().st_size
        if not size:
            raise RuntimeError("ffmpeg produced an empty MP4")
        if size > max_bytes:
            raise ValueError("MP4 output exceeds the byte limit")
        os.replace(staged, output)
