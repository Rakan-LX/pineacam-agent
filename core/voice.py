"""Local voice windows and adapters for the platform's authorized actions."""

from collections import deque
from dataclasses import dataclass
from threading import Event, Lock, Thread
import time

from core.models import MAPError
from core.scheduler import ActionResult
from native.audio import Endpoint, FRAME_BYTES, INPUT_RATE
from native.audio.echo import Echo
from tools.speech import MAX_CAPTURE_SECONDS, MAX_PLAYBACK_SECONDS, MAX_TEXT, MAX_TRANSCRIPT


VOLUME = 70
ECHO_TAIL = .18
_AUDIO_WAIT = .05
_FRAME_STALL = 2
_ZERO = bytes(FRAME_BYTES)


class VoiceError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class VoiceTurn:
    played: bool
    text: str
    interrupted: bool


class _Stop:
    def __init__(self, *signals, allowed=None):
        self._signals = signals
        self._allowed = allowed

    def is_set(self):
        return (any(signal is not None and signal.is_set() for signal in self._signals)
                or (self._allowed is not None and not self._allowed()))


class _Playback:
    def __init__(self):
        self.finished = Event()
        self.interrupt = Event()
        self.played = False
        self.error = None


class VoiceIO:
    """Subscribe to the one microphone owned by the station's capture lifecycle."""

    def __init__(self, microphone, speaker, speech, *, endpoint_factory=Endpoint,
                 echo_factory=Echo, clock=time.monotonic):
        self._mic = microphone
        self._speaker = speaker
        self._speech = speech
        self._endpoint = endpoint_factory
        self._echo = echo_factory
        self._clock = clock
        self._turn = Lock()
        self._playing = Lock()
        self._quiet_at = float("-inf")

    def _begin(self):
        if not self._turn.acquire(blocking=False):
            raise VoiceError("voice_busy")

    def _synthesize(self, text, stop):
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            raise VoiceError("voice_text")
        try:
            rate, audio = self._speech.synthesize(text, stop=stop)
        except MAPError:
            raise
        except Exception:
            raise VoiceError("voice_synthesis") from None
        if (rate != INPUT_RATE or not isinstance(audio, bytes) or not audio
                or len(audio) % 2 or len(audio) > MAX_PLAYBACK_SECONDS * INPUT_RATE * 2):
            raise VoiceError("voice_audio_format")
        return rate, audio

    def _play(self, audio, stop):
        if not self._playing.acquire(blocking=False):
            raise VoiceError("speaker_busy")
        try:
            if stop.is_set():
                return False
            return self._speaker.play(*audio, stop=stop, volume=VOLUME) is True
        except Exception:
            raise VoiceError("speaker_error") from None
        finally:
            self._quiet_at = self._clock() + ECHO_TAIL
            self._playing.release()

    def speak(self, text, *, stop=None):
        self._begin()
        try:
            signal = _Stop(stop)
            if signal.is_set():
                return False
            audio = self._synthesize(text, signal)
            return self._play(audio, signal)
        finally:
            self._turn.release()

    def listen(self, *, stop=None):
        self._begin()
        try:
            return self._recognize(self._capture(_Stop(stop)), _Stop(stop))
        finally:
            self._turn.release()

    def exchange(self, text, *, stop=None, listen_stop=None):
        """Play and capture under simultaneous speak and listen authorization.

        A confirmed clean early response stops the prompt. An interrupted
        prompt is reported separately from a prompt that finished.
        """
        self._begin()
        try:
            speaking = _Stop(stop)
            listening = _Stop(stop, listen_stop)
            if speaking.is_set():
                return VoiceTurn(False, "", False)
            audio = self._synthesize(text, speaking)
            if speaking.is_set():
                return VoiceTurn(False, "", False)
            if listening.is_set():
                return VoiceTurn(self._play(audio, speaking), "", False)
            try:
                processor = self._echo() if self._echo is not None else None
            except (RuntimeError, OSError):
                processor = None
            if processor is None:
                played = self._play(audio, speaking)
                pcm = self._capture(listening) if played else b""
                return VoiceTurn(played, self._recognize(pcm, listening), False)
            try:
                return self._duplex(audio, speaking, listening, processor)
            finally:
                processor.close()
        finally:
            self._turn.release()

    def _duplex(self, audio, speaking, listening, processor):
        playback = _Playback()
        abort = Event()
        speaker_stop = _Stop(speaking, abort, playback.interrupt)
        limit = len(audio[1]) / (2 * INPUT_RATE) + 4

        def play():
            try:
                playback.played = self._play(audio, speaker_stop)
            except VoiceError as error:
                playback.error = error
            finally:
                playback.finished.set()

        # Subscribe before opening the speaker to retain the visitor's onset.
        try:
            subscription = self._mic.subscribe()
        except Exception:
            raise VoiceError("microphone_unavailable") from None
        with subscription:
            worker = Thread(target=play, name="door-voice-play", daemon=True)
            worker.start()
            try:
                pcm = self._collect(
                    subscription, listening, playback=playback, processor=processor, extra=limit,
                )
                # Losing listen leaves an independently authorized prompt playing.
                deadline = self._clock() + limit
                while not speaking.is_set() and not playback.finished.wait(_AUDIO_WAIT):
                    if self._clock() >= deadline:
                        raise VoiceError("speaker_timeout")
                if playback.error is not None:
                    raise playback.error
                interrupted = playback.interrupt.is_set() and not playback.played
                if not (playback.played or interrupted) or listening.is_set():
                    pcm = b""
                return VoiceTurn(playback.played, self._recognize(pcm, listening), interrupted)
            finally:
                abort.set()
                worker.join(.6)

    def _capture(self, stop):
        if stop.is_set():
            return b""
        try:
            subscription = self._mic.subscribe()
        except Exception:
            raise VoiceError("microphone_unavailable") from None
        with subscription:
            return self._collect(subscription, stop)

    def _collect(self, subscription, stop, *, playback=None, processor=None, extra=0):
        endpoint = self._endpoint()
        deadline = self._clock() + MAX_CAPTURE_SECONDS + _FRAME_STALL + extra
        stalled_at = self._clock() + _FRAME_STALL
        previous = None
        preroll = deque(maxlen=20)
        early = playback is not None
        reference_tail = float("-inf")
        while not stop.is_set() and self._clock() < deadline:
            frame = subscription.take(timeout=_AUDIO_WAIT)
            if stop.is_set():
                return b""
            if frame is None:
                if not getattr(self._mic, "running", True) or self._clock() >= stalled_at:
                    raise VoiceError("microphone_stalled")
                continue
            if subscription.dropped or (previous is not None and frame.seq != previous + 1):
                raise VoiceError("microphone_gap")
            previous = frame.seq
            stalled_at = self._clock() + _FRAME_STALL
            if playback is not None and playback.finished.is_set():
                if not playback.played and not playback.interrupt.is_set():
                    if playback.error is not None:
                        raise playback.error
                    return b""
            guarded = frame.at < self._quiet_at
            if processor is None and guarded:
                continue
            clean, eligible = frame.pcm, True
            if processor is not None:
                reference = self._speaker.reference(frame.at)
                clean, eligible = processor.process(clean, reference)
                if reference != _ZERO:
                    reference_tail = frame.at + ECHO_TAIL
                prompt_active = not playback.finished.is_set()
                guarded = guarded or frame.at < reference_tail
                if guarded or prompt_active:
                    # AEC rejects correlated echo. Require a strong residual for
                    # barge-in while the enclosure can still be ringing.
                    eligible = eligible and self._strong(clean)
                elif early:
                    early = False
                    if not endpoint.active:
                        endpoint = self._endpoint()
                        for block, admit in preroll:
                            endpoint.feed(block, eligible=admit)
                    preroll.clear()
            block = clean if eligible else _ZERO
            if early:
                preroll.append((block, eligible))
            done = endpoint.feed(block, eligible=eligible)
            if (playback is not None and endpoint.active and not playback.finished.is_set()
                    and not stop.is_set()):
                playback.interrupt.set()
            if done:
                if early and not endpoint.active:
                    endpoint = self._endpoint()
                    continue
                return endpoint.speech() if endpoint.active and not stop.is_set() else b""
        if stop.is_set():
            return b""
        raise VoiceError("microphone_timeout")

    @staticmethod
    def _strong(pcm):
        # Use the existing PCM implementation for a short RMS gate.
        from native.audio.pcm import vad_python

        _, signal = vad_python(pcm)
        return signal.std() >= 655

    def _recognize(self, pcm, stop):
        if not pcm or stop.is_set():
            return ""
        try:
            words = self._speech.transcribe(pcm, stop=stop)
        except MAPError:
            raise
        except Exception:
            raise VoiceError("voice_transcription") from None
        if stop.is_set():
            return ""
        if not isinstance(words, str):
            raise VoiceError("voice_transcript_format")
        return words.strip()[:MAX_TRANSCRIPT]

    def handlers(self, runtime, *, stop=None, clock=None):
        """Return runtime handlers. Authority is checked throughout each action."""
        now = runtime.store.clock if clock is None else clock

        def speak(request):
            signal = _Stop(stop, allowed=lambda: runtime.can_execute(request))
            if signal.is_set():
                return ActionResult("failed", reason="voice_cancelled")
            try:
                if self.speak(request.payload.get("text"), stop=signal):
                    return ActionResult("completed")
            except (VoiceError, MAPError):
                return ActionResult("failed", reason="voice_cancelled" if signal.is_set() else "speak_failed")
            return ActionResult("failed", reason="voice_cancelled" if signal.is_set() else "speak_failed")

        def listen(request):
            signal = _Stop(stop, allowed=lambda: runtime.can_execute(request))
            if signal.is_set():
                return ActionResult("failed", reason="voice_cancelled")
            scope = runtime.get_session_scope(request.session_id)
            if not scope or scope[1] is None:
                return ActionResult("failed", reason="voice_scope")
            try:
                text = self.listen(stop=signal)
            except (VoiceError, MAPError):
                return ActionResult("failed", reason="voice_cancelled" if signal.is_set() else "listen_failed")
            if signal.is_set():
                return ActionResult("failed", reason="voice_cancelled")
            if text and not runtime.publish_observation(scope[0], {
                "kind": "observation", "event_id": "voice:" + request.action_id,
                "session_id": scope[1], "at": now(), "speech": text,
            }):
                return ActionResult("failed", reason="voice_observation_rejected")
            detail = "visitor_speech" if text else "no_speech"
            return ActionResult("completed", value={"detail": detail})

        return {"listen": listen, "speak": speak}
