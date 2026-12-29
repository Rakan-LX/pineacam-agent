"""Encode QVGA frames for the in-memory ring and package a requested clip."""
import os
import re
import subprocess
import tempfile
import time
from fractions import Fraction
from itertools import chain
from pathlib import Path

WIDTH = 320
HEIGHT = 240
FPS = 15
AUDIO_RATE = 16000
_AAC_SAMPLES = 1024
AAC_DURATION = _AAC_SAMPLES / AUDIO_RATE
PCM_DURATION = .02
PCM_FRAME_BYTES = AUDIO_RATE // 50 * 2
_AAC_FRAME_BYTES = _AAC_SAMPLES * 2
# ADTS header prefix for MPEG-4 AAC LC, 16 kHz, without CRC.
_ADTS_PREFIX = b"\xff\xf1\x60"
RGB_BYTES = WIDTH * HEIGHT * 3
_TIMEOUT = 30
_NAL_START = re.compile(rb"\x00\x00(?:\x00)?\x01(.)", re.DOTALL)


class Encoder:
    """Encode one Annex B access unit per RGB888 frame with a closed 1 s GOP."""

    def __init__(self):
        try:
            import av
        except ImportError as exc:
            raise RuntimeError("PyAV is required for video capture") from exc

        codec = av.CodecContext.create("libx264", "w")
        codec.width = WIDTH
        codec.height = HEIGHT
        codec.pix_fmt = "yuv420p"
        codec.time_base = Fraction(1, FPS)
        codec.framerate = Fraction(FPS, 1)
        codec.thread_count = 1
        codec.bit_rate = 320_000
        codec.gop_size = FPS
        codec.max_b_frames = 0
        codec.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            # The VBV allows a short burst for the IDR while bounding the ring size.
            "x264-params": (
                "scenecut=0:open-gop=0:repeat-headers=1:annexb=1:"
                "vbv-maxrate=400:vbv-bufsize=60"
            ),
        }
        codec.open()
        self._codec = codec
        self._rgb = av.VideoFrame(WIDTH, HEIGHT, "rgb24")
        self._frame_number = 0

    def encode(self, rgb: bytes) -> tuple[bytes, bool]:
        if len(rgb) != RGB_BYTES:
            raise ValueError("expected a 320x240 RGB888 frame")
        self._rgb.planes[0].update(rgb)
        frame = self._rgb.reformat(format="yuv420p")
        frame.pts = self._frame_number
        frame.time_base = self._codec.time_base
        packets = self._codec.encode(frame)
        if len(packets) != 1:
            raise RuntimeError("H.264 encoder did not emit one packet for the frame")
        packet, = packets
        if packet.is_keyframe != (self._frame_number % FPS == 0):
            raise RuntimeError("H.264 encoder did not follow the keyframe interval")
        self._frame_number += 1
        return bytes(packet), packet.is_keyframe


class AudioEncoder:
    """Encode 20 ms PCM blocks and label the AAC packets by capture time."""

    def __init__(self):
        import av

        codec = av.CodecContext.create("aac", "w")
        codec.layout = "mono"
        codec.sample_rate = AUDIO_RATE
        codec.format = "fltp"
        codec.bit_rate = 48_000
        codec.thread_count = 1
        codec.time_base = Fraction(1, AUDIO_RATE)
        codec.options = {"aac_coder": "fast", "profile": "aac_low"}
        codec.open()
        if codec.frame_size != _AAC_SAMPLES:
            raise RuntimeError("AAC encoder requires an unexpected frame size")
        self._codec = codec
        self._pcm = av.AudioFrame(format="s16", layout="mono", samples=_AAC_SAMPLES)
        self._pcm.sample_rate = AUDIO_RATE
        self._resampler = av.AudioResampler(format="fltp", layout="mono", rate=AUDIO_RATE)
        self._buffer = bytearray()
        self._next_at = None
        self._pts = 0
        self._timestamps = {}

    def encode(self, at: float, pcm: bytes) -> list[tuple[float, bytes]]:
        if len(pcm) != PCM_FRAME_BYTES:
            raise ValueError("expected 20 ms of 16 kHz mono S16_LE PCM")
        if self._next_at is not None and abs(at - self._next_at) >= PCM_DURATION / 2:
            # A discontinuity can leave a partial AAC frame. Keep packets on
            # their original timeline and start the next frame at the new time.
            self._buffer.clear()
        self._next_at = at + PCM_DURATION
        frame_at = at - len(self._buffer) / (2 * AUDIO_RATE)
        self._buffer.extend(pcm)
        if len(self._buffer) < _AAC_FRAME_BYTES:
            return []

        self._pcm.planes[0].update(self._buffer[:_AAC_FRAME_BYTES])
        del self._buffer[:_AAC_FRAME_BYTES]
        frame, = self._resampler.resample(self._pcm)
        frame.pts = self._pts
        frame.time_base = self._codec.time_base
        self._timestamps[self._pts] = frame_at
        self._pts += _AAC_SAMPLES

        packets = []
        for packet in self._codec.encode(frame):
            if packet.pts < 0:
                continue  # AAC encoder priming has no captured samples.
            size = packet.size + 7
            header = _ADTS_PREFIX + bytes((
                0x40 | (size >> 11), (size >> 3) & 0xff, ((size & 7) << 5) | 0x1f, 0xfc,
            ))
            packets.append((self._timestamps.pop(packet.pts), header + bytes(packet)))
        return packets


def _check_stop(stop, deadline):
    if stop.is_set():
        raise RuntimeError("video mux cancelled")
    if time.monotonic() >= deadline:
        raise TimeoutError("video mux timed out")


def mux(video, audio, output: Path, stop, *, ffmpeg="ffmpeg"):
    """Stream copy H.264 and ADTS AAC snapshots to a private MP4 atomically."""
    deadline = time.monotonic() + _TIMEOUT
    _check_stop(stop, deadline)
    frames = iter(video)
    first = next(frames, b"")
    nal_types = {match[1][0] & 31 for match in _NAL_START.finditer(first)}
    if not {5, 7, 8}.issubset(nal_types):
        raise ValueError("video must start with an H.264 IDR and its parameter sets")

    output = Path(output)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".video-") as directory:
        path = Path(directory)
        with (path / "video.h264").open("wb") as stream:
            for frame in chain((first,), frames):
                _check_stop(stop, deadline)
                stream.write(frame)
        with (path / "audio.aac").open("wb") as stream:
            for packet in audio:
                _check_stop(stop, deadline)
                if len(packet) < 7 or packet[:3] != _ADTS_PREFIX:
                    raise ValueError("audio must contain complete ADTS AAC packets")
                size = ((packet[3] & 3) << 11) | (packet[4] << 3) | (packet[5] >> 5)
                if len(packet) != size:
                    raise ValueError("audio must contain complete ADTS AAC packets")
                stream.write(packet)
            if not stream.tell():
                raise ValueError("audio must contain ADTS AAC packets")

        staged = path / "clip.mp4"
        staged.touch(mode=0o600, exist_ok=False)
        args = [
            ffmpeg, "-nostdin", "-loglevel", "error", "-y",
            "-r", str(FPS), "-f", "h264", "-i", str(path / "video.h264"),
            "-f", "aac", "-i", str(path / "audio.aac"),
            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-bsf:a", "aac_adtstoasc",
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
        if process.returncode or not staged.stat().st_size:
            raise RuntimeError(f"ffmpeg failed to mux video (exit status {process.returncode})")
        os.replace(staged, output)
