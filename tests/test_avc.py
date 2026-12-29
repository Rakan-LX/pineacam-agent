"""Independent AVC probe and console tests with synthetic inputs."""

from contextlib import closing, nullcontext
from fractions import Fraction
from functools import partial
from http.client import HTTPConnection
import json
from pathlib import Path
from queue import Empty, Queue
import shutil
from struct import Struct
import subprocess
from tempfile import TemporaryDirectory
from threading import Condition, Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from native.busy import BusyLease
from native.video import avc_worker
from tests import live_console, probe_avc
from tests.live_avc import Reader


_WIRE_HEADER = Struct("!IQB3x")
_FIRST_IDR = b"\x00\x00\x00\x01\x67\x64\x00\x28\x80\x00\x00\x01\x68\xee\x80\x00\x00\x01\x65\x88"
_DELTA = b"\x00\x00\x01\x41\x92"


def unit(sequence, *, keyframe=False):
    timestamp = sequence / 30
    return SimpleNamespace(
        at=timestamp, capture_at=timestamp, data=_FIRST_IDR if keyframe else _DELTA,
        keyframe=keyframe, captured=sequence, encoded=sequence, encode_seconds=.004,
        device_fps=None, requested_fps=30,
    )


class ProbeTest(unittest.TestCase):
    def test_access_unit_checks_include_idr_parameter_sets_and_flags(self):
        self.assertTrue(probe_avc.check_access_unit(unit(1, keyframe=True)))
        self.assertFalse(probe_avc.check_access_unit(unit(2)))
        missing = unit(1, keyframe=True)
        missing.data = b"\x00\x00\x01\x65\x88"
        with self.assertRaisesRegex(probe_avc.ProbeFailure, "SPS and PPS"):
            probe_avc.check_access_unit(missing)
        with self.assertRaisesRegex(probe_avc.ProbeFailure, "frame or IDR flag"):
            probe_avc.check_access_unit(SimpleNamespace(data=_FIRST_IDR, keyframe=False))

    def test_encoder_deadline_sets_stop_and_releases_lease(self):
        stop = Event()
        directory = Path(self.enterContext(TemporaryDirectory()))
        busy = directory / "busy"
        args = SimpleNamespace(width=1920, height=1080, fps=30, frames=90, timeout=.05)

        def stalled_encoder(stop, publish, **options):
            self.assertEqual(options["bitrate"], 4_000_000)
            self.assertTrue(options["synthetic"])
            self.assertTrue(busy.exists())
            self.assertTrue(stop.wait(1))

        evidence = {}
        with self.assertRaisesRegex(probe_avc.ProbeFailure, "acquisition deadline"):
            probe_avc.encode_sample(
                SimpleNamespace(stream=stalled_encoder), BusyLease(busy, device="camera"),
                directory / "sample.h264", args, stop, evidence,
            )
        self.assertFalse(busy.exists())
        self.assertTrue(evidence["busy_released"])
        self.assertEqual(evidence["frames"], 0)

    def test_worker_diagnostics_expose_only_fixed_labels(self):
        def fail(_):
            raise avc_worker.AVCWorkerError(
                "details from the SDK", code="encode_failed", kind="RuntimeError",
                step="preparing synthetic input", line=123,
            )

        evidence = probe_avc.stage({}, "hardware_encode", fail)
        self.assertEqual(evidence, {
            "status": "failed", "reason": "encode_failed", "worker_error_kind": "RuntimeError",
            "worker_step": "preparing synthetic input", "worker_line": 123,
        })

    def test_pyav_mp4_fallback_checks_the_same_stream_properties(self):
        video = SimpleNamespace(
            codec_context=SimpleNamespace(name="h264", width=1920, height=1080),
            time_base=Fraction(1, 30), start_time=0, duration=90, average_rate=Fraction(30),
        )
        audio = SimpleNamespace(
            codec_context=SimpleNamespace(name="aac", sample_rate=48000),
            time_base=Fraction(1, 48000), start_time=0, duration=144000,
        )
        source = SimpleNamespace(
            streams=SimpleNamespace(video=[video], audio=[audio]),
            decode=lambda *, video: iter(range(90)),
        )
        fake_av = SimpleNamespace(open=lambda *args, **kwargs: nullcontext(source))
        args = SimpleNamespace(width=1920, height=1080, fps=30, timeout=12)
        stats = {}
        with patch.dict("sys.modules", {"av": fake_av}):
            probe_avc.check_mp4(None, Path("synthetic.mp4"), args, 90, stats)
            self.assertEqual(stats["inspector"], "pyav")
            self.assertEqual(stats["video_frames"], 90)
            audio.duration -= 48000
            with self.assertRaisesRegex(probe_avc.ProbeFailure, "alignment mismatch"):
                probe_avc.check_mp4(None, Path("synthetic.mp4"), args, 90, {})

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
    def test_ffmpeg_stream_copy_retains_video_and_adds_aligned_aac(self):
        ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
        encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True,
                                  text=True, timeout=10, check=True).stdout
        if "libx264" not in encoders:
            self.skipTest("FFmpeg libx264 synthetic fixture generator unavailable")
        directory = Path(self.enterContext(TemporaryDirectory()))
        raw, container = directory / "sample.h264", directory / "sample.mp4"
        args = SimpleNamespace(width=320, height=240, fps=30, timeout=12)
        frames = 45
        probe_avc.make_decode_input(ffmpeg, raw, args, frames)
        mux, streams, decoded = {}, {}, {}
        probe_avc.copy_into_mp4(ffmpeg, raw, container, args, frames, mux)
        probe_avc.check_mp4(ffprobe, container, args, frames, streams)
        probe_avc.software_decode(ffmpeg, container, frames, args.timeout, decoded)
        self.assertEqual(mux["video"], "stream_copy")
        self.assertEqual((streams["video"], streams["audio"]), ("h264", "aac"))
        self.assertEqual(decoded["frames"], frames)


class AvcReaderTest(unittest.TestCase):
    def test_overflow_discards_reference_chain_until_next_idr(self):
        changed = Condition()
        reader = Reader(changed)
        with changed:
            reader.offer(unit(1, keyframe=True))
        self.assertEqual(reader.read(0), (False, (_FIRST_IDR, 33333, 3)))

        with changed:
            for sequence in range(2, 7):
                reader.offer(unit(sequence))
        self.assertEqual(reader.read(0), (False, None))
        with changed:
            reader.offer(unit(7, keyframe=True))
            reader.offer(unit(8))
        self.assertEqual(reader.read(0), (False, (_FIRST_IDR, 233333, 3)))
        self.assertEqual(reader.read(0), (False, (_DELTA, 266667, 0)))


class AvcConsoleTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.busy = directory / "busy"
        self.encoder_options = Queue()
        self.pending = Queue()
        self.enterContext(patch.object(live_console, "BusyLease", partial(BusyLease, self.busy)))
        self.enterContext(patch.object(avc_worker, "stream", self.scripted_encoder))

    def scripted_encoder(self, stop, publish, **options):
        self.encoder_options.put(options)
        while not stop.is_set():
            try:
                item = self.pending.get(timeout=.02)
            except Empty:
                continue
            if isinstance(item, Exception):
                raise item
            publish(item)

    def start_server(self, *, avc):
        self.console = live_console.Console(avc, avc=avc, synthetic_video=avc)
        self.server = live_console.Server(0, self.console)
        self.server.authority = f"127.0.0.1:{self.server.server_port}"
        self.shutdown = Event()
        self.thread = Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def serve(self):
        with self.server:
            while not self.console.maintain(shutdown=self.shutdown.is_set()):
                self.server.handle_request()

    def close_server(self):
        self.shutdown.set()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive(), "loopback AVC console did not exit")
        self.assertFalse(self.busy.exists())

    def client(self):
        return HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)

    def request(self, path, *, post=False, headers=None):
        request_headers = headers or {}
        if post:
            request_headers = {
                "Origin": f"http://{self.server.authority}",
                "X-Yingmen": "1",
                "Content-Type": "application/json",
            }
        with closing(self.client()) as client:
            client.request("POST" if post else "GET", path,
                           body=b"{}" if post else None, headers=request_headers)
            with client.getresponse() as response:
                return response.status, response.headers, response.read()

    def status(self, expected):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status, _, body = self.request("/api/status")
            self.assertEqual(status, 200)
            state = json.loads(body)
            if state["camera"] == expected:
                return state
            time.sleep(.02)
        self.fail(f"console did not reach camera state {expected}")

    def start_avc(self):
        self.assertEqual(self.request("/api/start", post=True)[0], 202)
        options = self.encoder_options.get(timeout=2)
        self.assertEqual(options, {
            "width": 1920, "height": 1080, "fps": 30, "bitrate": 4_000_000,
            "gop": 30, "synthetic": True, "prefetch": True,
        })

    def open_stream(self, client):
        client.request("GET", "/stream.avc")
        response = client.getresponse()
        self.addCleanup(response.close)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Transfer-Encoding"], "chunked")
        self.assertEqual(response.headers["Content-Type"], "application/x-yingmen-avc; version=1")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response

    def packet(self, response):
        header = response.read(_WIRE_HEADER.size)
        self.assertEqual(len(header), _WIRE_HEADER.size)
        size, stamp, flags = _WIRE_HEADER.unpack(header)
        self.assertGreater(size, 0)
        payload = response.read(size)
        self.assertEqual(len(payload), size)
        return stamp, flags, payload

    def test_jpeg_remains_default_and_never_opens_avc(self):
        self.start_server(avc=False)
        self.assertEqual(self.request("/api/start", post=True)[0], 202)
        state = self.status("live")
        self.assertEqual(state["preview_format"], "jpeg")
        code, headers, image = self.request("/frame.jpg")
        self.assertEqual((code, headers["Content-Type"]), (200, "image/jpeg"))
        self.assertTrue(image.startswith(b"\xff\xd8"))
        self.assertEqual(self.request("/stream.avc")[0], 404)
        self.assertTrue(self.encoder_options.empty())

    def test_avc_wire_format_origin_and_pause_restart_at_idr(self):
        self.start_server(avc=True)
        self.assertEqual(self.request("/stream.avc")[0], 404)
        self.assertEqual(self.request("/stream.avc", headers={"Origin": "http://localhost"})[0], 403)
        self.start_avc()
        self.assertEqual(self.request("/frame.jpg")[0], 404)
        self.assertEqual(self.request("/api/mic", post=True)[0], 409)
        self.assertFalse(self.status("starting")["audio_available"])

        with closing(self.client()) as client, self.open_stream(client) as preview:
            self.assertEqual(self.request("/stream.avc")[0], 409)
            self.pending.put(unit(1))
            self.pending.put(unit(2, keyframe=True))
            self.assertEqual(self.packet(preview), (66667, 3, _FIRST_IDR))
            self.pending.put(unit(3))
            self.assertEqual(self.packet(preview), (100000, 0, _DELTA))
            state = self.status("live")
            self.assertEqual(
                (state["preview_format"], state["video_source"], state["video_codec"]),
                ("avc", "synthetic", "avc1.640028"),
            )
            self.assertEqual((state["video_width"], state["video_height"], state["video_fps"]),
                             (1920, 1080, 30))
            self.assertEqual(state["video_bitrate"], 4_000_000)
            self.assertEqual(state["encode_ms"], 4)
            self.assertIsNone(state["jpeg_ms"])
            self.assertTrue(self.busy.exists())
            self.assertEqual(self.request("/api/pause", post=True)[0], 202)
            self.assertEqual(preview.read(), b"")

        self.assertIsNone(self.status("paused")["video_codec"])
        self.assertFalse(self.busy.exists())
        self.start_avc()
        with closing(self.client()) as client, self.open_stream(client) as preview:
            self.pending.put(unit(1))
            self.pending.put(unit(2, keyframe=True))
            self.assertEqual(self.packet(preview), (66667, 3, _FIRST_IDR))

    def test_encoder_failure_ends_stream_and_releases_busy_marker(self):
        self.start_server(avc=True)
        self.start_avc()
        with closing(self.client()) as client, self.open_stream(client) as preview:
            self.pending.put(RuntimeError("synthetic encoder failure"))
            self.assertEqual(preview.read(), b"")
        self.assertTrue(self.status("error")["camera_error"])
        self.assertFalse(self.busy.exists())
        self.assertEqual(self.request("/stream.avc")[0], 404)


if __name__ == "__main__":
    unittest.main()
