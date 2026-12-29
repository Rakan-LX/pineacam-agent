"""Short-lived audio I/O for the separately launched live console."""

from array import array
from functools import partial
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
import unicodedata


PROMPT = "请在提示结束后说：松果应门。"
SPEAKER_TEXT = "您好，这里是松果应门。"
EXPECTED_REPLY = "松果应门"
_MIC_SECONDS = 4
_CLOUD_SECONDS = 16
_RATE = 48000


class AudioFailure(RuntimeError):
    pass


def _normalize(text):
    return "".join(ch for ch in text if not ch.isspace() and not unicodedata.category(ch).startswith("P"))


class _CloudSpeech:
    """Keep blocking network calls cancellable without leaving a model session."""

    def __init__(self, before_recognition):
        self._before_recognition = before_recognition

    def synthesize(self, text, *, stop):
        return _RATE, self._call("tts", text.encode(), stop)

    def transcribe(self, pcm, *, stop):
        self._before_recognition()
        return self._call("asr", pcm, stop).decode()

    @staticmethod
    def _call(operation, data, stop):
        if stop.is_set():
            raise AudioFailure
        # Only the parent holds the OTA busy lease. Bytes travel through private
        # process pipes, and diagnostics cannot reach service stderr.
        cmd = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), operation, str(os.getpid())]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as child:
            deadline = time.monotonic() + _CLOUD_SECONDS
            try:
                while not stop.is_set() and time.monotonic() < deadline:
                    try:
                        response, _ = child.communicate(data, timeout=.1)
                    except subprocess.TimeoutExpired:
                        data = None
                        continue
                    if child.returncode == 0 and not stop.is_set():
                        return response
                    break
                raise AudioFailure
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate()


def _cloud_worker(operation, parent_pid):
    if not all(stat.S_ISFIFO(os.fstat(fd).st_mode) for fd in (0, 1)):
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    # Protect the pipe protocol from stdout emitted by a library.
    with os.fdopen(os.dup(1), "wb") as reply, open(os.devnull, "wb") as null:
        os.dup2(null.fileno(), 1)
        from native.camera.worker import _watch_parent
        from tools.speech import DEFAULT_KEY_FILE, SpeechClient

        _watch_parent(int(parent_pid))
        speech = SpeechClient(DEFAULT_KEY_FILE, timeout=_CLOUD_SECONDS - 1)
        if operation == "tts":
            text = sys.stdin.buffer.read(128).decode()
            if text not in (PROMPT, SPEAKER_TEXT):
                return 2
            rate, pcm = speech.synthesize(text)
            if rate != _RATE:
                return 2
            reply.write(pcm)
        elif operation == "asr":
            limit = 5 * 16000 * 2
            pcm = sys.stdin.buffer.read(limit + 1)
            if not 0 < len(pcm) <= limit:
                return 2
            text = _normalize(speech.transcribe(pcm))
            result = "match" if text == EXPECTED_REPLY else "no_match" if text else "no_speech"
            reply.write(result.encode("ascii"))
        else:
            return 2
    return 0


def run_hardware(action, stop, phase, level):
    from core.voice import VoiceIO
    from native.audio import Endpoint, Microphone, Speaker

    if action == "mic":
        with Microphone(hardware=True) as microphone, microphone.subscribe() as audio:
            deadline = time.monotonic() + _MIC_SECONDS
            saw_audio = False
            while not stop.is_set() and time.monotonic() < deadline:
                frame = audio.take(.08)
                if frame is None:
                    if not microphone.running:
                        raise AudioFailure
                    continue
                samples = array("h")
                samples.frombytes(frame.pcm)
                if sys.byteorder != "little":
                    samples.byteswap()
                count = len(samples)
                mean = sum(samples) / count
                rms = math.sqrt(sum((sample - mean) ** 2 for sample in samples) / count)
                level(round(min(1.0, rms / 4096), 3))
                saw_audio = True
            if not saw_audio and not stop.is_set():
                raise AudioFailure
        return None

    microphone = Microphone(hardware=True)
    speaker = Speaker(hardware=True)

    def recognize():
        microphone.pause()
        phase("recognizing")

    speech = _CloudSpeech(recognize)
    voice = VoiceIO(microphone, speaker, speech, endpoint_factory=partial(
        Endpoint, start_timeout=3, capture_limit=5, silence=.55,
    ))
    try:
        if not voice.speak(SPEAKER_TEXT if action == "speaker" else PROMPT, stop=stop):
            raise AudioFailure
        if action == "speaker" or stop.wait(.2):
            return None
        phase("listening")
        microphone.start()
        return voice.listen(stop=stop) or "no_speech"
    finally:
        microphone.close()
        speaker.close()


def run_simulated(action, stop, phase, level):
    if action == "speaker":
        stop.wait(1.5)
        return None
    if action == "dialog":
        if stop.wait(.8):
            return None
        phase("listening")
        if stop.wait(2):
            return None
        phase("recognizing")
        return None if stop.wait(.5) else "match"
    start = time.monotonic()
    while not stop.wait(.05):
        elapsed = time.monotonic() - start
        if elapsed >= _MIC_SECONDS:
            break
        level(round(.15 + .5 * math.sin(5 * elapsed) ** 2, 3))
    return None


if __name__ == "__main__":
    try:
        result = _cloud_worker(*sys.argv[1:])
    except Exception:
        result = 1
    raise SystemExit(result)
