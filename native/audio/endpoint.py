"""Local voice endpoints on consecutive 20 ms audio frames."""

from collections import deque
import threading

from native.audio import pcm


RATE = 48_000
FRAME_BYTES = RATE // 50 * 2


class Endpoint:
    """Preserve 400 ms of onset, then keep a bounded utterance through silence."""

    def __init__(self, detector=None, *, start_timeout=3, capture_limit=15, silence=.8):
        if not 0 < start_timeout <= capture_limit <= 30 or not 0 < silence <= capture_limit:
            raise ValueError("invalid endpoint duration")
        if detector is None:
            import webrtcvad

            detector = webrtcvad.Vad(2)
        self._detector = detector
        self._start_frames = round(start_timeout * 50)
        self._limit_frames = round(capture_limit * 50)
        self._silence_frames = round(silence * 50)
        self._history = deque(maxlen=10)
        self._lead = deque(maxlen=20)
        self._audio = bytearray()
        self._quiet = 0
        self._count = 0
        self.active = False
        self.reason = None
        self.ready = threading.Event()

    def feed(self, block, *, eligible=True):
        """Append mono S16LE and return True when this window is complete."""
        if self.reason is not None:
            return True
        if not isinstance(block, bytes) or len(block) != FRAME_BYTES:
            raise ValueError("expected one 20 ms mono PCM16LE frame")
        voiced = False
        if eligible:
            prepared = pcm.prepare_vad(block)
            if prepared is None:
                signal, samples = pcm.vad_python(block)
                loud = samples.std() > 45
            else:
                signal, loud = prepared
            voiced = bool(self._detector.is_speech(signal, RATE) and loud)
        self._count += 1
        self._history.append(voiced)
        if self.active:
            self._audio.extend(block)
        else:
            self._lead.append(block)
            if sum(self._history) >= 6:
                self.active = True
                self._audio.extend(b"".join(self._lead))
                self._lead.clear()
                self.ready.set()
        if voiced and sum(list(self._history)[-3:]) >= 2:
            self._quiet = 0
        else:
            self._quiet += 1

        if self.active and self._quiet >= self._silence_frames:
            self.reason = "silence"
        elif not self.active and self._count >= self._start_frames and (
            not any(self._history) or self._count >= self._start_frames + 10
        ):
            self.reason = "no_voice"
        elif self._count >= self._limit_frames:
            self.reason = "limit" if self.active else "no_voice"
        if self.reason is not None:
            self.ready.set()
        return self.reason is not None

    def speech(self):
        """Return a 16 kHz PCM16LE utterance, or empty bytes without a start."""
        return pcm.speech_copy(bytes(self._audio)) if self.active else b""
