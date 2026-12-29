"""Exercise recorded delivery audio with synthetic PCM and real system FFmpeg."""

from fractions import Fraction
from functools import cache
import json
from math import cos, sin, tau
from pathlib import Path
from struct import pack, unpack
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from native.video.delivery_clip import DeliveryAudio, DeliveryClip
from native.video.maix_avc import AccessUnit
from tests.test_avc_mp4 import AUD, FFMPEG, FFPROBE, adts_packets, ffmpeg, run, video_slices


WIDTH, HEIGHT, FPS = 1920, 1080, 30
RATE = 48_000
ORIGIN = 100
FORMAT_OPTIONS = "aud=1:repeat-headers=1:keyint=30:min-keyint=30:scenecut=0"


@cache
def one_gop():
    if b"libx264 " in ffmpeg("-encoders"):
        stream = ffmpeg(
            "-f", "lavfi", "-i", f"color=blue:size={WIDTH}x{HEIGHT}:rate={FPS}",
            "-frames:v", FPS, "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-threads", 1, "-x264-params", FORMAT_OPTIONS, "-f", "h264", "pipe:1",
        )
    else:
        # The board's system FFmpeg can mux/decode AVC but has no x264 encoder.
        try:
            import av
        except ImportError as error:
            raise unittest.SkipTest("generating AVC requires libx264 in system FFmpeg or PyAV") from error
        codec = av.CodecContext.create("libx264", "w")
        codec.width, codec.height = WIDTH, HEIGHT
        codec.pix_fmt = "yuv420p"
        codec.time_base, codec.framerate = Fraction(1, FPS), Fraction(FPS)
        codec.thread_count, codec.gop_size, codec.max_b_frames = 1, FPS, 0
        codec.options = {
            "preset": "ultrafast", "tune": "zerolatency", "x264-params": FORMAT_OPTIONS,
        }
        frame = av.VideoFrame(WIDTH, HEIGHT, "yuv420p")
        for plane, level in zip(frame.planes, (40, 128, 128)):
            plane.update(bytes([level]) * plane.buffer_size)
        packets = []
        for index in range(FPS):
            frame.pts = index
            packets.extend(codec.encode(frame))
        packets.extend(codec.encode(None))
        stream = b"".join(bytes(packet) for packet in packets)
    boundaries = [match.start() for match in AUD.finditer(stream)] + [len(stream)]
    if len(boundaries) != FPS + 1 or boundaries[0] != 0:
        raise ValueError("expected one synthetic AVC access unit per frame")
    return tuple(stream[left:right] for left, right in zip(boundaries, boundaries[1:]))


@cache
def pcm_tone(frequency):
    return pack("<960h", *(round(8000 * sin(tau * frequency * sample / RATE)) for sample in range(RATE // 50)))


def offer_tone(audio, start, end, frequency):
    for frame in range(round(start * 50), round(end * 50)):
        audio.offer(ORIGIN + frame / 50, pcm_tone(frequency))


@unittest.skipUnless(FFMPEG, "system FFmpeg is unavailable")
class DeliveryClipAudioTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gop = one_gop()

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.clip = DeliveryClip(ffmpeg=FFMPEG)
        self.addCleanup(self.clip.close)
        self.next_frame = 0

    def audio(self):
        audio = DeliveryAudio()
        self.addCleanup(audio.close)
        return audio

    def select(self, audio, start_frame, last_frame):
        for index in range(self.next_frame, last_frame + 1):
            capture_at = ORIGIN + index / FPS
            self.assertTrue(self.clip.offer(AccessUnit(
                at=capture_at + .004, data=self.gop[index % FPS], keyframe=index % FPS == 0,
                captured=index + 1, encoded=index + 1, encode_seconds=.004, capture_at=capture_at,
                device_fps=FPS, requested_fps=FPS, source_width=WIDTH, source_height=HEIGHT,
            )))
        self.next_frame = last_frame + 1
        self.assertTrue(self.clip.mark_start(ORIGIN + start_frame / FPS + 5))
        self.assertTrue(self.clip.mark_end(ORIGIN + last_frame / FPS - 5))
        self.assertTrue(self.clip.ready())
        frozen = self.clip.extract(audio=audio)
        self.addCleanup(frozen.close)
        return frozen

    def check_part(self, path, first_frame, last_frame):
        duration = (last_frame - first_frame + 1) / FPS
        if FFPROBE:
            video, audio = json.loads(run(
                FFPROBE, "-v", "error", "-show_streams", "-of", "json", path,
            ))["streams"]
            self.assertEqual((video["codec_type"], video["codec_name"], video["width"], video["height"]),
                             ("video", "h264", WIDTH, HEIGHT))
            self.assertEqual((audio["codec_type"], audio["codec_name"], int(audio["sample_rate"]), audio["channels"]),
                             ("audio", "aac", RATE, 1))
            for stream in (video, audio):
                self.assertAlmostEqual(float(stream["start_time"]), 0, delta=.001)
                self.assertAlmostEqual(float(stream["duration"]), duration, delta=1 / FPS)

        copied = ffmpeg("-i", path, "-map", "0:v:0", "-c:v", "copy", "-bsf:v", "h264_mp4toannexb",
                        "-f", "h264", "pipe:1")
        first_idr = first_frame - first_frame % FPS
        src = b"".join(self.gop[index % FPS] for index in range(first_idr, last_frame + 1))
        self.assertEqual(video_slices(copied), video_slices(src))
        # ADTS stream copy also verifies 48 kHz AAC mono when ffprobe is absent.
        aac = ffmpeg("-i", path, "-map", "0:a:0", "-c:a", "copy", "-f", "adts", "pipe:1")
        packets = list(adts_packets(aac))
        self.assertTrue(packets)
        self.assertEqual({((packet[2] >> 2) & 15, (packet[2] & 1) << 2 | packet[3] >> 6)
                          for packet in packets}, {(3, 1)})
        raw = ffmpeg("-xerror", "-i", path, "-map", "0:a:0", "-f", "s16le", "pipe:1")
        self.assertAlmostEqual(len(raw) / (2 * RATE), duration, delta=1024 / RATE + .001)
        return unpack(f"<{len(raw) // 2}h", raw)

    def assert_tone(self, pcm, start, frequency):
        wave = pcm[round(start * RATE):round((start + .2) * RATE)]
        self.assertEqual(len(wave), RATE // 5)
        real = sum(sample * cos(tau * frequency * index / RATE) for index, sample in enumerate(wave))
        imaginary = sum(sample * sin(tau * frequency * index / RATE) for index, sample in enumerate(wave))
        self.assertGreater(2 * abs(complex(real, imaginary)) / len(wave), 4000)

    def assert_quiet(self, pcm, start):
        wave = pcm[round(start * RATE):round((start + .2) * RATE)]
        self.assertEqual(len(wave), RATE // 5)
        self.assertLess(max(map(abs, wave)), 200)

    def test_recording_uses_visible_start_and_keeps_single_mic_history_through_the_tail(self):
        audio = self.audio()
        offer_tone(audio, .2, 1.2, 1500)  # Audio under decoder-only preroll must be discarded.
        offer_tone(audio, 1.44, 2.1, 500)
        offer_tone(audio, 6.5, 7.1, 1000)
        offer_tone(audio, 13.0, 13.4, 750)
        offer_tone(audio, 13.6, 14.0, 1500)
        first_frame, last_frame = 41, 405
        selected = self.select(audio, first_frame, last_frame)
        audio.close()
        self.clip.close()

        stop = Event()
        stop.set()
        with self.assertRaises(RuntimeError):
            selected.write(self.folder, stop)
        self.assertFalse(list(self.folder.iterdir()))
        video, cover = selected.write(self.folder)
        self.assertEqual(set(video.parent.iterdir()), {video, cover})
        pcm = self.check_part(video, first_frame, last_frame)
        self.assert_tone(pcm, .2, 500)
        self.assert_quiet(pcm, .85)
        self.assert_tone(pcm, 5.3, 1000)
        self.assert_quiet(pcm, 7.0)
        self.assert_tone(pcm, 11.72, 750)

    def test_second_visit_drops_cancelled_audio_and_each_part_starts_on_its_video_clock(self):
        cancelled = self.audio()
        offer_tone(cancelled, 1.6, 2.4, 1500)
        offer_tone(cancelled, 7.3, 8.0, 1500)
        cancelled.close()
        self.assertFalse(cancelled.offer(ORIGIN + 8.1, pcm_tone(1500)))

        audio = self.audio()
        offer_tone(audio, 6.25, 6.8, 500)
        offer_tone(audio, 7.05, 7.28, 1000)
        offer_tone(audio, 7.46, 8.0, 1000)
        first_frame, boundary, last_frame = 41, 7 * FPS, 358
        selected = self.select(audio, first_frame, last_frame)
        with patch("native.video.delivery_clip._PART_FRAMES", 6 * FPS):
            ((first, _), (second, _)) = selected.write_parts(self.folder)
        first_pcm = self.check_part(first, first_frame, boundary - 1)
        second_pcm = self.check_part(second, boundary, last_frame)
        self.assert_quiet(first_pcm, .4)
        self.assert_tone(first_pcm, 5.0, 500)
        self.assert_tone(second_pcm, .5, 1000)
        self.assert_quiet(second_pcm, 2.0)


if __name__ == "__main__":
    unittest.main()
