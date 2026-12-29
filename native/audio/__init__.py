"""One ALSA microphone with independent recording and conversation input."""

from dataclasses import dataclass
import os
import select
import subprocess
import time

from native.audio import pcm
from native.audio.endpoint import Endpoint
from native.audio.speaker import Speaker
from native.stream import Capture


INPUT_RATE = 48_000
FRAME_SAMPLES = INPUT_RATE // 50
MIC_BYTES = FRAME_SAMPLES * 8
FRAME_BYTES = FRAME_SAMPLES * 2


@dataclass(frozen=True, slots=True)
class AudioFrame:
    seq: int
    at: float
    pcm: bytes


class Microphone(Capture):
    _device = "microphone"
    _supports_jpeg = False
    _record_capacity = 10
    _subscriber_capacity = 50

    def publish(self, block, at=None):
        """Inject one native 20 ms stereo S32_LE frame in synthetic mode."""
        run = self._synthetic()
        if not isinstance(block, bytes) or len(block) != MIC_BYTES:
            raise ValueError("expected one 20 ms stereo S32_LE block")
        return run.publish(AudioFrame, at, pcm.extract_left(block))

    def _capture(self, run):
        args = [
            "arecord", "-q", "-D", "hw:0,0", "-r", str(INPUT_RATE), "-f", "S32_LE",
            "-c", "2", "-t", "raw", "--buffer-time=160000", "--period-time=40000",
        ]
        raw = bytearray()
        next_at = None
        deadline = time.monotonic() + 2
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                fd = proc.stdout.fileno()
                while not run.stop.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("microphone stalled")
                    if not select.select([fd], [], [], min(.05, remaining))[0]:
                        continue
                    chunk = os.read(fd, 32_768)
                    if not chunk:
                        raise RuntimeError("microphone closed")
                    arrived = time.monotonic()
                    deadline = arrived + 2
                    raw.extend(chunk)
                    if len(raw) < MIC_BYTES:
                        continue
                    batch_start = arrived - len(raw) / (INPUT_RATE * 8)
                    if next_at is None or batch_start > next_at + .16:
                        next_at = batch_start
                    elif next_at > batch_start + .08:
                        next_at -= .001
                    consumed = 0
                    while consumed + MIC_BYTES <= len(raw) and not run.stop.is_set():
                        block = bytes(raw[consumed:consumed + MIC_BYTES])
                        run.publish(AudioFrame, next_at, pcm.extract_left(block))
                        next_at += .02
                        consumed += MIC_BYTES
                    del raw[:consumed]
            finally:
                if proc.poll() is None:
                    proc.kill()

    @staticmethod
    def _record_frame(frame):
        return pcm.speech_copy(frame.pcm)


__all__ = ["AudioFrame", "Endpoint", "Microphone", "Speaker"]
