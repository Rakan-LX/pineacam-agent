"""Exercise the timed ALSA writer offline with synthetic PCM and a virtual clock."""

import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from native.audio import FRAME_BYTES, FRAME_SAMPLES
from native.audio.realtime import RealtimeSpeaker, _APLAY


FIRST = struct.pack("<h", 1000) * FRAME_SAMPLES
SECOND = struct.pack("<h", -1000) * FRAME_SAMPLES


class TestRealtimeSpeaker(unittest.TestCase):
    def render(self, first, *events, stall_ms=0, stall_at=18):
        speaker = RealtimeSpeaker(hardware=False)
        now = 0.0
        remaining = list(events)
        written = []

        def advance(delay):
            nonlocal now
            if remaining and remaining[0][0] <= now + delay:
                now, chunk = remaining.pop(0)
                if chunk is None:
                    speaker.interrupt()
                else:
                    self.assertTrue(speaker.offer(chunk))
            else:
                now += delay

        def write(generation, fd, frame):
            self.assertEqual(len(frame), FRAME_BYTES)
            if len(written) == stall_at and stall_ms:
                advance(stall_ms / 1000)
            written.append((round(now * 1000), struct.unpack_from("<h", frame)[0]))
            return True

        # Run the writer synchronously, including its real period and drain logic.
        player = SimpleNamespace(stdin=SimpleNamespace(fileno=lambda: 123))
        clock = SimpleNamespace(monotonic=lambda: now)
        with patch("native.audio.realtime.time", clock), patch("native.audio.realtime.os.set_blocking"), \
                patch.object(speaker, "_thread", object()), patch.object(speaker, "_write", write), \
                patch.object(speaker._state, "wait", advance):
            self.assertTrue(speaker.offer(first))
            # _run keeps the batch active while PCM is ahead in the device
            # even if the application queue momentarily becomes empty.
            speaker._batch_active = True
            speaker._feed(speaker._generation, player)
        self.assertFalse(remaining)
        self.speaker = speaker
        return written, speaker.playback_diagnostics

    def test_write_jitter_keeps_playout_deadlines_and_echo_alignment(self):
        written, stats = self.render(FIRST * 50 + SECOND * 36, stall_ms=110)
        self.assertIn("--start-delay=180000", _APLAY)
        self.assertIn("--buffer-time=240000", _APLAY)
        self.assertEqual([at for at, _ in written[:10]], [0] * 8 + [20, 40])
        self.assertEqual([v for _, v in written[:86]], [600] * 50 + [-600] * 36)
        for index, (at, _) in enumerate(written[:86]):
            self.assertLess(at, 20 + index * 20)
        self.assertEqual(stats["max_write_lag_ms"], 110)
        self.assertEqual(stats["late_playback_frames"], 0)
        self.assertEqual(stats["first_prefill_ms"], 0)
        self.assertEqual(self.speaker.reference(0), bytes(FRAME_BYTES))
        self.assertEqual(self.speaker.reference(1.0), struct.pack("<h", 600) * FRAME_SAMPLES)
        self.assertEqual(self.speaker.reference(1.02), struct.pack("<h", -600) * FRAME_SAMPLES)

    def test_lag_exceeding_playout_reserve_is_distinct_from_queue_gaps(self):
        _, stats = self.render(FIRST * 86, stall_ms=167)
        self.assertEqual(stats["late_playback_frames"], 1)
        self.assertEqual(stats["resumed_gaps"], 0)

    def test_silent_drain_keeps_a_reserve_after_speech(self):
        written, stats = self.render(FIRST * 86, stall_at=140, stall_ms=110)
        self.assertLess(written[140][0], 20 + 140 * 20)
        self.assertEqual(stats["resumed_gaps"], 0)
        self.assertEqual(stats["late_playback_frames"], 0)

    def test_short_utterance_survives_late_continuation_without_internal_silence(self):
        # 640 ms of speech, then the continuation 1.20 s after it would have run out.
        written, stats = self.render(FIRST * 32, (1.84, SECOND * 70))
        self.assertEqual([v for _, v in written[:102]], [600] * 32 + [-600] * 70)
        self.assertTrue(all(v == 0 for _, v in written[102:]))
        self.assertLessEqual(written[0][0], 1300)
        self.assertEqual(stats["max_chunk_interval_ms"], 1840)
        self.assertEqual(stats["resumed_gaps"], 0)
        self.assertEqual(stats["max_write_lag_ms"], 0)

    def test_early_release_on_full_queue_or_quiet_ending(self):
        written, _ = self.render(FIRST * 32, (.12, SECOND * 48))
        self.assertEqual(written[0], (120, 600))
        written, _ = self.render(FIRST * 15 + bytes(FRAME_BYTES * 3))
        self.assertEqual(written[0], (160, 600))

    def test_deadline_does_not_slide_and_only_resumed_gaps_count(self):
        written, stats = self.render(FIRST * 16, (.8, FIRST * 16), (2.24, SECOND * 10))
        self.assertEqual(written[0], (1300, 600))
        self.assertEqual([v for _, v in written[:57]], [600] * 32 + [0] * 15 + [-600] * 10)
        self.assertEqual(stats["resumed_gaps"], 1)
        self.assertEqual(stats["max_gap_ms"], 300)

    def test_interrupt_discards_audio_during_prefill(self):
        written, stats = self.render(FIRST * 32, (.08, None))
        self.assertEqual(written, [])
        self.assertEqual(stats["queued_ms"], 0)
        self.assertEqual(stats["interruptions"], 1)
