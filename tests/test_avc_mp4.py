"""Offline checks for packaging the Maix AVC stream as MP4."""

from dataclasses import replace
from fractions import Fraction
from importlib.util import find_spec
import json
from math import sin, tau
from pathlib import Path
import re
import shutil
from struct import pack
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from native.video import annex_b, codec
from native.video.avc_mp4 import mux_access_units
from native.video.maix_avc import AccessUnit


FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
FPS = 30
FRAMES = 60
START = 100.0
AAC_FRAMES = 31
WIDTH, HEIGHT = 160, 96
AUD = re.compile(rb"\0\0(?:\0)?\x01\x09")
ANNEX_B = re.compile(rb"\0\0(?:\0)?\x01")


def run(executable, *args, input_data=None):
    return subprocess.run(
        [executable, *map(str, args)], input=input_data, capture_output=True,
        check=True, timeout=20,
    ).stdout


def ffmpeg(*args, input_data=None):
    return run(FFMPEG, "-nostdin", "-loglevel", "error", *args, input_data=input_data)


def adts_packets(data):
    offset = 0
    while offset < len(data):
        header = data[offset:offset + 7]
        if len(header) < 7 or header[:2] != b"\xff\xf1":
            raise ValueError("expected an ADTS header from FFmpeg")
        size = ((header[3] & 3) << 11) | (header[4] << 3) | (header[5] >> 5)
        if size <= 7 or offset + size > len(data):
            raise ValueError("expected a complete ADTS packet from FFmpeg")
        yield data[offset:offset + size]
        offset += size


def video_slices(data):
    return [nal.rstrip(b"\0") for nal in ANNEX_B.split(data) if nal and (nal[0] & 31) in (1, 5)]


class AnnexBTest(unittest.TestCase):
    def test_mixed_start_codes_and_multiple_slices_of_one_picture(self):
        idr = (b"\0\0\0\0\1\x67\x64\0\0\1\x68\x88"
               b"\0\0\0\1\x65\xb8\0\0\3\1\0\0\1\x65\x4e")
        self.assertEqual(annex_b.inspect_access_unit(idr), (True, [b"\x67\x64", b"\x68\x88"]))
        delta = b"\0\0\1\x41\xe0\0\0\0\1\x41\x58"
        self.assertEqual(annex_b.inspect_access_unit(delta), (False, []))

    def test_rejects_reordered_truncated_and_combined_pictures(self):
        start = b"\0\0\1"
        p = start + b"\x41\xe0"
        for bad in (b"", start, start + b"\x41\0", start + b"\x41\xa0",
                    start + b"\x65\xb8", p + p, p + start + b"\x67\x64"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                annex_b.inspect_access_unit(bad)


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg and ffprobe tools are unavailable")
class AvcMp4Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if b"libx264 " not in ffmpeg("-encoders"):
            raise unittest.SkipTest("FFmpeg has no libx264 synthetic fixture encoder")
        stream = ffmpeg(
            "-f", "lavfi", "-i", f"testsrc2=size={WIDTH}x{HEIGHT}:rate={FPS}",
            "-frames:v", FRAMES, "-pix_fmt", "yuv420p", "-c:v", "libx264",
            "-preset", "ultrafast", "-tune", "zerolatency", "-threads", 1,
            "-x264-params", "aud=1:repeat-headers=1:keyint=30:min-keyint=30:scenecut=0",
            "-f", "h264", "pipe:1",
        )
        offsets = [match.start() for match in AUD.finditer(stream)] + [len(stream)]
        if len(offsets) != FRAMES + 1 or offsets[0] != 0:
            raise ValueError("expected one access unit per synthetic frame")
        cls.video = tuple(
            AccessUnit(
                START + index / FPS + .004, stream[left:right], index % FPS == 0,
                index + 5, index + 1, .004, START + index / FPS, FPS, FPS,
            )
            for index, (left, right) in enumerate(zip(offsets, offsets[1:]))
        )
        sound = ffmpeg(
            "-f", "lavfi", "-i", "sine=frequency=743:sample_rate=16000:duration=2.4",
            "-ac", 1, "-c:a", "aac", "-b:a", "48k", "-f", "adts", "pipe:1",
        )
        cls.audio = tuple(
            (START + (index - 2) * codec.AAC_DURATION + .01, packet)
            for index, packet in enumerate(adts_packets(sound))
        )
        if len(cls.audio) < AAC_FRAMES + 3:
            raise ValueError("expected AAC packets before and after the video interval")

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.output = self.directory / "recording.mp4"

    def mux(self, *, video=None, audio=None, ffmpeg=FFMPEG, **options):
        mux_access_units(
            iter(self.video if video is None else video),
            iter(self.audio if audio is None else audio),
            self.output, start_at=START, ffmpeg=ffmpeg, **options,
        )

    def assert_timeline(self):
        result = json.loads(run(
            FFPROBE, "-v", "error", "-count_frames", "-show_streams", "-of", "json", self.output,
        ))
        video, audio = result["streams"]
        self.assertEqual((video["codec_name"], video["width"], video["height"]),
                         ("h264", WIDTH, HEIGHT))
        self.assertEqual(Fraction(video["avg_frame_rate"]), FPS)
        self.assertEqual(int(video["nb_read_frames"]), FRAMES)
        self.assertEqual(video["has_b_frames"], 0)
        self.assertAlmostEqual(float(video["start_time"]), 0, places=5)
        self.assertAlmostEqual(float(video["duration"]), FRAMES / FPS, places=5)
        self.assertEqual((audio["codec_name"], int(audio["sample_rate"]), audio["channels"]),
                         ("aac", 16_000, 1))
        self.assertEqual(int(audio["nb_read_frames"]), AAC_FRAMES)
        self.assertAlmostEqual(float(audio["start_time"]), 0, places=5)
        self.assertAlmostEqual(float(audio["duration"]), AAC_FRAMES * codec.AAC_DURATION, places=5)
        self.assertEqual(list(self.directory.iterdir()), [self.output])

    def assert_audio_payload(self, expected):
        encoded = ffmpeg("-i", self.output, "-map", "0:a:0", "-c:a", "copy", "-f", "adts", "pipe:1")
        self.assertEqual([packet[7:] for packet in adts_packets(encoded)],
                         [packet[7:] for packet in expected])

    def test_copies_30_fps_video_and_trims_audio_to_common_start(self):
        self.mux()
        self.assert_timeline()
        packet_timestamps = json.loads(run(
            FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_packets", "-show_streams",
            "-show_entries", "packet=pts,dts,duration:stream=time_base", "-of", "json", self.output,
        ))
        clock = Fraction(packet_timestamps["streams"][0]["time_base"])
        self.assertEqual(
            [(packet["pts"] * clock, packet["dts"] * clock, packet["duration"] * clock)
             for packet in packet_timestamps["packets"]],
            [(Fraction(index, FPS), Fraction(index, FPS), Fraction(1, FPS))
             for index in range(FRAMES)],
        )
        video = ffmpeg(
            "-i", self.output, "-map", "0:v:0", "-c:v", "copy", "-bsf:v", "h264_mp4toannexb",
            "-f", "h264", "pipe:1",
        )
        original = video_slices(b"".join(unit.data for unit in self.video))
        self.assertEqual(len(original), FRAMES)
        self.assertEqual(video_slices(video), original)
        self.assert_audio_payload(packet for _, packet in self.audio[2:2 + AAC_FRAMES])

    @unittest.skipUnless(find_spec("av"), "PyAV is unavailable")
    def test_existing_audio_encoder_adts_packets_play_at_16khz(self):
        encoder = codec.AudioEncoder()
        samples = pack("<320h", *(round(8000 * sin(tau * sample / 32)) for sample in range(320)))
        packets = [
            packet
            for index in range(115)
            for packet in encoder.encode(START + index * codec.PCM_DURATION, samples)
        ]
        self.mux(audio=packets)
        self.assert_timeline()
        self.assert_audio_payload(packet for _, packet in packets[:AAC_FRAMES])

    def test_rejects_skipped_encoded_unit(self):
        with self.assertRaises(ValueError):
            self.mux(video=self.video[:10] + self.video[11:])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_rejects_skipped_captured_frame(self):
        video = self.video[:10] + tuple(
            replace(unit, captured=unit.captured + 1) for unit in self.video[10:]
        )
        with self.assertRaises(ValueError):
            self.mux(video=video)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_rejects_a_capture_stall_even_with_continuous_frame_counters(self):
        video = self.video[:10] + tuple(
            replace(unit, capture_at=unit.capture_at + .1, at=unit.at + .1)
            for unit in self.video[10:]
        )
        with self.assertRaises(ValueError):
            self.mux(video=video)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_rejects_missing_first_idr(self):
        with self.assertRaises(ValueError):
            self.mux(video=self.video[1:])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_rejects_missing_interior_audio_packet(self):
        with self.assertRaises(ValueError):
            self.mux(audio=self.audio[:8] + self.audio[9:])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_limits_input_and_muxed_output_and_preserves_preexisting_file(self):
        self.mux()
        input_size = sum(len(unit.data) for unit in self.video) + sum(
            len(packet) for _, packet in self.audio[2:2 + AAC_FRAMES]
        )
        output_size = self.output.stat().st_size
        self.assertGreater(output_size, input_size)
        self.output.write_bytes(b"previous recording")
        for limit in (input_size - 1, output_size - 1):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    self.mux(max_bytes=limit)
                self.assertEqual(self.output.read_bytes(), b"previous recording")
                self.assertEqual(list(self.directory.iterdir()), [self.output])

    def test_cancelled_during_ingest_cleans_up_and_preserves_preexisting_file(self):
        stop = Event()
        self.output.write_bytes(b"previous recording")

        def video():
            yield from self.video[:10]
            stop.set()
            yield from self.video[10:]

        with self.assertRaisesRegex(RuntimeError, "cancel"):
            self.mux(video=video(), stop=stop)
        self.assertEqual(self.output.read_bytes(), b"previous recording")
        self.assertEqual(list(self.directory.iterdir()), [self.output])

    def test_failed_ffmpeg_launch_and_exit_leave_no_files(self):
        with self.assertRaises(FileNotFoundError):
            self.mux(ffmpeg=str(self.directory / "missing-ffmpeg"))
        self.assertEqual(list(self.directory.iterdir()), [])
        with self.assertRaises(RuntimeError):
            self.mux(ffmpeg=sys.executable)
        self.assertEqual(list(self.directory.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
