"""Offline acceptance at the MAP speech wire boundary."""

from collections import deque
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import base64
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch
import wave

from core.models import MAPError
from tools.speech import ASR_URL, TTS_URL, SpeechClient


def samples(count):
    return struct.pack(f"<{count}h", *([1500, -1500] * (count // 2)))


def wav(pcm, rate=48_000):
    target = BytesIO()
    with wave.open(target, "wb") as file:
        file.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        file.writeframes(pcm)
    return target.getvalue()


def sse(kind, **fields):
    return b"data: " + json.dumps({"type": kind, **fields}).encode() + b"\n\n"


class Socket:
    def __init__(self, events):
        self.events = deque(events)
        self.sent = []

    def send(self, message):
        self.sent.append(json.loads(message))

    def recv(self, *, timeout):
        if not self.events:
            raise EOFError
        return json.dumps(self.events.popleft())


def handshake():
    return [{"type": "session.queue_done"}, {"type": "session.created"}]


class SpeechProtocolTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.reference = self.root / "fixture.wav"
        self.reference.write_bytes(wav(samples(960)))

    def connect(self, socket, calls):
        @contextmanager
        def open_socket(url, **options):
            calls.append((url, options))
            yield socket

        return open_socket

    def transport(self, calls, lines):
        @contextmanager
        def http(url, **options):
            calls.append((url, options))
            yield 200, iter(lines)

        return http

    def synthetic_reference(self):
        self.enterContext(patch("tools.speech.VOICE_SHA256", sha256(self.reference.read_bytes()).hexdigest()))

    def test_asr_encodes_float_audio_and_waits_for_final_text(self):
        socket = Socket(handshake() + [
            {"type": "response.output.delta", "kind": "text", "text": "测试"},
            {"type": "response.output.delta", "kind": "audio", "text": "不应进入转写"},
            {"type": "response.output.delta", "kind": "text", "text": "信号"},
            {"type": "response.done", "reason": "stop"},
        ])
        calls = []
        with patch("tools.speech._read_key", return_value="synthetic-test-key"):
            client = SpeechClient("synthetic-key", ws_connect=self.connect(socket, calls))
        self.assertEqual(client.transcribe(samples(640)), "测试信号")
        url, options = calls[0]
        self.assertEqual(url, ASR_URL)
        self.assertEqual(options["headers"], {"Authorization": "Bearer synthetic-test-key"})
        self.assertEqual(len(calls), 1)
        hello, turn = socket.sent
        self.assertEqual(hello, {"type": "session.init", "payload": {}})
        self.assertEqual(turn["type"], "input.append")
        self.assertFalse(turn["input"]["tts"]["enabled"])
        self.assertTrue(turn["input"]["streaming"])
        audio = turn["input"]["messages"][0]["content"][0]
        self.assertEqual(audio["type"], "audio")
        waveform = struct.unpack("<640f", base64.b64decode(audio["data"], validate=True))
        self.assertEqual(waveform[:4], (1500 / 4096, -1500 / 4096) * 2)

    def test_asr_rejects_a_partial_response_and_never_replays_submitted_audio(self):
        for tail in ([], [{"type": "response.done", "reason": "length"}]):
            with self.subTest(tail=tail):
                socket = Socket(handshake() + [
                    {"type": "response.output.delta", "kind": "text", "text": "半截句子"},
                    *tail,
                ])
                calls = []
                client = SpeechClient(ws_connect=self.connect(socket, calls))
                with self.assertRaises(MAPError):
                    client.transcribe(samples(640))
                self.assertEqual(len(calls), 1)
                self.assertEqual([item["type"] for item in socket.sent], ["session.init", "input.append"])

    def test_asr_skips_silence_and_rejects_bad_pcm_before_connecting(self):
        calls = []
        client = SpeechClient(ws_connect=self.connect(Socket([]), calls))
        self.assertEqual(client.transcribe(bytes(640)), "")
        self.assertEqual(client.transcribe(struct.pack("<320h", *([1200] * 320))), "")
        with self.assertRaises(MAPError) as error:
            client.transcribe(b"x")
        self.assertEqual(error.exception.kind, "audio_format")
        self.assertEqual(calls, [])

    def test_tts_reassembles_sse_wav_and_binds_only_pinned_reference(self):
        self.synthetic_reference()
        fixture = wav(samples(1920))
        response = [
            b": keepalive\n\n",
            sse("speech.audio.delta", audio=base64.b64encode(fixture[:35]).decode()),
            sse("speech.audio.delta", delta=base64.b64encode(fixture[35:]).decode()),
            sse("speech.audio.done"),
        ]
        calls = []
        client = SpeechClient(reference_path=self.reference, http_transport=self.transport(calls, response))
        rate, pcm = client.synthesize("合成测试")
        self.assertEqual((rate, len(pcm)), (48_000, 3840))
        self.assertGreater(max(struct.unpack("<1920h", pcm)), 1000)
        url, options = calls[0]
        self.assertEqual(url, TTS_URL)
        self.assertEqual(options["headers"]["Accept"], "text/event-stream")
        body = json.loads(options["body"])
        self.assertEqual(body["model"], "VoxCPM2")
        self.assertEqual(body["response_format"], "wav")
        prefix, encoded = body["ref_audio"].split(",", 1)
        self.assertEqual(prefix, "data:audio/wav;base64")
        self.assertEqual(base64.b64decode(encoded, validate=True), self.reference.read_bytes())

        # A different valid WAV must fail before a second HTTP request.
        self.reference.write_bytes(wav(samples(1920)))
        with self.assertRaises(MAPError) as error:
            client.synthesize("合成测试")
        self.assertEqual(error.exception.kind, "reference_mismatch")
        self.assertEqual(len(calls), 1)

    def test_tts_rejects_both_missing_end_and_terminal_marker_with_truncated_wav(self):
        self.synthetic_reference()
        fixture = wav(samples(960))
        for data, final, expected in (
            (fixture, [], "tts_incomplete"),
            (fixture[:-2], [b"data: [DONE]\n\n"], "wav_format"),
        ):
            with self.subTest(final=final):
                lines = [sse("speech.audio.delta", delta=base64.b64encode(data).decode()), *final]
                client = SpeechClient(reference_path=self.reference, http_transport=self.transport([], lines))
                with self.assertRaises(MAPError) as error:
                    client.synthesize("合成测试")
                self.assertEqual(error.exception.kind, expected)

    def test_cancellation_unblocks_caller_and_prevents_a_late_stream_from_succeeding(self):
        self.synthetic_reference()
        entered, unblock, closed, stop = (Event() for _ in range(4))
        results = []
        data = base64.b64encode(wav(samples(960))).decode()

        @contextmanager
        def http(_url, **_options):
            def lines():
                yield sse("speech.audio.delta", audio=data)
                entered.set()
                unblock.wait(3)
                yield sse("speech.audio.done")

            try:
                yield 200, lines()
            finally:
                closed.set()

        client = SpeechClient(reference_path=self.reference, http_transport=http, timeout=5)

        def synthesize():
            try:
                results.append(client.synthesize("合成测试", stop=stop))
            except MAPError as error:
                results.append(error.kind)

        worker = Thread(target=synthesize, daemon=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            stop.set()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(results, ["cancelled"])
            self.assertFalse(closed.is_set())
            with self.assertRaises(MAPError) as error:
                client.synthesize("另一条测试")
            self.assertEqual(error.exception.kind, "busy")
        finally:
            unblock.set()
            worker.join(2)
        self.assertTrue(closed.wait(2))
        self.assertEqual(results, ["cancelled"])
