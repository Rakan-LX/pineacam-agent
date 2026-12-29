"""Validate the isolated delivery clip with synthetic AVC access units."""

from dataclasses import replace
from functools import cache
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from native.video.delivery_clip import DeliveryClip, _Gop, _split, _UPLOAD_TARGET
from native.video.maix_avc import AccessUnit
from tests.test_avc_mp4 import AUD, FFMPEG, FFPROBE, ffmpeg, run, video_slices


WIDTH, HEIGHT, FPS = 1920, 1080, 30
FRAMES = 36


@cache
def synthetic_units():
    if b"libx264 " not in ffmpeg("-encoders"):
        raise unittest.SkipTest("FFmpeg has no libx264 synthetic fixture encoder")
    stream = ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=size={WIDTH}x{HEIGHT}:rate={FPS}",
        "-frames:v", FRAMES, "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-b:v", "4M", "-maxrate", "4M", "-bufsize", "4M",
        "-threads", 1, "-x264-params", "aud=1:repeat-headers=1:keyint=30:min-keyint=30:scenecut=0",
        "-f", "h264", "pipe:1",
    )
    offsets = [match.start() for match in AUD.finditer(stream)] + [len(stream)]
    if len(offsets) != FRAMES + 1 or offsets[0] != 0:
        raise ValueError("expected one access unit per synthetic frame")
    return tuple(
        AccessUnit(
            at=100 + index / FPS + .004, data=stream[left:right], keyframe=index % FPS == 0,
            captured=index + 1, encoded=index + 1, encode_seconds=.004, capture_at=100 + index / FPS,
            device_fps=FPS, requested_fps=FPS, source_width=WIDTH, source_height=HEIGHT,
        )
        for index, (left, right) in enumerate(zip(offsets, offsets[1:]))
    )


def offer_range(clip, units, start, stop):
    for index in range(start, stop):
        unit = units[index % FPS]
        capture_at = 100 + index / FPS
        clip.offer(replace(unit, at=capture_at + .004, capture_at=capture_at, captured=index + 1, encoded=index + 1))


class TestDeliverySplit(unittest.TestCase):
    def test_upload_target_preserves_gops_and_attachment_limit(self):
        groups = [_Gop([None] * FPS, 512 * 1024) for _ in range(75)]
        parts = _split(groups, _UPLOAD_TARGET)
        self.assertEqual([len(p) for p in parts], [22, 22, 22, 9])
        self.assertEqual([id(g) for p in parts for g in p], list(map(id, groups)))
        large = [_Gop([None] * FPS, 6 * 1024 * 1024) for _ in range(12)]
        parts = _split(large, _UPLOAD_TARGET)
        self.assertLessEqual(len(parts), 8)
        self.assertEqual(sum(map(len, parts)), len(large))


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg and ffprobe tools are unavailable")
class TestDeliveryClip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.units = synthetic_units()

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.clip = DeliveryClip(ffmpeg=FFMPEG)
        self.addCleanup(self.clip.close)

    def media_streams(self, path):
        return json.loads(run(FFPROBE, "-v", "error", "-count_frames", "-show_streams", "-of", "json", path))["streams"]

    def frame_hash(self, *input_options, input_data=None):
        frame = ffmpeg(*input_options, "-frames:v", "1", "-f", "framemd5", "pipe:1", input_data=input_data)
        return frame.splitlines()[-1].rsplit(b",", 1)[-1].strip()

    def assert_video(self, path, expected):
        stream, = self.media_streams(path)
        self.assertEqual((stream["codec_name"], stream["codec_type"]), ("h264", "video"))
        self.assertEqual((stream["width"], stream["height"]), (WIDTH, HEIGHT))
        self.assertEqual(int(stream["nb_read_frames"]), len(expected))
        self.assertAlmostEqual(float(stream["duration"]), len(expected) / FPS, places=4)
        encoded = ffmpeg("-i", path, "-c:v", "copy", "-bsf:v", "h264_mp4toannexb", "-f", "h264", "pipe:1")
        self.assertEqual(video_slices(encoded), video_slices(b"".join(unit.data for unit in expected)))

    def feed(self, start, stop):
        offer_range(self.clip, self.units, start, stop)

    def test_only_closing_a_large_live_ring_releases_allocator_pages(self):
        self.feed(0, FPS)
        with patch("native.video.delivery_clip._PART_BYTES", 1), \
                patch("native.video.delivery_clip.trim_free_pages") as trim:
            self.clip.extract_range(100, 100.5).close()
            trim.assert_not_called()
            self.clip.close()
            self.clip.close()
            trim.assert_called_once_with()

    def test_preroll_requires_a_fresh_contiguous_five_second_suffix(self):
        with patch("native.video.delivery_clip.time.monotonic", return_value=105) as clock:
            self.assertFalse(self.clip.has_preroll())
            self.feed(0, 5 * FPS)
            self.assertFalse(self.clip.has_preroll())
            self.feed(5 * FPS, 5 * FPS + 1)
            self.assertTrue(self.clip.has_preroll())

            clock.return_value = 107
            self.assertFalse(self.clip.has_preroll())
            clock.return_value = 105.1
            self.feed(5 * FPS + 2, 5 * FPS + 3)
            self.assertFalse(self.clip.has_preroll())

            clock.return_value = 111
            self.feed(6 * FPS, 11 * FPS + 1)
            self.assertTrue(self.clip.has_preroll())
            self.clip.close()
            self.assertFalse(self.clip.has_preroll())

    def test_frozen_clip_writes_playable_silent_video_and_cover(self):
        for unit in self.units[:-1]:
            self.assertTrue(self.clip.offer(unit))
        self.clip.freeze()
        self.assertFalse(self.clip.offer(self.units[-1]))

        video, cover = self.clip.write(self.folder, Event())
        self.assertEqual(video.parent, cover.parent)
        self.assertEqual(video.parent.parent, self.folder)
        self.assert_video(video, self.units[:-1])
        image, = self.media_streams(cover)
        self.assertEqual(image["codec_name"], "mjpeg")
        self.assertEqual((image["width"], image["height"]), (WIDTH, HEIGHT))
        self.assertEqual(int(image["nb_read_frames"]), 1)
        self.assertEqual(set(video.parent.iterdir()), {video, cover})
        self.clip.close()
        self.assertTrue(video.is_file() and cover.is_file())

    def test_missing_encoded_unit_resumes_at_next_keyframe(self):
        for unit in (*self.units[:10], *self.units[11:]):
            self.clip.offer(unit)
        self.clip.freeze()
        video, _ = self.clip.write(self.folder, Event())
        self.assert_video(video, self.units[FPS:])

    def test_cancelled_write_and_close_leave_no_files(self):
        for unit in self.units:
            self.clip.offer(unit)
        self.clip.freeze()
        stop = Event()
        stop.set()
        with self.assertRaises(RuntimeError):
            self.clip.write(self.folder, stop)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.clip.close()
        self.assertFalse(self.clip.offer(self.units[0]))
        with self.assertRaises(RuntimeError):
            self.clip.write(self.folder, Event())
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_marked_clip_has_five_seconds_before_and_after_the_event(self):
        frozen, start_frame, end_frame = self.marked_clip()
        self.clip.close()
        video, cover = frozen.write(self.folder, Event())
        stream, = self.media_streams(video)
        self.assertEqual((stream["codec_type"], stream["codec_name"]), ("video", "h264"))
        self.assertAlmostEqual(float(stream["start_time"]), 0, places=5)
        expected_duration = 10 + (end_frame - start_frame) / FPS
        self.assertAlmostEqual(float(stream["duration"]), expected_duration, delta=1 / FPS + .000001)
        self.assertAlmostEqual(int(stream["nb_read_frames"]) / FPS, expected_duration, delta=2 / FPS)
        expected_first = (start_frame - 5 * FPS) % FPS
        reference = b"".join(unit.data for unit in self.units[:FPS])
        expected_hash = self.frame_hash(
            "-f", "h264", "-i", "pipe:0", "-vf", f"select=eq(n\\,{expected_first})", input_data=reference,
        )
        self.assertEqual(self.frame_hash("-i", video), expected_hash)
        self.assertTrue(cover.is_file())

    def marked_clip(self):
        self.assertFalse(self.clip.mark_start())
        start_frame = 6 * FPS + 12
        end_frame = 8 * FPS + 15
        tail = end_frame + 5 * FPS
        self.feed(0, start_frame + FPS + 1)
        self.assertTrue(self.clip.mark_start(100 + start_frame / FPS))
        self.feed(start_frame + FPS + 1, end_frame + FPS + 1)
        self.assertTrue(self.clip.mark_end(100 + end_frame / FPS))
        self.feed(end_frame + FPS + 1, tail)
        self.assertFalse(self.clip.ready())
        self.feed(tail, tail + FPS)
        self.assertTrue(self.clip.ready())
        frozen = self.clip.extract()
        self.addCleanup(frozen.close)
        self.assertFalse(self.clip.ready())
        return frozen, start_frame, end_frame

    def test_split_clip_keeps_the_complete_window_in_playable_parts(self):
        frozen, start_frame, end_frame = self.marked_clip()
        with patch("native.video.delivery_clip._PART_FRAMES", 6 * FPS):
            parts = frozen.write_parts(self.folder, Event())
        self.assertEqual(len(parts), 3)
        total_duration = 0
        for video, cover in parts:
            stream, = self.media_streams(video)
            self.assertEqual((stream["codec_type"], stream["codec_name"]), ("video", "h264"))
            self.assertAlmostEqual(float(stream["start_time"]), 0, places=5)
            self.assertTrue(0 < int(stream["nb_read_frames"]) <= 6 * FPS)
            total_duration += float(stream["duration"])
            self.assertTrue(cover.is_file())
        expected_duration = 10 + (end_frame - start_frame) / FPS
        self.assertAlmostEqual(total_duration, expected_duration, delta=1 / FPS + .000001)

    def test_parts_have_independent_mux_deadlines_and_a_slow_part_aborts_publication(self):
        self.feed(0, 2 * FPS)
        self.clip.freeze()
        durations = iter((20, 31, 20, 20))

        def write_part(*args):
            clock.return_value += next(durations)
            return 1024

        with patch("native.video.delivery_clip._PART_FRAMES", FPS), \
                patch("native.video.delivery_clip.time.monotonic", return_value=100) as clock, \
                patch.object(self.clip, "_write_part", side_effect=write_part):
            with self.assertLogs("native.video.delivery_clip", level="ERROR") as logs:
                with self.assertRaises(TimeoutError):
                    self.clip.write_parts(self.folder)
            self.assertIn("part=2/2 elapsed_ms=31000 error=TimeoutError", logs.output[0])
            self.assertEqual(list(self.folder.iterdir()), [])
            self.assertEqual(len(self.clip.write_parts(self.folder)), 2)

    def test_marked_clip_clamps_to_retained_continuous_suffix_without_filling_gaps(self):
        for mark, gap, end in ((1 * FPS, None, 8 * FPS), (6 * FPS, 7 * FPS + 1, 8 * FPS),
                               (6 * FPS, None, 130 * FPS)):
            with self.subTest(mark=mark, gap=gap, end=end):
                self.clip.close()
                self.clip = DeliveryClip(ffmpeg=FFMPEG)
                self.addCleanup(self.clip.close)
                self.feed(0, mark + 1)
                self.assertTrue(self.clip.mark_start())
                if gap is None:
                    self.feed(mark + 1, end + 1)
                else:
                    self.feed(mark + 1, gap)
                    self.feed(gap + 1, end + 1)
                self.assertTrue(self.clip.mark_end())
                self.feed(end + 1, end + 5 * FPS + 2)
                self.assertTrue(self.clip.ready())
                frozen = self.clip.extract()
                self.addCleanup(frozen.close)
                units = [unit for group in frozen._gops for unit in group.units]
                self.assertEqual(frozen._frames, len(units))
                self.assertEqual(frozen._bytes, sum(len(unit.data) for unit in units))
                first, last = units[0], units[-1]
                self.assertTrue(first.keyframe)
                self.assertEqual(frozen._preroll, 0)
                self.assertEqual(last.encoded, end + 5 * FPS + 1)
                if mark == FPS:  # Camera started less than five seconds ago.
                    self.assertEqual(first.encoded, 1)
                elif gap is not None:  # Discard the broken GOP and resume at its next IDR.
                    self.assertEqual(first.encoded, (gap // FPS + 1) * FPS + 1)
                else:  # The front of the requested range has passed out of the ring.
                    self.assertGreater(first.capture_at, 100 + mark / FPS - 5)
                    self.assertEqual(first, self.clip._gops[0].units[0])
                self.assertEqual([u.encoded for u in units], list(range(first.encoded, last.encoded + 1)))
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_window_entirely_outside_retained_frames_still_fails(self):
        self.feed(6 * FPS, 9 * FPS)
        for bounds in ((100, 105), (110, 115)):
            with self.subTest(bounds=bounds), self.assertRaises(ValueError):
                self.clip.extract_range(*bounds)
        self.assertEqual(list(self.folder.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
