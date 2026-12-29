"""Synthetic PCM coverage for capture integrity and full-duplex voice."""

from dataclasses import dataclass
from importlib.util import find_spec
from math import sin, tau
import struct
from threading import Event
import time
import unittest

from core.voice import VoiceError, VoiceIO
from native.audio import AudioFrame, Endpoint, FRAME_BYTES


SILENCE = bytes(FRAME_BYTES)
REFERENCE = struct.pack("<960h", *(round(12_000 * sin(tau * i / 96)) for i in range(960)))
VISITOR = struct.pack("<960h", *(round(8_000 * sin(tau * i / 48)) for i in range(960)))


class Detector:
    def is_speech(self, _pcm, _rate):
        return True


def endpoint():
    return Endpoint(Detector(), start_timeout=1, capture_limit=3, silence=.1)


@dataclass
class SyntheticMicrophone:
    blocks: list
    ready: Event | None = None
    dropped: int = 0
    gap_at: int | None = None
    observed: object = None
    closed: bool = False
    running: bool = True

    def subscribe(self):
        return self

    def __enter__(self):
        self.index = 0
        return self

    def __exit__(self, *_):
        self.closed = True

    def take(self, *, timeout):
        if self.ready is not None and not self.ready.wait(1):
            raise AssertionError("speaker did not enter playback")
        if self.index >= len(self.blocks):
            self.running = False
            return None
        index = self.index
        self.index += 1
        if self.observed is not None:
            self.observed(index)
        seq = index + int(self.gap_at is not None and index >= self.gap_at)
        return AudioFrame(seq, time.monotonic(), self.blocks[index])


class SyntheticSpeech:
    def __init__(self):
        self.submitted = []

    def synthesize(self, _text, *, stop):
        if stop.is_set():
            raise AssertionError("synthesis cancelled before the test began")
        return 48_000, REFERENCE * 50

    def transcribe(self, pcm, *, stop):
        if stop.is_set():
            raise AssertionError("cancelled audio was submitted")
        self.submitted.append(pcm)
        return "合成来访语音"


class SyntheticSpeaker:
    def __init__(self):
        self.started = Event()
        self.interrupted = Event()
        self.finish = Event()
        self.stop = None

    def play(self, rate, pcm, *, stop, volume):
        self.stop = stop
        self.started.set()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if stop.is_set():
                self.interrupted.set()
                return False
            if self.finish.wait(.005):
                return True
        raise AssertionError("test did not complete synthetic playback")

    def reference(self, _at):
        return REFERENCE


class EchoFixture:
    def __init__(self):
        self.rejected = 0
        self.closed = False

    def process(self, mic, reference):
        if reference == REFERENCE and mic == REFERENCE:
            self.rejected += 1
            return SILENCE, False
        return mic, True

    def close(self):
        self.closed = True


@unittest.skipUnless(find_spec("numpy"), "NumPy is needed by the PCM fallback")
class VoiceCaptureTest(unittest.TestCase):
    def test_sequence_gap_or_overflow_in_open_microphone_window_cannot_reach_asr(self):
        for gap_at, dropped in ((4, 0), (None, 1)):
            with self.subTest(gap_at=gap_at, dropped=dropped):
                mic = SyntheticMicrophone([VISITOR] * 15 + [SILENCE] * 8, dropped=dropped, gap_at=gap_at)
                speech = SyntheticSpeech()
                voice = VoiceIO(mic, SyntheticSpeaker(), speech, endpoint_factory=endpoint)
                with self.assertRaisesRegex(VoiceError, "microphone_gap"):
                    voice.listen()
                self.assertTrue(mic.closed)
                self.assertEqual(speech.submitted, [])

    def test_duplex_retains_clean_visitor_onset_and_distinguishes_interrupted_playback(self):
        speaker = SyntheticSpeaker()

        def observing(index):
            if index < 14:
                self.assertFalse(speaker.stop.is_set(), "echo or partial onset interrupted playback")

        mic = SyntheticMicrophone(
            [REFERENCE] * 8 + [VISITOR] * 10 + [SILENCE] * 8,
            speaker.started, observed=observing,
        )
        speech, echo = SyntheticSpeech(), EchoFixture()
        voice = VoiceIO(mic, speaker, speech, endpoint_factory=endpoint, echo_factory=lambda: echo)
        result = voice.exchange("合成播报")
        self.assertEqual((result.played, result.text, result.interrupted), (False, "合成来访语音", True))
        self.assertTrue(speaker.interrupted.is_set())
        self.assertTrue(echo.closed)
        self.assertTrue(mic.closed)
        self.assertEqual(echo.rejected, 8)
        self.assertEqual(len(speech.submitted), 1)
        utterance = speech.submitted[0]
        self.assertEqual(utterance[:7 * 640], bytes(7 * 640))
        values = [value for value, in struct.iter_unpack("<h", utterance)]
        self.assertGreater(max(map(abs, values[8 * 320:9 * 320])), 3000)

    def test_duplex_listen_revocation_discards_in_flight_audio_and_allows_authorized_prompt_to_finish(self):
        speaker, listen_stop = SyntheticSpeaker(), Event()

        def observing(index):
            if index == 3:
                listen_stop.set()
                speaker.finish.set()

        mic = SyntheticMicrophone([VISITOR] * 10, speaker.started, observed=observing)
        speech, echo = SyntheticSpeech(), EchoFixture()
        voice = VoiceIO(mic, speaker, speech, endpoint_factory=endpoint, echo_factory=lambda: echo)
        result = voice.exchange("合成播报", listen_stop=listen_stop)
        self.assertEqual((result.played, result.text, result.interrupted), (True, "", False))
        self.assertEqual(speech.submitted, [])
        self.assertTrue(mic.closed)
        self.assertTrue(echo.closed)
