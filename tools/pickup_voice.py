"""Verified prompt audio and isolated MiniCPM-o generation for pickup."""

from functools import lru_cache
from hashlib import sha256
import io
from pathlib import Path
import time
from unicodedata import category
import wave

from core.models import MAPError
from native.audio import FRAME_BYTES
from skills.delivery.realtime import (
    PICKUP_PURPOSE_QUESTION, PICKUP_RETRY_QUESTION, PICKUP_VERIFICATION_QUESTION,
)
from tools.omni import OmniSession, UNIT_BYTES


_DIGITS = "零一二三四五六七八九"
_DIGIT_INSTRUCTIONS = (
    "你是中文数字播报器。只朗读输入的四个中文数字，每个数字依次清晰读一次。"
    "不加任何开场、解释或结束语。读完立即停止。"
)
_QUESTION_INSTRUCTIONS = (
    "你是普通话播报器。收到板端的文字朗读指令后，马上出声朗读指令中引号里的整句话。"
    "只读引号里的文字，读一次。不回答问题，不改写或添加内容，读完立即停止。"
)
_QUESTIONS = frozenset((
    PICKUP_PURPOSE_QUESTION, PICKUP_VERIFICATION_QUESTION, PICKUP_RETRY_QUESTION,
))
_SILENCE = bytes(UNIT_BYTES)
_MIN_PCM = 48_000
_MAX_DIGIT_PCM = 48_000 * 2 * 36 // 10
# A validated question is offered to the speaker as a single buffer.
_MAX_QUESTION_PCM = FRAME_BYTES * 192
_MAX_TRANSCRIPT = 48
_AUDIO_TAIL = .32
_QUESTION_AUDIO_WAIT = 1.25
_TIMEOUT = 8
_ASSETS = Path(__file__).resolve().parents[1] / "skills" / "delivery" / "assets"
_OPENING_PATH = _ASSETS / "pickup-purpose.wav"
_OPENING_SHA256 = "83271fa10c67b10c233534f6e92f5a412beea605533c37ba1c0a10ecfddf77b3"
_OPENING_SAMPLES = 104_640
_VERIFICATION_PATH = _ASSETS / "pickup-verification.wav"
_VERIFICATION_SHA256 = "e01cc0f81a230da72589586da9eb60d7be416dab49679bd42547836eb36bd5ba"
_VERIFICATION_SAMPLES = 107_520


@lru_cache(maxsize=1)
def load_verified_pickup_opening():
    """Load the qualified 48 kHz mono opening, with no runtime model call."""
    return _load_verified_prompt(_OPENING_PATH, _OPENING_SHA256, _OPENING_SAMPLES)


@lru_cache(maxsize=1)
def load_verified_pickup_verification():
    """Load the qualified 48 kHz mono phone suffix question."""
    return _load_verified_prompt(_VERIFICATION_PATH, _VERIFICATION_SHA256, _VERIFICATION_SAMPLES)


def _load_verified_prompt(path, expected_sha256, samples):
    try:
        with path.open("rb") as source:
            raw = source.read(_MAX_QUESTION_PCM + 4097)
        if sha256(raw).hexdigest() != expected_sha256:
            raise MAPError("pickup_prompt_asset")
        with wave.open(io.BytesIO(raw), "rb") as source:
            params = source.getparams()
            if (params.nchannels, params.sampwidth, params.framerate,
                params.nframes, params.comptype) != (1, 2, 48_000, samples, "NONE"):
                raise MAPError("pickup_prompt_asset")
            pcm = source.readframes(samples)
    except (OSError, EOFError, wave.Error):
        raise MAPError("pickup_prompt_asset") from None
    if len(pcm) != samples * 2 or not any(pcm):
        raise MAPError("pickup_prompt_asset")
    return pcm


class _Deadline:
    def __init__(self, stop, cancelled, expires_at):
        self._stop = stop
        self._cancelled = cancelled
        self._expires_at = expires_at
        self._deadline = time.monotonic() + _TIMEOUT

    def is_set(self):
        return (self._stop.is_set() or time.monotonic() >= self._deadline
                or time.time() >= self._expires_at
                or (self._cancelled is not None and self._cancelled.is_set()))

    def check(self):
        if self.is_set():
            raise MAPError("cancelled")


def _matches_digits(text, digits):
    if not isinstance(text, str) or len(text) > _MAX_TRANSCRIPT:
        return False
    normalized = "".join(c for c in text if c not in " ，、。,.！!\t\r\n")
    return normalized.translate(str.maketrans("0123456789幺", _DIGITS + "一")) == digits


def _question_words(text):
    return "".join(c for c in text if not c.isspace() and not category(c).startswith("P"))


class _ShortVoice:
    """Open a fresh session with a black image and silent audio."""

    def __init__(self, key_file, *, stop, expires_at, factory=OmniSession):
        self._key_file = key_file
        self._factory = factory
        self._stop = stop
        self._expires_at = expires_at

    def _generate(self, text, stop, *, instructions, matches, max_pcm, audio_wait=_AUDIO_TAIL):
        deadline = _Deadline(self._stop, stop, self._expires_at)
        deadline.check()
        from native.camera.jpeg import encode

        # Reuse the verified video protocol without opening a camera or microphone.
        blank = encode(bytes(640 * 360 * 3), 640, 360)
        deadline.check()
        model = self._factory(self._key_file, timeout=_TIMEOUT)
        with model.connect(instructions=instructions, stop=deadline) as session:
            deadline.check()
            session.send_text(text)
            result = self._read(session, blank, matches, max_pcm, deadline, audio_wait)
        deadline.check()
        return result

    @staticmethod
    def _read(session, blank, matches, max_pcm, deadline, audio_wait):
        pcm = bytearray()
        audible = False
        words = ""
        ended = False
        committed = False
        last_data = None
        for _ in range(10):
            deadline.check()
            session.send_unit(_SILENCE, blank)
            committed = False
            while True:
                deadline.check()
                event = session.recv(timeout=.06)
                if event is None:
                    # The protocol can finish the text turn before its final PCM.
                    if committed and ended:
                        idle = time.monotonic() - last_data
                        if len(pcm) >= _MIN_PCM and audible:
                            if idle >= _AUDIO_TAIL:
                                return bytes(pcm)
                        elif idle >= audio_wait:
                            raise MAPError("pickup_audio")
                    continue
                kind = event["type"]
                if kind == "response.spoken.delta":
                    chunk, text = event["pcm48"], event.get("text", "")
                    if (not isinstance(text, str) or (ended and text.strip())
                            or len(words) + len(text) > _MAX_TRANSCRIPT):
                        raise MAPError("pickup_transcript")
                    words += text
                    if (not isinstance(chunk, bytes) or len(chunk) % 2
                            or len(pcm) + len(chunk) > max_pcm):
                        raise MAPError("pickup_audio")
                    pcm.extend(chunk)
                    if chunk:
                        audible = audible or any(chunk)
                        last_data = time.monotonic()
                elif kind == "response.spoken.end" and event.get("reason") == "turn_eos":
                    if ended or not matches(event.get("full_text")) or (words and not matches(words)):
                        raise MAPError("pickup_transcript")
                    ended = True
                    last_data = time.monotonic()
                elif kind == "response.tool_call.done":
                    raise MAPError("pickup_protocol")
                elif kind == "response.unit.committed":
                    if not ended:
                        break
                    committed = True
                    last_data = time.monotonic()
        raise MAPError("pickup_incomplete")


class PickupVoice(_ShortVoice):
    """Generate a four-digit code after local authorization."""

    def __call__(self, code):
        return self.generate(code, None)

    def generate(self, code, stop):
        if not isinstance(code, str) or len(code) != 4 or not code.isascii() or not code.isdigit():
            raise MAPError("pickup_format")
        digits = "".join(_DIGITS[int(d)] for d in code)
        return self._generate(
            "，".join(digits) + "。", stop, instructions=_DIGIT_INSTRUCTIONS,
            matches=lambda text: _matches_digits(text, digits), max_pcm=_MAX_DIGIT_PCM,
        )


class PickupPromptVoice(_ShortVoice):
    """Return verified audio or generate an approved pickup question."""

    def __init__(
        self, key_file, *, stop, expires_at, factory=OmniSession, opening_audio=None, verification_audio=None,
    ):
        super().__init__(key_file, stop=stop, expires_at=expires_at, factory=factory)
        self._local_audio = {
            PICKUP_PURPOSE_QUESTION: opening_audio,
            PICKUP_VERIFICATION_QUESTION: verification_audio,
        }

    def __call__(self, question):
        return self.generate(question, None)

    def generate(self, question, stop):
        if not isinstance(question, str) or question not in _QUESTIONS:
            raise MAPError("pickup_format")
        load_audio = self._local_audio.get(question)
        if load_audio is not None:
            deadline = _Deadline(self._stop, stop, self._expires_at)
            deadline.check()
            pcm = load_audio()
            deadline.check()
            return pcm
        expected = _question_words(question)

        def matches(text):
            return (isinstance(text, str) and len(text) <= _MAX_TRANSCRIPT
                    and _question_words(text) == expected)

        request = f"请立即逐字朗读引号内的整句话，只读一次：“{question}”"
        return self._generate(
            request, stop, instructions=_QUESTION_INSTRUCTIONS,
            matches=matches, max_pcm=_MAX_QUESTION_PCM, audio_wait=_QUESTION_AUDIO_WAIT,
        )
