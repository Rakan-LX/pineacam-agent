"""Exercise the real RTSP endpoint with synthetic pixels only."""
from base64 import b64encode
from importlib.util import find_spec
import http.client
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import struct
import socket
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw
from ui.board_mirror import CameraRelay, _Rtp
from ui.board_sync import BoardSyncServer


class SyntheticCamera(BaseHTTPRequestHandler):
    """Simulate the loopback AVC preview with deterministic 16:9 pictures."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/api/status":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
            return
        if self.path != "/stream.avc":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-yingmen-avc; version=1")
        self.end_headers()
        try:
            for index in range(600):
                unit = self.server.units[index % len(self.server.units)]
                flags = 1 if index % len(self.server.units) == 0 else 0
                self.wfile.write(struct.pack("!IQB3x", len(unit), index * 1_000_000 // 30, flags) + unit)
                time.sleep(1 / 30)
        except OSError:
            pass


def synthetic_camera(width=640, height=360):
    import av
    from fractions import Fraction
    encoder = av.CodecContext.create("libx264", "w")
    encoder.width, encoder.height, encoder.pix_fmt = width, height, "yuv420p"
    encoder.thread_count = 1
    encoder.time_base = Fraction(1, 30)
    encoder.framerate = Fraction(30)
    encoder.options = {"preset": "ultrafast", "tune": "zerolatency",
                       "x264-params": "annexb=1:repeat-headers=1:keyint=30:scenecut=0"}
    encoder.open()
    source = ThreadingHTTPServer(("127.0.0.1", 0), SyntheticCamera)
    source.units = []
    for index in range(30):
        picture = Image.new("RGB", (width, height), "red")
        ink = ImageDraw.Draw(picture)
        ink.rectangle((width // 2, 0, width, height // 2), fill="green")
        ink.rectangle((0, height // 2, width // 2, height), fill="blue")
        ink.rectangle((width // 2, height // 2, width, height), fill="yellow")
        x = index * width // 32
        ink.rectangle((x, height * .45, x + width // 16, height * .55), fill="white")
        frame = av.VideoFrame.from_image(picture).reformat(format="yuv420p")
        frame.pts = index
        source.units.append(b"".join(map(bytes, encoder.encode(frame))))
    threading.Thread(target=source.serve_forever, args=(.1,), daemon=True).start()
    return source


class TestMirror(unittest.TestCase):
    def test_pairing_limits_reconnect_and_revocation(self):
        with CameraRelay("127.0.0.1", 0) as server:
            first, second = object(), object()
            localhost = "127.0.0.1"
            self.assertEqual(server.acquire(first, localhost, b""), 401)
            server.toggle()
            pin, paired = server.panel()
            self.assertFalse(paired)
            with patch("ui.board_mirror.time.monotonic", return_value=time.monotonic() + 121):
                self.assertEqual(server.panel(), (None, False))
            server.toggle()
            for _ in range(5):
                self.assertEqual(server.acquire(first, localhost, b"invalid"), 401)
            self.assertEqual(server.panel(), (None, False))
            server.toggle()
            pin, _ = server.panel()
            auth = b"Basic " + b64encode(f"yingmen:{pin}".encode())
            self.assertEqual(server.acquire(first, localhost, auth), 200)
            self.assertEqual(server.panel(), (None, True))
            self.assertEqual(server.acquire(second, localhost, auth), 453)
            self.assertTrue(server.authorized(localhost, auth))
            self.assertFalse(server.authorized("127.0.0.2", auth))
            server.release(first)
            self.assertEqual(server.acquire(second, "127.0.0.2", auth), 401)
            self.assertEqual(server.acquire(second, localhost, auth), 200)
            server.toggle()
            self.assertFalse(server.active(second))
            self.assertFalse(server.authorized(localhost, auth))
            self.assertEqual(server.acquire(second, localhost, auth), 401)

    def test_unauthorized_describe_does_not_start_reader(self):
        with CameraRelay("127.0.0.1", 0) as server, patch("ui.board_mirror._Camera") as camera:
            with socket.create_connection(("127.0.0.1", server.port), timeout=3) as sock:
                sock.sendall(b"DESCRIBE rtsp://127.0.0.1/camera RTSP/1.0\r\nCSeq: 1\r\n\r\n")
                self.assertIn(b'401 Unauthorized', sock.recv(1024))
            camera.assert_not_called()

    def test_rtp_fragment_markers_and_sequence_wrap(self):
        rtp = _Rtp()
        rtp.seq = 65535
        nal = b"\x65" + bytes(range(256)) * 15
        packets = rtp.picture([b"\x67\x44", nal], 0)
        parts = []
        while packets:
            self.assertEqual(packets[:2], b"$\x00")
            length = int.from_bytes(packets[2:4], "big")
            parts.append(packets[4:4+length])
            del packets[:4+length]
        self.assertEqual([int.from_bytes(p[2:4], "big") for p in parts], [65535, 0, 1, 2])
        self.assertEqual([p[1] for p in parts], [96, 96, 96, 224])
        self.assertEqual([p[13] for p in parts[1:]], [133, 5, 69])
        self.assertEqual(b"".join(p[14:] for p in parts[1:]), nal[1:])

    def test_only_paired_viewer_receives_panel_symbols(self):
        with CameraRelay("127.0.0.1", 0) as relay, BoardSyncServer(host="127.0.0.1", port=0) as sync:
            sync.enable_tablet(relay.authorized)
            relay.toggle()
            code, _ = relay.panel()
            auth = "Basic " + b64encode(f"yingmen:{code}".encode()).decode()
            sync.publish({"phase": "standby"}, panel={"link": "wifi"})
            conn = http.client.HTTPConnection("127.0.0.1", sync.port, timeout=2)
            try:
                conn.request("GET", "/ui/state")
                self.assertNotIn("panel", json.loads(conn.getresponse().read()))
                conn.request("GET", "/ui/tablet", headers={"Authorization": auth})
                res = conn.getresponse()
                self.assertEqual(res.status, 401)
                res.read()
                self.assertEqual(relay.acquire(object(), "127.0.0.1", auth.encode()), 200)
                conn.request("GET", "/ui/tablet", headers={"Authorization": auth})
                with conn.getresponse() as res:
                    self.assertEqual(res.status, 200)
                    line = res.readline()
                    self.assertEqual(json.loads(line[6:])["panel"]["link"], "wifi")
                    self.assertNotIn(code.encode(), line)
                    relay.revoke()
                    sync.publish({"phase": "standby"})
                    self.assertEqual(res.read(), b"\n")
            finally:
                conn.close()

    @unittest.skipUnless(find_spec("av"), "board H.264 stack required")
    def test_rtsp_relays_camera_and_reconnects(self):
        import av
        with synthetic_camera() as source, CameraRelay("127.0.0.1", 0, status_port=source.server_port) as server:
            self.addCleanup(source.shutdown)
            server.toggle()
            code, _ = server.panel()
            for _ in range(2):
                with av.open(f"rtsp://yingmen:{code}@127.0.0.1:{server.port}/camera",
                             options={"rtsp_transport": "tcp", "analyzeduration": "200000"},
                             timeout=(6, 4)) as stream:
                    self.assertEqual(len(stream.streams), 1)
                    self.assertEqual(stream.streams.video[0].codec_context.name, "h264")
                    frames = stream.decode(video=0)
                    one = next(frames)
                    self.assertEqual((one.width, one.height), (640, 360))
                    actual = one.to_image()
                    for x, y, channel in ((10, 10, 0), (630, 10, 1), (10, 350, 2), (630, 350, 0)):
                        self.assertGreater(actual.getpixel((x, y))[channel], 100)
                    times = [next(frames).time for _ in range(16)]
                    self.assertTrue(all(b > a for a, b in zip(times, times[1:])))
                    self.assertAlmostEqual(times[-1] - times[0], .5, places=3)
                for _ in range(30):
                    if server._viewer is None:
                        break
                    time.sleep(.05)
                self.assertIsNone(server._viewer)
