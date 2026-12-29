"""Check the isolated pickup speech request using a synthetic model transport."""

from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from threading import Event
from time import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.models import MAPError
from native.audio import FRAME_BYTES
from native.camera.jpeg import encode
from skills.delivery.realtime import (
    PICKUP_PURPOSE_QUESTION, PICKUP_RETRY_QUESTION, PICKUP_VERIFICATION_QUESTION,
)
from tests.test_delivery_cards_live import OfflineCase
from tests.test_delivery_owner_intent import PICKUP_CODE, SUFFIX
from tools.omni import UNIT_BYTES
from tools.pickup_voice import (
    PickupPromptVoice, PickupVoice, load_verified_pickup_opening, load_verified_pickup_verification,
)


DIGITS = "零四五六"
SPEECH_PCM = struct.pack("<h", 817) * 30_000
OPENING_WAV = Path(__file__).resolve().parents[1] / "skills" / "delivery" / "assets" / "pickup-purpose.wav"
VERIFICATION_WAV = OPENING_WAV.with_name("pickup-verification.wav")


class FakeSpeechSession:
    def __init__(self, events, *, use_fake_clock):
        self.events = iter(events)
        self.use_fake_clock = use_fake_clock
        self.elapsed = 0.0
        self.units = []
        self.text = []
        self.opened = []
        self.closed = False

    @contextmanager
    def connect(self, **options):
        self.opened.append(options)
        try:
            yield self
        finally:
            self.closed = True

    def send_text(self, text):
        self.text.append(text)

    def send_unit(self, pcm, jpeg):
        self.units.append((pcm, jpeg))

    def recv(self, *, timeout):
        event = next(self.events, None)
        if event is None:
            if self.use_fake_clock:
                self.elapsed += timeout
            else:
                Event().wait(timeout)
        return event


def speech_events(*, transcript=DIGITS, spoken=DIGITS, pcm=SPEECH_PCM):
    return (
        {"type": "response.spoken.delta", "pcm48": pcm, "text": spoken},
        {"type": "response.spoken.end", "reason": "turn_eos", "full_text": transcript},
        {"type": "response.unit.committed"},
    )


class PickupVoiceTest(OfflineCase):
    def voice(self, events, *, expires_at=None, adapter=PickupVoice, use_fake_clock=False, **adapter_options):
        session = FakeSpeechSession(events, use_fake_clock=use_fake_clock)
        if use_fake_clock:
            clock = SimpleNamespace(time=time, monotonic=lambda: session.elapsed)
            self.enterContext(patch("tools.pickup_voice.time", clock))
        factory = Mock(return_value=session)
        generator = adapter(
            "synthetic-key-path", stop=Event(), expires_at=time() + 60 if expires_at is None else expires_at,
            factory=factory, **adapter_options,
        )
        return generator, session, factory

    def test_code_is_only_in_separate_text_with_blank_image_and_silent_audio(self):
        generator, session, factory = self.voice(speech_events())
        self.assertEqual(generator.generate(PICKUP_CODE, Event()), SPEECH_PCM)
        factory.assert_called_once()
        self.assertTrue(session.closed)
        options, = session.opened
        self.assertFalse(options.get("tools"))
        self.assertNotIn(DIGITS, options["instructions"])
        self.assertNotIn(PICKUP_CODE, options["instructions"])
        self.assertNotIn(SUFFIX, options["instructions"])
        self.assertEqual(session.text, ["零，四，五，六。"])
        (audio, picture), = session.units
        self.assertEqual(audio, bytes(UNIT_BYTES))
        self.assertTrue(picture.startswith(b"\xff\xd8\xff"))

    def test_wrong_or_extra_words_and_invalid_pcm_cannot_be_played(self):
        for options, error in (
            ({"transcript": "零四五七"}, "pickup_transcript"),
            ({"spoken": "提示：" + DIGITS}, "pickup_transcript"),
            ({"pcm": b"\x01"}, "pickup_audio"),
            ({"pcm": bytes(len(SPEECH_PCM))}, "pickup_audio"),
        ):
            with self.subTest(error=error):
                generator, session, _ = self.voice(speech_events(**options))
                with self.assertRaises(MAPError) as caught:
                    generator.generate(PICKUP_CODE, Event())
                self.assertEqual(caught.exception.kind, error)
                self.assertTrue(session.closed)

    def test_cancellation_or_expiry_prevents_sending_any_code(self):
        stopped = Event()
        stopped.set()
        for stop, deadline in ((stopped, time() + 60), (Event(), time() - 1)):
            generator, session, factory = self.voice(speech_events(), expires_at=deadline)
            with self.assertRaises(MAPError) as caught:
                generator.generate(PICKUP_CODE, stop)
            self.assertEqual(caught.exception.kind, "cancelled")
            factory.assert_not_called()
            self.assertFalse(session.text)

    def prompt_voice(self, events, *, expires_at=None, **adapter_options):
        return self.voice(
            events, expires_at=expires_at, adapter=PickupPromptVoice, use_fake_clock=True, **adapter_options,
        )

    def test_verified_pickup_opening_returns_all_audio_without_a_model_session(self):
        self.addCleanup(load_verified_pickup_opening.cache_clear)
        voice, _, factory = self.prompt_voice((), opening_audio=load_verified_pickup_opening)
        pcm = voice.generate(PICKUP_PURPOSE_QUESTION, Event())
        self.assertEqual(len(pcm), 209_280)
        self.assertEqual(sha256(pcm).hexdigest(), "be0cf409af7d037570ee953e3a353a9b79d529551bbe966c8621d91cc750187b")
        factory.assert_not_called()

    def test_verified_pickup_verification_returns_all_audio_without_a_model_session(self):
        self.addCleanup(load_verified_pickup_verification.cache_clear)
        voice, _, factory = self.prompt_voice((), verification_audio=load_verified_pickup_verification)

        self.assertEqual(PICKUP_VERIFICATION_QUESTION, "请报主人手机后四位。")
        pcm = voice.generate(PICKUP_VERIFICATION_QUESTION, Event())
        self.assertEqual(len(pcm), 215_040)
        self.assertEqual(sha256(pcm).hexdigest(), "729f31aa86ea2336eb823bfe65acd084f6d144e1ae6fefc8d6b33d370a86c7e7")
        factory.assert_not_called()

    def test_missing_or_modified_verification_audio_is_rejected_without_model_session(self):
        self.addCleanup(load_verified_pickup_verification.cache_clear)
        directory = Path(self.enterContext(TemporaryDirectory()))
        original = VERIFICATION_WAV.read_bytes()
        modified = directory / "modified.wav"
        modified.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        voice, _, factory = self.prompt_voice((), verification_audio=load_verified_pickup_verification)

        for path in (directory / "missing.wav", modified):
            with self.subTest(asset=path.name), patch("tools.pickup_voice._VERIFICATION_PATH", path):
                load_verified_pickup_verification.cache_clear()
                with self.assertRaises(MAPError) as caught:
                    voice.generate(PICKUP_VERIFICATION_QUESTION, Event())
                self.assertEqual(caught.exception.kind, "pickup_prompt_asset")
        factory.assert_not_called()

    def test_missing_or_modified_pickup_opening_is_rejected_before_any_model_session(self):
        self.addCleanup(load_verified_pickup_opening.cache_clear)
        directory = Path(self.enterContext(TemporaryDirectory()))
        original = OPENING_WAV.read_bytes()
        modified = directory / "modified.wav"
        modified.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        voice, _, factory = self.prompt_voice((), opening_audio=load_verified_pickup_opening)

        for path in (directory / "missing.wav", modified):
            with self.subTest(asset=path.name), patch("tools.pickup_voice._OPENING_PATH", path):
                load_verified_pickup_opening.cache_clear()
                with self.assertRaises(MAPError) as caught:
                    voice.generate(PICKUP_PURPOSE_QUESTION, Event())
                self.assertEqual(caught.exception.kind, "pickup_prompt_asset")
        factory.assert_not_called()

    def test_pickup_opening_cancellation_prevents_releasing_local_audio(self):
        stop = Event()

        def load_then_cancel():
            stop.set()
            return SPEECH_PCM

        opening_audio = Mock(side_effect=load_then_cancel)
        voice, _, factory = self.prompt_voice((), opening_audio=opening_audio)
        stop.set()
        with self.assertRaises(MAPError) as caught:
            voice.generate(PICKUP_PURPOSE_QUESTION, stop)
        self.assertEqual(caught.exception.kind, "cancelled")
        opening_audio.assert_not_called()

        stop.clear()
        with self.assertRaises(MAPError) as caught:
            voice.generate(PICKUP_PURPOSE_QUESTION, stop)
        self.assertEqual(caught.exception.kind, "cancelled")
        opening_audio.assert_called_once_with()
        factory.assert_not_called()

    def test_pickup_verification_cancellation_prevents_releasing_local_audio(self):
        stop = Event()

        def load_then_cancel():
            stop.set()
            return SPEECH_PCM

        verification_audio = Mock(side_effect=load_then_cancel)
        voice, _, factory = self.prompt_voice((), verification_audio=verification_audio)
        stop.set()
        with self.assertRaises(MAPError) as caught:
            voice.generate(PICKUP_VERIFICATION_QUESTION, stop)
        self.assertEqual(caught.exception.kind, "cancelled")
        verification_audio.assert_not_called()

        stop.clear()
        with self.assertRaises(MAPError) as caught:
            voice.generate(PICKUP_VERIFICATION_QUESTION, stop)
        self.assertEqual(caught.exception.kind, "cancelled")
        verification_audio.assert_called_once_with()
        factory.assert_not_called()

    def test_pickup_retry_question_uses_model_with_local_prompts_enabled(self):
        opening_audio, verification_audio = Mock(), Mock()
        question = PICKUP_RETRY_QUESTION
        voice, _, factory = self.prompt_voice(
            speech_events(transcript=question, spoken=question),
            opening_audio=opening_audio, verification_audio=verification_audio,
        )
        self.assertEqual(voice.generate(question, Event()), SPEECH_PCM)
        factory.assert_called_once()
        opening_audio.assert_not_called()
        verification_audio.assert_not_called()

    def test_pickup_questions_send_only_fixed_text_with_blank_silent_media_and_keep_tail_pcm(self):
        tail = struct.pack("<h", 1924) * 2_400
        blank = encode(bytes(640 * 360 * 3), 640, 360)
        for question in (PICKUP_PURPOSE_QUESTION, PICKUP_VERIFICATION_QUESTION, PICKUP_RETRY_QUESTION):
            with self.subTest(question=question):
                delta, end, commit = speech_events(
                    transcript=f"“{question[:-1]} !”", spoken=question[:4],
                )
                final_words = {"type": "response.spoken.delta", "pcm48": b"", "text": question[4:]}
                late_audio = {"type": "response.spoken.delta", "pcm48": tail, "text": ""}
                events = (delta, final_words, end, *([None] * 6), commit, *([None] * 4), late_audio)
                voice, session, factory = self.prompt_voice(events)

                self.assertEqual(voice.generate(question, Event()), SPEECH_PCM + tail)
                factory.assert_called_once()
                options, = session.opened
                self.assertFalse(options.get("tools"))
                self.assertNotIn(question, options["instructions"])
                self.assertEqual(session.text, [f"请立即逐字朗读引号内的整句话，只读一次：“{question}”"])
                self.assertEqual(session.units, [(bytes(UNIT_BYTES), blank)])
                self.assertTrue(session.closed)

    def test_pickup_prompt_waits_for_delayed_first_pcm_and_rejects_missing_pcm(self):
        question = PICKUP_PURPOSE_QUESTION
        turn = speech_events(transcript=question, spoken=question, pcm=b"")
        delayed_pcm = {"type": "response.spoken.delta", "pcm48": SPEECH_PCM, "text": ""}
        voice, session, _ = self.prompt_voice((*turn, *([None] * 7), delayed_pcm))
        self.assertEqual(voice.generate(question, Event()), SPEECH_PCM)
        self.assertTrue(session.closed)

        voice, session, _ = self.prompt_voice(turn)
        with self.assertRaises(MAPError) as caught:
            voice.generate(question, Event())
        self.assertEqual(caught.exception.kind, "pickup_audio")
        self.assertGreaterEqual(session.elapsed, 1.25)
        self.assertTrue(session.closed)

    def test_invalid_pickup_prompt_transcript_or_pcm_cannot_be_released(self):
        question = PICKUP_PURPOSE_QUESTION
        for changes, error in (
            ({"transcript": None}, "pickup_transcript"),
            ({"transcript": question[:-3]}, "pickup_transcript"),
            ({"transcript": "提示" + question}, "pickup_transcript"),
            ({"spoken": question[:-3]}, "pickup_transcript"),
            ({"pcm": b"\x01"}, "pickup_audio"),
            ({"pcm": bytes(len(SPEECH_PCM))}, "pickup_audio"),
            ({"pcm": SPEECH_PCM[:FRAME_BYTES]}, "pickup_audio"),
            ({"pcm": SPEECH_PCM * 10}, "pickup_audio"),
        ):
            with self.subTest(changed=tuple(changes), error=error):
                voice, session, _ = self.prompt_voice(speech_events(**{
                    "transcript": question, "spoken": question, **changes,
                }))
                with self.assertRaises(MAPError) as caught:
                    voice.generate(question, Event())
                self.assertEqual(caught.exception.kind, error)
                self.assertTrue(session.closed)

    def test_unapproved_or_canceled_pickup_prompt_never_opens_model_session(self):
        canceled = Event()
        canceled.set()
        for question, stop, deadline, error in (
            (PICKUP_CODE, Event(), time() + 60, "pickup_format"),
            (PICKUP_PURPOSE_QUESTION, canceled, time() + 60, "cancelled"),
            (PICKUP_PURPOSE_QUESTION, Event(), time() - 1, "cancelled"),
        ):
            with self.subTest(error=error):
                voice, session, factory = self.prompt_voice((), expires_at=deadline)
                with self.assertRaises(MAPError) as caught:
                    voice.generate(question, stop)
                self.assertEqual(caught.exception.kind, error)
                factory.assert_not_called()
                self.assertFalse(session.text)
