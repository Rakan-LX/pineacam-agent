"""Bounded MAP speech protocols. The client never opens local audio devices."""

import argparse
from array import array
import base64
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import http.client
import io
import json
import math
from pathlib import Path
from queue import Empty, Queue
import sys
from threading import BoundedSemaphore, Event, Thread
import time
import wave

from core.models import MAPError, _json_object, _read_key
from native.busy import BusyLease


ASR_URL = "wss://api.modelbest.cn/v1/realtime?mode=chat&model=MiniCPM-o-4.5-Realtime"
TTS_URL = "https://api.modelbest.cn/v1/audio/speech"
DEFAULT_KEY_FILE = Path("/root/.config/pineacam-door/modelbest.key")
VOICE_REFERENCE = Path("/opt/pineacam-door/greet-76fb1964fdab.wav")
VOICE_SHA256 = "721384370f3ae7ff29e1d425f80b03b2707c6e86214d65aaa49b23bf21a8a829"
ASR_RATE = 16_000
TTS_RATE = 48_000
MAX_CAPTURE_SECONDS = 15
MAX_PLAYBACK_SECONDS = 30
MAX_TEXT = 500
MAX_TRANSCRIPT = 120
_MAX_WAV = 3_500_000
_MAX_LINE = 512 * 1024
_MAX_REFERENCE = 5 * 1024 * 1024


def _samples(pcm):
    data = array("h")
    data.frombytes(pcm)
    if sys.byteorder != "little":
        data.byteswap()
    return data


def _model_audio(pcm):
    if (not isinstance(pcm, bytes) or not pcm or len(pcm) % 2
            or len(pcm) > 2 * ASR_RATE * MAX_CAPTURE_SECONDS):
        raise MAPError("audio_format")
    data = _samples(pcm)
    # Check 20 ms windows and exclude constant input before connecting to MAP.
    for start in range(0, len(data), 320):
        block = data[start:start + 320]
        n = len(block)
        power = sum(i * i for i in block) * n - sum(block) ** 2
        if power > (45 * n) ** 2:
            break
    else:
        return None
    mean = sum(data) / len(data)
    scale = max(4096, max(data) - mean, mean - min(data))
    signal = array("f", ((value - mean) / scale for value in data))
    if sys.byteorder != "little":
        signal.byteswap()
    return base64.b64encode(signal.tobytes()).decode("ascii")


def _decode_wav(data, rate, max_seconds, *, streamed=False):
    try:
        with wave.open(io.BytesIO(data), "rb") as source:
            frames = source.getnframes()
            # VoxCPM2 uses the RIFF sentinel while streaming mono PCM16.
            if (streamed and frames == 0x7fffffff
                    and data[36:44] == b"data\xff\xff\xff\xff"):
                if (len(data) - 44) % 2:
                    raise MAPError("wav_format")
                frames = (len(data) - 44) // 2
            if (source.getnchannels() != 1 or source.getsampwidth() != 2
                    or source.getframerate() != rate or not 0 < frames <= max_seconds * rate):
                raise MAPError("wav_format")
            pcm = source.readframes(frames)
    except (wave.Error, EOFError, OSError) as exc:
        raise MAPError("wav_format") from None
    if len(pcm) != 2 * frames:
        raise MAPError("wav_format")
    return pcm


def reference_wav(path=VOICE_REFERENCE):
    """Read only bytes matching the fixed synthetic reference."""
    try:
        with Path(path).open("rb") as source:
            data = source.read(_MAX_REFERENCE + 1)
    except (OSError, ValueError, TypeError):
        raise MAPError("reference_unavailable") from None
    if len(data) > _MAX_REFERENCE or sha256(data).hexdigest() != VOICE_SHA256:
        raise MAPError("reference_mismatch")
    _decode_wav(data, TTS_RATE, MAX_PLAYBACK_SECONDS)
    return data


def _prompt_level(pcm):
    """Match the verified greeting's level and shorten a long silent tail."""
    samples = _samples(pcm)
    last = next((i for i in range(len(samples) - 1, -1, -1) if abs(samples[i]) > 32), None)
    if last is None:
        raise MAPError("empty_audio")
    if len(samples) - last > 24_000:
        del samples[last + 9601:]
    mean = sum(samples) / len(samples)
    rms = math.sqrt(sum((sample - mean) ** 2 for sample in samples) / len(samples))
    if rms < 64:
        return pcm[:2 * len(samples)]
    peak = max(max(samples), -min(samples))
    gain = min(2333 / rms, 2.0, 32_000 / peak)
    output = array("h", (int(sample * gain) for sample in samples))
    if sys.byteorder != "little":
        output.byteswap()
    return output.tobytes()


@contextmanager
def _http_stream(url, *, headers, body, timeout):
    if url != TTS_URL:
        raise MAPError("endpoint")
    conn = http.client.HTTPSConnection("api.modelbest.cn", timeout=min(5, timeout))
    try:
        conn.request("POST", "/v1/audio/speech", body, headers)
        with conn.getresponse() as response:
            yield response.status, iter(lambda: response.readline(_MAX_LINE + 1), b"")
    finally:
        conn.close()


def _socket(url, *, headers, timeout):
    if url != ASR_URL:
        raise MAPError("endpoint")
    from websockets.sync.client import connect

    return connect(
        url, additional_headers=headers, open_timeout=min(5, timeout),
        close_timeout=1, proxy=None, max_size=_MAX_LINE,
    )


class _Stopped:
    def __init__(self, external, deadline):
        self._external = external
        self._deadline = deadline
        self.cancel = Event()

    def is_set(self):
        return (self.cancel.is_set() or time.monotonic() >= self._deadline
                or (self._external is not None and self._external.is_set()))


class SpeechClient:
    """Speech clients share the gateway key format and close their own sessions."""

    def __init__(self, key_file=None, *, http_transport=None, ws_connect=None,
                 reference_path=None, busy_path=None, timeout=36):
        if (type(timeout) not in (int, float) or not math.isfinite(timeout)
                or not 0 < timeout <= 60):
            raise ValueError("invalid speech timeout")
        self._key = _read_key(key_file) if key_file is not None else None
        self._http = _http_stream if http_transport is None else http_transport
        self._ws = _socket if ws_connect is None else ws_connect
        self._reference = VOICE_REFERENCE if reference_path is None else Path(reference_path)
        self._busy_path = busy_path
        self._timeout = timeout
        self._slots = BoundedSemaphore(1)

    def _call(self, operation, external):
        if external is not None and external.is_set():
            raise MAPError("cancelled")
        if not self._slots.acquire(blocking=False):
            raise MAPError("busy")
        deadline = time.monotonic() + self._timeout
        stop = _Stopped(external, deadline)
        result = Queue(maxsize=1)

        def run():
            lease = BusyLease(self._busy_path) if self._busy_path is not None else nullcontext()
            try:
                with lease:
                    if stop.is_set():
                        raise MAPError("cancelled")
                    outcome = operation(stop)
            except MAPError as error:
                outcome = MAPError(error.kind, error.status)
            except TimeoutError:
                outcome = MAPError("timeout")
            except Exception:
                outcome = MAPError("speech_transport")
            finally:
                self._slots.release()
            result.put_nowait(outcome)

        try:
            Thread(target=run, name="map-speech", daemon=True).start()
        except RuntimeError:
            self._slots.release()
            raise MAPError("speech_transport") from None
        try:
            while not stop.is_set():
                try:
                    outcome = result.get(timeout=min(.05, max(0, deadline - time.monotonic())))
                except Empty:
                    continue
                if stop.is_set():
                    break
                if isinstance(outcome, MAPError):
                    raise outcome
                return outcome
            raise MAPError("timeout" if time.monotonic() >= deadline else "cancelled")
        finally:
            stop.cancel.set()

    def _headers(self, transport, default):
        if self._key is not None:
            return {"Authorization": "Bearer " + self._key}
        if transport is default:
            raise MAPError("key_required")
        return {}

    def transcribe(self, pcm16k, *, stop=None):
        """Submit one non-silent PCM16LE turn and return final text."""
        if stop is not None and stop.is_set():
            raise MAPError("cancelled")
        data = _model_audio(pcm16k)
        if data is None:
            return ""
        headers = self._headers(self._ws, _socket)
        return self._call(lambda cancel: self._asr(data, headers, cancel), stop)

    def _asr(self, audio, headers, stop):
        request = {
            "messages": [{"role": "user", "content": [
                {"type": "audio", "data": audio},
                {"type": "text", "text": "请逐字转录这段中文语音，只输出语音中的内容。"},
            ]}],
            "omni_mode": True, "streaming": True, "use_tts_template": False,
            "tts": {"enabled": False}, "enable_thinking": False,
            "generation": {"max_new_tokens": 100},
        }
        message = json.dumps({"type": "input.append", "input": request}, ensure_ascii=False)
        for _ in range(2):
            if stop.is_set():
                raise MAPError("cancelled")
            with self._ws(ASR_URL, headers=headers, timeout=self._timeout) as ws:
                if not self._initialize(ws, stop):
                    continue
                if stop.is_set():
                    raise MAPError("cancelled")
                ws.send(message)
                # After submission, a failure or uncertain send ends this turn.
                return self._transcript(ws, stop)
        raise MAPError("asr_handshake")

    @staticmethod
    def _receive(ws, stop, seconds):
        deadline = time.monotonic() + seconds
        while not stop.is_set() and time.monotonic() < deadline:
            try:
                raw = ws.recv(timeout=min(.25, max(0, deadline - time.monotonic())))
            except TimeoutError:
                continue
            if not isinstance(raw, (str, bytes)) or len(raw) > _MAX_LINE:
                raise MAPError("asr_protocol")
            try:
                yield _json_object(raw)
            except (ValueError, RecursionError):
                raise MAPError("asr_protocol") from None

    def _initialize(self, ws, stop):
        sent = False
        for event in self._receive(ws, stop, 8):
            kind = event.get("type")
            if kind == "error":
                return False
            if kind == "session.queue_done" and not sent:
                ws.send('{"type":"session.init","payload":{}}')
                sent = True
            elif kind == "session.created":
                return True
        return False

    def _transcript(self, ws, stop):
        words = ""
        for event in self._receive(ws, stop, 22):
            kind = event.get("type")
            if kind == "error":
                raise MAPError("asr_rejected")
            if kind == "response.output.delta" and event.get("kind") == "text":
                part = event.get("text")
                if isinstance(part, str):
                    words += part[:MAX_TRANSCRIPT - len(words)]
            elif kind == "response.done":
                if event.get("reason") in ("length", "error", "cancelled"):
                    raise MAPError("asr_incomplete")
                text = event.get("text") or words
                if not isinstance(text, str):
                    raise MAPError("asr_protocol")
                return text.strip()[:MAX_TRANSCRIPT]
        raise MAPError("asr_incomplete")

    def synthesize(self, text, *, stop=None):
        """Synthesize one text with the original fixed reference. No alternate voice."""
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            raise MAPError("tts_text")
        headers = self._headers(self._http, _http_stream)
        headers.update({"Content-Type": "application/json", "Accept": "text/event-stream"})
        return self._call(lambda cancel: self._sse(text, headers, cancel), stop)

    def _sse(self, text, headers, stop):
        reference = base64.b64encode(reference_wav(self._reference)).decode("ascii")
        body = json.dumps({
            "model": "VoxCPM2", "input": text, "response_format": "wav",
            "ref_audio": "data:audio/wav;base64," + reference,
        }, ensure_ascii=False).encode("utf-8")
        if stop.is_set():
            raise MAPError("cancelled")
        data = bytearray()
        with self._http(TTS_URL, headers=headers, body=body, timeout=self._timeout) as response:
            status, lines = response
            if type(status) is not int or not 100 <= status <= 599:
                raise MAPError("tts_protocol")
            if status != 200:
                raise MAPError("tts_http", status)
            for count, line in enumerate(lines, 1):
                if stop.is_set():
                    raise MAPError("cancelled")
                if count > 20_000 or not isinstance(line, bytes) or len(line) > _MAX_LINE:
                    raise MAPError("tts_protocol")
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    break
                try:
                    event = _json_object(payload)
                    kind = event.get("type")
                    if kind == "speech.audio.done":
                        break
                    if kind == "error":
                        raise MAPError("tts_rejected")
                    if kind == "speech.audio.delta":
                        data.extend(base64.b64decode(event.get("audio") or event["delta"], validate=True))
                except (TypeError, ValueError, KeyError, RecursionError):
                    raise MAPError("tts_protocol") from None
                if len(data) > _MAX_WAV:
                    raise MAPError("tts_protocol")
            else:
                raise MAPError("tts_incomplete")
        pcm = _decode_wav(data, TTS_RATE, MAX_PLAYBACK_SECONDS, streamed=True)
        return TTS_RATE, _prompt_level(pcm)


def main(argv=None):
    """Run one explicit cloud probe against test input, without hardware."""
    from native.busy import BUSY_PATH

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    parser.add_argument("--busy-path", type=Path, default=BUSY_PATH)
    commands = parser.add_subparsers(dest="command", required=True)
    asr = commands.add_parser("asr")
    asr.add_argument("--synthetic-wav", type=Path, required=True)
    asr.add_argument("--expect", help="Compare with the synthetic phrase without printing the result")
    tts = commands.add_parser("tts")
    tts.add_argument("--text", required=True)
    tts.add_argument("--reference", type=Path, default=VOICE_REFERENCE)
    tts.add_argument("--output", type=Path, help="Optional new WAV file for the synthetic prompt")
    args = parser.parse_args(argv)
    try:
        client = SpeechClient(
            args.key_file, reference_path=getattr(args, "reference", None), busy_path=args.busy_path,
        )
        if args.command == "asr":
            with args.synthetic_wav.open("rb") as source:
                data = source.read(_MAX_WAV + 1)
            if len(data) > _MAX_WAV:
                raise MAPError("wav_format")
            pcm = _decode_wav(data, ASR_RATE, MAX_CAPTURE_SECONDS)
            result = client.transcribe(pcm)
            matches = None if args.expect is None else result == args.expect
            print(json.dumps({"transcribed": bool(result), "characters": len(result), "matches": matches}))
            return int(not result or matches is False)
        rate, pcm = client.synthesize(args.text)
        if args.output is not None:
            with args.output.open("xb") as target, wave.open(target, "wb") as output:
                output.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                output.writeframes(pcm)
        print(json.dumps({"synthesized": True, "rate": rate, "samples": len(pcm) // 2}))
        return 0
    except (MAPError, OSError) as error:
        print(str(error) if isinstance(error, MAPError) else "speech file error", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
