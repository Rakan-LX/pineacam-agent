from array import array
from importlib.util import find_spec
from math import sin, tau
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from threading import Event
import unittest

from native.video import Clip, codec, mux_clip


FFMPEG = shutil.which("ffmpeg")
FPS = 15
WIDTH = 320
HEIGHT = 240
RATE = 16_000
FRAME_COUNT = 30


def moving_rgb(index):
    left = 24 + 7 * index
    background = b"\x10\x10\x10"
    row = background * WIDTH
    subject = background * left + b"\xf0\xf0\xf0" * 36 + background * (WIDTH - 36 - left)
    return row * 98 + subject * 44 + row * (HEIGHT - 142)


def tone_block(index):
    # The first half is silent, the second half is a 1 kHz tone.
    amplitude = 0 if index < 50 else 12_000
    return struct.pack("<320h", *(round(amplitude * sin(tau * i / 16)) for i in range(320)))


def ffmpeg(*arguments, input_data=None):
    return subprocess.run(
        [FFMPEG, "-nostdin", "-loglevel", "error", *map(str, arguments)],
        input=input_data, stdin=subprocess.DEVNULL if input_data is None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=25,
    ).stdout


class MuxSafetyTest(unittest.TestCase):
    def test_rejects_non_keyframe_and_partial_audio_without_leaving_files(self):
        idr = b"\x00\x00\x00\x01\x67\x00\x00\x01\x68\x00\x00\x01\x65\x01"
        non_keyframe = b"\x00\x00\x01\x41\x01"
        incomplete_adts = b"\xff\xf1\x60\x40\x01\x1f\xfc"
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "clip.mp4"
            with self.assertRaisesRegex(ValueError, "IDR"):
                codec.mux([non_keyframe], [incomplete_adts], output, Event())
            with self.assertRaisesRegex(ValueError, "ADTS"):
                codec.mux([idr], [incomplete_adts], output, Event())
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_cancelled_mux_preserves_preexisting_output(self):
        stop = Event()
        stop.set()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "clip.mp4"
            output.write_bytes(b"preexisting")
            with self.assertRaisesRegex(RuntimeError, "cancel"):
                codec.mux([], [], output, stop)
            self.assertEqual(output.read_bytes(), b"preexisting")
            self.assertEqual(list(Path(directory).iterdir()), [output])


@unittest.skipUnless(FFMPEG, "FFmpeg executable is unavailable")
class RealCodecTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.directory / "clip.mp4"

    def assert_playable_motion_and_sound(self):
        raw = ffmpeg("-i", self.output, "-map", "0:v:0", "-threads", 1,
                     "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1")
        stride = WIDTH * HEIGHT * 3
        self.assertEqual(len(raw), FRAME_COUNT * stride)

        def bright_pixel(index, x):
            return raw[index * stride + (120 * WIDTH + x) * 3]

        self.assertGreater(bright_pixel(0, 42), 175)
        self.assertLess(bright_pixel(0, 245), 65)
        self.assertLess(bright_pixel(FRAME_COUNT - 1, 42), 65)
        self.assertGreater(bright_pixel(FRAME_COUNT - 1, 245), 175)

        pcm = ffmpeg("-i", self.output, "-map", "0:a:0", "-ar", RATE,
                     "-acodec", "pcm_s16le", "-f", "s16le", "pipe:1")
        samples = array("h")
        samples.frombytes(pcm)
        self.assertLessEqual(abs(len(samples) / RATE - FRAME_COUNT / FPS), 0.07)
        self.assertLess(max(map(abs, samples[3_200:9_600])), 200)
        self.assertGreater(max(map(abs, samples[20_000:27_000])), 4_000)
        contents = self.output.read_bytes()
        self.assertLess(contents.index(b"moov"), contents.index(b"mdat"))

    def test_ffmpeg_stream_copy_and_decode_with_synthetic_inputs(self):
        # Generate elementary streams without importing PyAV so this also runs on Windows.
        encoders = ffmpeg("-encoders")
        if b"libx264 " not in encoders:
            self.skipTest("FFmpeg has no libx264 encoder for generating synthetic input")
        video = ffmpeg(
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}",
            "-r", FPS, "-i", "pipe:0", "-pix_fmt", "yuv420p", "-c:v", "libx264",
            "-preset", "ultrafast", "-tune", "zerolatency", "-threads", 1,
            "-f", "h264", "pipe:1",
            input_data=b"".join(moving_rgb(i) for i in range(FRAME_COUNT)),
        )
        adts = ffmpeg(
            "-f", "s16le", "-ar", RATE, "-ac", 1, "-i", "pipe:0",
            "-c:a", "aac", "-b:a", "48k", "-f", "adts", "pipe:1",
            input_data=b"".join(tone_block(i) for i in range(100)),
        )
        packets = []
        while adts:
            size = ((adts[3] & 3) << 11) | (adts[4] << 3) | (adts[5] >> 5)
            self.assertGreaterEqual(size, 7)
            packets.append(adts[:size])
            adts = adts[size:]
        self.assertGreaterEqual(len(packets), 31)
        codec.mux([video], packets[:31], self.output, Event(), ffmpeg=FFMPEG)
        self.assertEqual(list(self.directory.iterdir()), [self.output])
        self.assert_playable_motion_and_sound()

    @unittest.skipUnless(find_spec("av"), "PyAV is unavailable")
    def test_pyav_encoders_and_ffmpeg_mux_preserve_timeline(self):
        import av

        video = codec.Encoder()
        encoded = [video.encode(moving_rgb(index)) for index in range(FRAME_COUNT)]
        self.assertEqual([i for i, (_, key) in enumerate(encoded) if key], [0, FPS])
        audio = codec.AudioEncoder()
        sound = [packet for i in range(106) for packet in audio.encode(20 + i / 50, tone_block(i))]
        self.assertGreaterEqual(len(sound), 31)
        for index, (at, _) in enumerate(sound):
            self.assertAlmostEqual(at, 20 + index * 1024 / RATE, places=6)

        # One missing packet in the silent half must be filled on the capture clock.
        audio_with_gap = tuple(sound[:7] + sound[8:])
        part = Clip("synthetic", 1, 20, 22, True, False,
                    tuple(frame for frame, _ in encoded), audio_with_gap)
        mux_clip(part, self.output, ffmpeg=FFMPEG)
        self.assertEqual(list(self.directory.iterdir()), [self.output])
        self.assert_playable_motion_and_sound()
        with av.open(str(self.output)) as clip:
            picture, track = clip.streams.video[0], clip.streams.audio[0]
            self.assertEqual(picture.codec_context.name, "h264")
            self.assertEqual(track.codec_context.name, "aac")
            self.assertEqual((track.sample_rate, track.channels), (RATE, 1))
            video_start = picture.start_time * picture.time_base
            audio_start = track.start_time * track.time_base
            self.assertLessEqual(abs(video_start - audio_start), 1 / FPS)
            self.assertFalse(picture.codec_context.has_b_frames)
