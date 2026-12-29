from importlib.util import find_spec
from queue import Queue
import os
import struct
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from native.audio import Microphone, pcm
from native.camera import Camera


FRAME_SAMPLES = 960
LEFT = (1200, -800, 20_000, -30_000, 0, -1, 32767, -32768) * 120
RIGHT = (32767, -32768, 1700, -600) * 240


def stereo(left=LEFT, right=RIGHT):
    # The extra low bits detect an implementation that truncates before extracting the sign.
    return b"".join(struct.pack("<ii", a * 65536 + i, b * 65536 + i)
                    for i, (a, b) in enumerate(zip(left, right)))


@unittest.skipUnless(find_spec("numpy"), "NumPy is unavailable")
class MicrophoneStreamTest(unittest.TestCase):
    def test_one_source_retains_left_channel_and_shares_monotonic_timestamps(self):
        recorded = Queue()
        with Microphone(on_record=lambda at, data: recorded.put((at, data))) as mic, Camera() as camera:
            first_observer = self.enterContext(mic.subscribe())
            second_observer = self.enterContext(mic.subscribe())
            common_clock = Mock(side_effect=(120.0, 120.0, 120.02))
            input_block = stereo()
            with patch("native.stream.time", SimpleNamespace(monotonic=common_clock)):
                first = mic.publish(input_block)
                frame = camera.publish(bytes(320 * 240 * 3))
                second = mic.publish(input_block)
            self.assertIs(first_observer.take(0), first)
            self.assertIs(first_observer.take(0), second)
            self.assertIs(second_observer.take(0), first)
            self.assertIs(second_observer.take(0), second)
            self.assertEqual(first.at, frame.at)
            self.assertAlmostEqual(second.at - first.at, .02, places=9)
            self.assertEqual(second.seq, first.seq + 1)
            self.assertEqual(struct.unpack("<960h", first.pcm), LEFT)
            self.assertEqual(struct.unpack("<960h", second.pcm), LEFT)
            for source in (first, second):
                at, mono = recorded.get(timeout=2)
                self.assertEqual(at, source.at)
                self.assertEqual(len(mono), 640)
            with self.assertRaises(ValueError):
                mic.publish(input_block, at=second.at)
            with self.assertRaises(ValueError):
                mic.publish(b"", at=120.04)

    def test_speech_resampling_keeps_left_level_and_excludes_right(self):
        recorded = Queue()
        with Microphone(on_record=lambda at, data: recorded.put((at, data))) as mic:
            silent_left = stereo((0,) * FRAME_SAMPLES)
            steady_left = stereo((4900,) * FRAME_SAMPLES)
            mic.publish(silent_left, at=230)
            mic.publish(steady_left, at=230.02)
            self.assertEqual(recorded.get(timeout=2), (230, bytes(640)))
            at, data = recorded.get(timeout=2)
            self.assertAlmostEqual(at, 230.02)
            samples = struct.unpack("<320h", data)
            self.assertTrue(all(4800 <= sample <= 5000 for sample in samples[20:-20]))

    def test_slow_audio_subscriber_retains_order_reports_gap_and_discards_on_pause(self):
        with Microphone() as mic:
            fast = self.enterContext(mic.subscribe())
            slow = self.enterContext(mic.subscribe())
            block = stereo()
            for index in range(57):
                frame = mic.publish(block, at=320 + index / 50)
                self.assertIs(fast.take(0), frame)
            self.assertEqual(fast.dropped, 0)
            self.assertEqual(slow.dropped, 7)
            queued = [slow.take(0) for _ in range(50)]
            self.assertEqual([item.seq for item in queued], list(range(frame.seq - 49, frame.seq + 1)))
            self.assertIsNone(slow.take(0))

            held = mic.publish(block, at=322)
            mic.pause()
            self.assertIsNone(slow.take(0))
            self.assertIsNone(mic.latest())
            mic.start()
            resumed = self.enterContext(mic.subscribe())
            new = mic.publish(block, at=323)
            self.assertEqual(new.seq, held.seq + 1)
            self.assertIs(resumed.take(0), new)
            self.assertIsNone(fast.take(0))


@unittest.skipUnless(find_spec("numpy"), "NumPy is unavailable")
class PcmBackendTest(unittest.TestCase):
    def test_explicit_disabled_native_fallback_preserves_signed_left_channel_and_resamples(self):
        program = """
import struct
from native.audio import pcm
assert not pcm.AVAILABLE
left = (-32768, -1000, 0, 1, 32767) * 192
source = b"".join(struct.pack("<ii", value * 65536 + 123, 1100000000) for value in left)
mono = pcm.extract_left(source)
assert struct.unpack("<960h", mono) == left
out = pcm.speech_copy(mono)
assert len(out) == 640
assert max(abs(value) for value, in struct.iter_unpack("<h", out)) > 1000
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", program],
            env={**os.environ, "CAM_NATIVE": "0"}, capture_output=True, text=True,
            timeout=8, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_compiled_pcm_kernels_match_reference(self):
        if not pcm.AVAILABLE:
            self.skipTest("compiled PCM kernels are unavailable")
        block = stereo()
        actual = pcm.extract_left(block)
        self.assertEqual(struct.unpack("<960h", actual), LEFT)
        self.assertEqual(actual, pcm.mono_python(block))
        native_signal, active = pcm.prepare_vad(actual)
        reference_signal, _ = pcm.vad_python(actual)
        self.assertTrue(active)
        for native, reference in zip(struct.unpack("<960h", native_signal),
                                     struct.unpack("<960h", reference_signal)):
            self.assertAlmostEqual(native, reference, delta=1)
        native = struct.unpack("<320h", pcm.speech_copy(actual))
        reference = struct.unpack("<320h", pcm.speech_python(actual))
        for sample, expected in zip(native, reference):
            self.assertAlmostEqual(sample, expected, delta=1)

    @unittest.skipUnless(pcm.AVAILABLE, "compiled PCM kernels are unavailable")
    def test_native_playback_and_wire_samples_match_reference(self):
        from native.audio import _reference

        source = struct.pack("<65536h", *range(-32768, 32768))
        self.assertEqual(pcm.gain(source, .60), _reference.gain(source, .60))
        self.assertEqual(pcm.to_float(source), _reference.to_float(source))
        encoded = struct.pack("<6f", -1.2, -.23, 0, .5, 1.2, -.01)
        self.assertEqual(pcm.float_24_to_48(encoded), _reference.float_24_to_48(encoded))
        for invalid in (b"bad", struct.pack("<f", float("nan")), struct.pack("<f", float("inf"))):
            with self.assertRaises(ValueError):
                pcm.float_24_to_48(invalid)

    @unittest.skipUnless(pcm.AVAILABLE, "compiled PCM kernels are unavailable")
    def test_native_gate_and_quiet_tail_boundaries(self):
        from native.audio import _reference

        for level in (654, 655, 656):
            block = struct.pack("<hh", 1000 - level, 1000 + level) * 480
            self.assertEqual(pcm.rms_at_least(block, 655), level >= 655)
        quiet = struct.pack("<hh", 955, 1045) * 160
        self.assertIsNone(pcm.asr_float(quiet, gate=45, min_scale=4096))
        speech = quiet + struct.pack("<hh", -46, 46)
        self.assertEqual(pcm.asr_float(speech, gate=45, min_scale=4096),
                         _reference.asr_float(speech, 45, 4096))
        for tail in (23_999, 24_000):
            prompt = struct.pack("<960h", *LEFT) + bytes(tail * 2)
            count, rms, peak = pcm.prompt_stats(prompt, quiet=32, trim_after=24_000, keep=9600)
            expected = _reference.prompt_stats(prompt, 32, 24_000, 9600)
            self.assertEqual((count, peak), (expected[0], expected[2]))
            self.assertAlmostEqual(rms, expected[1])
