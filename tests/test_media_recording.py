from fractions import Fraction
from queue import Queue
from threading import Event, Thread, current_thread
from time import monotonic
import unittest
from unittest.mock import patch

from native.video import PCM_FRAME_BYTES, RGB_BYTES, Recorder, RecordingHistory, aligned_audio


class RecordingHistoryTest(unittest.TestCase):
    def test_pre_roll_post_roll_and_consecutive_keyframe_parts(self):
        history = RecordingHistory()
        # Keep times quantized by independent source clocks so boundary rounding is exercised.
        history.start_visit("visit-a", 30.25)
        history.finish_visit("visit-a", 81.5)
        for index in range(69 * 15):
            at = 19 + index / 15
            packet = f"video:{index}".encode()
            history.append_video(at, packet, index % 15 == 0)
        for index in range(1070):
            at = float(Fraction(19) + index * Fraction(8, 125))
            history.append_audio(at, f"audio:{index}".encode())

        self.assertIsNone(history.take_ready(81.34))
        first = history.take_ready(81.5)
        self.assertEqual((first.visit_id, first.part), ("visit-a", 1))
        self.assertEqual((first.start, first.end), (21, 81))
        self.assertEqual(len(first.video), 900)
        self.assertEqual(first.video[0], b"video:30")
        self.assertFalse(first.final)
        self.assertFalse(first.incomplete)
        self.assertLessEqual(abs(first.audio[0][0] - first.start), .0320001)
        self.assertLessEqual(first.end - first.audio[-1][0], .0640001)
        self.assertGreaterEqual(len(aligned_audio(first.audio, first.start, len(first.video))), 936)

        self.assertIsNone(history.take_ready(86.75))
        second = history.take_ready(87)
        self.assertEqual((second.visit_id, second.part), ("visit-a", 2))
        self.assertEqual((second.start, second.end), (first.end, 86.5))
        self.assertTrue(second.final)
        self.assertFalse(second.incomplete)
        self.assertEqual(second.video[0], b"video:930")
        self.assertEqual(len(second.video), 83)
        self.assertLessEqual(abs(second.audio[0][0] - second.start), .0320001)
        self.assertIsNone(history.take_ready(100))
        self.assertFalse(history.start_visit("visit-a", 100))

    def test_missing_video_and_lost_audio_are_reported_without_a_fake_clip(self):
        history = RecordingHistory()
        self.assertTrue(history.start_visit("empty", 80))
        self.assertTrue(history.finish_visit("empty", 81))
        result = history.take_ready(87)
        self.assertTrue(result.final)
        self.assertTrue(result.incomplete)
        self.assertEqual((result.video, result.audio), ((), ()))
        with self.assertRaisesRegex(ValueError, "audio incomplete"):
            aligned_audio(((34.0, b"only packet"),), 34, 150)

    def test_backwards_track_timestamp_is_rejected_without_reordering(self):
        history = RecordingHistory()
        for append, rest in (
            (history.append_video, (b"frame", True)),
            (history.append_audio, (b"audio",)),
        ):
            append(91, *rest)
            for invalid in (90.9, 91, float("nan"), float("inf")):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    append(invalid, *rest)
            append(91.1, *rest)


class RecorderParallelTest(unittest.TestCase):
    def setUp(self):
        self.committed = {"audio": Event(), "video": Event()}

        def observe(track, append):
            def append_with_signal(history, *args):
                append(history, *args)
                self.committed[track].set()
            return append_with_signal

        self.enterContext(patch.object(
            RecordingHistory, "append_video", observe("video", RecordingHistory.append_video),
        ))
        self.enterContext(patch.object(
            RecordingHistory, "append_audio", observe("audio", RecordingHistory.append_audio),
        ))

    def recorder(self, video, audio):
        # Only intercept construction to count the workers owned by this instance.
        with patch("native.video.threading.Thread", wraps=Thread) as create_thread:
            recorder = Recorder(video_encoder=video, audio_encoder=audio)
        self.addCleanup(recorder.close)
        self.assertEqual(create_thread.call_count, 2)
        return recorder

    @staticmethod
    def audio(value):
        return bytes((value,)) * PCM_FRAME_BYTES

    @staticmethod
    def video(value):
        return bytes((value,)) * RGB_BYTES

    def await_value(self, read, message):
        deadline = monotonic() + 2
        interval = Event()
        while not (value := read()):
            remaining = deadline - monotonic()
            self.assertGreater(remaining, 0, message)
            interval.wait(min(.01, remaining))
        return value

    def ready(self, recorder, now):
        return self.await_value(lambda: recorder.take_ready(now), "completed clip did not become ready")

    def test_slow_encoder_does_not_block_other_track_but_prevents_early_clip(self):
        for blocked in ("video", "audio"):
            with self.subTest(blocked=blocked):
                started, release = Event(), Event()
                fast = "audio" if blocked == "video" else "video"
                self.committed[fast].clear()
                self.committed[blocked].clear()

                def wait_if_blocked(track):
                    if track == blocked:
                        started.set()
                        if not release.wait(3):
                            raise TimeoutError("synthetic encoder gate was not released")

                class Video:
                    def encode(self, rgb):
                        wait_if_blocked("video")
                        return rgb[:1], True

                class Audio:
                    def encode(self, at, pcm):
                        wait_if_blocked("audio")
                        return [(at, pcm[:1])]

                recorder = self.recorder(Video, Audio)
                self.addCleanup(release.set)
                try:
                    self.assertTrue(recorder.start_visit(blocked, 42))
                    self.assertTrue(recorder.finish_visit(blocked, 42))
                    if blocked == "video":
                        self.assertTrue(recorder.offer_video(32, self.video(21)))
                    else:
                        self.assertTrue(recorder.offer_audio(31.99, self.audio(40)))
                    self.assertTrue(started.wait(2))

                    if fast == "video":
                        self.assertTrue(recorder.offer_video(32, self.video(21)))
                    else:
                        self.assertTrue(recorder.offer_audio(31.99, self.audio(40)))
                    self.assertTrue(self.committed[fast].wait(2), "the other track stayed blocked")
                    self.assertFalse(self.committed[blocked].is_set())
                    self.assertIsNone(recorder.take_ready(48), "an in-flight track must keep this clip pending")
                    release.set()
                    self.assertTrue(self.committed[blocked].wait(2))
                    clip = self.ready(recorder, 48)
                    self.assertEqual((clip.visit_id, clip.video[0], clip.audio[0][1]), (blocked, b"\x15", b"("))
                finally:
                    release.set()
                    recorder.close()

    def test_reset_rejects_both_tracks_already_encoding_or_queued(self):
        started = {track: Event() for track in ("video", "audio")}
        release = {track: Event() for track in ("video", "audio")}
        encoded = {"video": [], "audio": []}

        def gate(track):
            started[track].set()
            if not release[track].wait(3):
                raise TimeoutError("old generation gate was not released")

        class OldVideo:
            def encode(self, rgb):
                encoded["video"].append(rgb[0])
                gate("video")
                return rgb[:1], True

        class OldAudio:
            def encode(self, at, pcm):
                encoded["audio"].append(pcm[0])
                gate("audio")
                raise RuntimeError("an old generation error")

        class NewVideo:
            def encode(self, rgb):
                encoded["video"].append(rgb[0])
                return rgb[:1], True

        class NewAudio:
            def encode(self, at, pcm):
                encoded["audio"].append(pcm[0])
                return [(at, pcm[:1])]

        videos = iter((OldVideo, NewVideo))
        sounds = iter((OldAudio, NewAudio))
        recorder = self.recorder(lambda: next(videos)(), lambda: next(sounds)())
        for event in release.values():
            self.addCleanup(event.set)
        try:
            self.assertTrue(recorder.start_visit("old", 30))
            self.assertTrue(recorder.offer_video(20, self.video(10)))
            self.assertTrue(recorder.offer_audio(20.02, self.audio(10)))
            for event in started.values():
                self.assertTrue(event.wait(2))
            self.assertTrue(recorder.offer_video(20.1, self.video(11)))
            self.assertTrue(recorder.offer_audio(20.11, self.audio(11)))

            recorder.reset()
            self.assertFalse(recorder.finish_visit("old", 31))
            self.assertTrue(recorder.start_visit("fresh", 42))
            self.assertTrue(recorder.finish_visit("fresh", 42))
            self.assertTrue(recorder.offer_video(32, self.video(21)))
            self.assertTrue(recorder.offer_audio(31.99, self.audio(40)))

            release["audio"].set()
            self.assertTrue(self.committed["audio"].wait(2))
            self.assertFalse(self.committed["video"].is_set())
            self.assertIsNone(recorder.take_ready(48))
            release["video"].set()
            self.assertTrue(self.committed["video"].wait(2))
            clip = self.ready(recorder, 48)
            self.assertEqual(clip.visit_id, "fresh")
            self.assertEqual(clip.video, (b"\x15",))
            self.assertEqual([packet for _, packet in clip.audio], [b"("])
            self.assertEqual(encoded, {"video": [10, 21], "audio": [10, 40]})
            self.assertIsNone(recorder.error)
        finally:
            for event in release.values():
                event.set()

    def test_unrelated_future_audio_does_not_delay_finished_clip(self):
        started, release = Event(), Event()

        class Video:
            def encode(self, rgb):
                return rgb[:1], True

        class Audio:
            def encode(self, at, pcm):
                if at > 48:
                    started.set()
                    if not release.wait(3):
                        raise TimeoutError("future input gate was not released")
                return [(at, pcm[:1])]

        recorder = self.recorder(Video, Audio)
        self.addCleanup(release.set)
        self.assertTrue(recorder.start_visit("current", 42))
        self.assertTrue(recorder.finish_visit("current", 42))
        self.assertTrue(recorder.offer_video(32, self.video(21)))
        self.assertTrue(recorder.offer_audio(31.99, self.audio(40)))
        self.assertTrue(recorder.offer_audio(51, self.audio(99)))
        self.assertTrue(started.wait(2))
        self.assertTrue(self.committed["video"].wait(2))
        clip = recorder.take_ready(48)
        self.assertIsNotNone(clip)
        self.assertEqual([packet for _, packet in clip.audio], [b"("])

    def test_current_failure_invalidates_peer_and_close_reclaims_both_workers(self):
        audio_started, video_started = Event(), Event()
        fail_video, release_audio, audio_retired = Event(), Event(), Event()
        worker_ids = Queue()

        class Video:
            def encode(self, rgb):
                worker_ids.put(current_thread())
                video_started.set()
                if not fail_video.wait(3):
                    raise TimeoutError("video gate was not released")
                raise RuntimeError("fixture video encode error")

        class Audio:
            def encode(self, at, pcm):
                worker_ids.put(current_thread())
                audio_started.set()
                if not release_audio.wait(3):
                    raise TimeoutError("audio gate was not released")
                return [(at, pcm[:1])]

            def __del__(self):
                audio_retired.set()

        recorder = self.recorder(Video, Audio)
        self.addCleanup(fail_video.set)
        self.addCleanup(release_audio.set)
        self.assertTrue(recorder.offer_video(21, self.video(1)))
        self.assertTrue(recorder.offer_audio(22, self.audio(2)))
        self.assertTrue(video_started.wait(2))
        self.assertTrue(audio_started.wait(2))
        first, second = worker_ids.get(timeout=1), worker_ids.get(timeout=1)
        self.assertIsNot(first, second)
        fail_video.set()
        self.assertEqual(self.await_value(lambda: recorder.error, "video error not reported"), "RuntimeError")
        self.assertFalse(recorder.offer_video(23, self.video(3)))
        self.assertFalse(recorder.offer_audio(24, self.audio(4)))
        release_audio.set()
        self.assertTrue(audio_retired.wait(2), "peer codec did not retire after current generation failed")
        self.assertFalse(self.committed["audio"].is_set(), "failed generation published its peer's late data")
        recorder.close()
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertFalse(recorder.start_visit("after_close", 42))

    def test_close_discards_running_jobs_and_leaves_no_workers(self):
        worker_ids = Queue()
        release = Event()

        def block():
            worker_ids.put(current_thread())
            if not release.wait(3):
                raise TimeoutError("encoder gate was not released")

        class Video:
            def encode(self, rgb):
                block()
                return rgb[:1], True

        class Audio:
            def encode(self, at, pcm):
                block()
                return [(at, pcm[:1])]

        recorder = self.recorder(Video, Audio)
        self.addCleanup(release.set)
        self.assertTrue(recorder.offer_video(21, self.video(1)))
        self.assertTrue(recorder.offer_audio(22, self.audio(2)))
        workers = [worker_ids.get(timeout=2), worker_ids.get(timeout=2)]
        closer = Thread(target=recorder.close)
        closer.start()
        # A unique visit ID avoids rejection caused by a duplicate call.
        visits = iter(range(1000))
        try:
            self.await_value(
                lambda: not recorder.start_visit(f"close-check-{next(visits)}", 42),
                "close did not stop accepting new visits",
            )
        finally:
            release.set()
            closer.join(4)
        self.assertFalse(closer.is_alive())
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertTrue(all(not event.is_set() for event in self.committed.values()))
