"""Exercise the console camera path with a MaixPy stand-in and loopback HTTP."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from http.client import HTTPConnection
from importlib.util import find_spec
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch, sentinel

from native import camera as camera_module
from native.busy import BusyLease
from native.camera import Camera, jpeg, worker
from tests import live_console
from tests.test_devices_camera import FAKE_MAIX


_BOARD_MAIX = """
import os
import sys

library_path = os.environ.get("LD_LIBRARY_PATH", "").split(":")
if (sys.platform == "linux" and "/opt/lib" not in library_path
        or os.environ.get("DOOR_CAMERA_TEST_MODE") == "missing-driver"):
    raise ImportError("libax_sys.so: cannot open shared object file")
""" + FAKE_MAIX


class CameraWorkerEnvironmentTest(unittest.TestCase):
    def test_linux_worker_gets_board_library_path_from_clean_or_custom_environment(self):
        for inherited_path in (None, "/custom-sdk"):
            with self.subTest(inherited_path=inherited_path):
                environment = {"PYTHONPATH": "/camera-test"}
                if inherited_path is not None:
                    environment["LD_LIBRARY_PATH"] = inherited_path
                parent_environment = environment.copy()
                linux_os = SimpleNamespace(name="posix", environ=environment, getpid=os.getpid)
                linux_sys = SimpleNamespace(platform="linux", executable=sys.executable)
                child = Mock(spec=socket.socket)
                child.fileno.return_value = 17
                with (
                    patch.object(worker, "os", linux_os),
                    patch.object(worker, "sys", linux_sys),
                    patch.object(worker.subprocess, "Popen", return_value=sentinel.worker) as spawn,
                ):
                    self.assertIs(worker._spawn(child), sentinel.worker)
                self.assertEqual(environment, parent_environment)
                child_environment = spawn.call_args.kwargs.get("env") or environment
                library_path = child_environment.get("LD_LIBRARY_PATH", "").split(":")
                self.assertIn("/opt/lib", library_path)
                self.assertNotIn("/custom-sdk", library_path)
                self.assertEqual(child_environment["PYTHONPATH"], parent_environment["PYTHONPATH"])
                self.assertEqual(spawn.call_args.kwargs["pass_fds"], (17,))


@unittest.skipUnless(jpeg.AVAILABLE or find_spec("PIL"), "JPEG encoder is unavailable")
class LiveCameraTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.busy = directory / "busy"
        self.log = directory / "camera.log"
        (directory / "maix.py").write_text(_BOARD_MAIX, encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {
            "PYTHONPATH": str(directory),
            "DOOR_CAMERA_TEST_LOG": str(self.log),
            "DOOR_CAMERA_TEST_MODE": "normal",
        }))
        os.environ.pop("LD_LIBRARY_PATH", None)
        self.enterContext(patch.object(live_console, "BusyLease", partial(BusyLease, self.busy)))
        self.enterContext(patch("native.camera.Camera", partial(Camera, busy_path=self.busy)))
        self.console = live_console.Console(hardware=True)
        self.addCleanup(self.shutdown_console)

    def shutdown_console(self):
        deadline = time.monotonic() + 7
        while not self.console.maintain(shutdown=True):
            if time.monotonic() >= deadline:
                self.fail("camera console did not shut down")
            time.sleep(.01)

    def wait_for_camera(self, expected, *, minimum_frame=0):
        deadline = time.monotonic() + 6
        while True:
            state = self.console.snapshot(heartbeat=True)
            if state["camera"] == expected and state["frame_id"] >= minimum_frame:
                return state
            if time.monotonic() >= deadline or state["camera"] == "error":
                self.fail(f'expected {expected} at frame {minimum_frame}, '
                          f'got {state["camera"]} at frame {state["frame_id"]}')
            time.sleep(.01)

    def test_clean_environment_reaches_live_and_pause_releases_camera(self):
        self.assertEqual(self.console.frame(), (0, None))
        self.assertFalse(self.busy.exists())
        self.console.act("start")
        self.wait_for_camera("live", minimum_frame=2)
        frame_id, data = self.console.frame()
        self.assertGreaterEqual(frame_id, 2)
        self.assertTrue(data.startswith(b"\xff\xd8"))
        self.assertTrue(data.endswith(b"\xff\xd9"))
        self.assertEqual(self.busy.read_text(encoding="utf-8").strip(), str(os.getpid()))
        self.assertNotIn("LD_LIBRARY_PATH", os.environ)

        self.console.act("pause")
        self.wait_for_camera("paused")
        self.assertIsNone(self.console.frame()[1])
        self.assertFalse(self.busy.exists())
        actions = [line.split()[0] for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(actions, ["open", "close"])

    def test_import_failure_releases_busy_marker_and_allows_next_start(self):
        with patch.dict(os.environ, {"DOOR_CAMERA_TEST_MODE": "missing-driver"}):
            self.console.act("start")
            failure = self.wait_for_camera("error")
        self.assertEqual(self.console.frame(), (0, None))
        self.assertTrue(failure["camera_error"])
        self.assertFalse(self.busy.exists())
        self.assertFalse(self.log.exists())

        self.console.act("start")
        restarted = self.wait_for_camera("live", minimum_frame=1)
        self.assertIsNone(restarted["camera_error"])

    def start_http_server(self):
        self.server = live_console.Server(0, self.console)
        self.server.authority = f"127.0.0.1:{self.server.server_port}"
        self.server_stop = Event()
        self.server_thread = Thread(target=self.serve_http, daemon=True)
        self.addCleanup(self.stop_http_server)
        self.server_thread.start()

    def serve_http(self):
        with self.server:
            while not self.console.maintain(shutdown=self.server_stop.is_set()):
                self.server.handle_request()

    def stop_http_server(self):
        self.server_stop.set()
        self.server_thread.join(timeout=6)
        self.assertFalse(self.server_thread.is_alive(), "HTTP server did not close")

    def connect(self):
        return HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)

    def get(self, client, path, **headers):
        client.request("GET", path, headers=headers)
        with client.getresponse() as response:
            body = response.read()
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return response.status, response.headers, body

    def post(self, action):
        headers = {
            "Origin": f"http://{self.server.authority}",
            "X-Yingmen": "1",
            "Content-Type": "application/json",
        }
        with closing(self.connect()) as client:
            client.request("POST", f"/api/{action}", body=b"{}", headers=headers)
            with client.getresponse() as response:
                self.assertEqual(response.status, 202)
                return json.loads(response.read())

    def get_frame(self, client, previous=None):
        path = "/frame.jpg" if previous is None else f"/frame.jpg?after={previous}"
        status, headers, data = self.get(client, path)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertTrue(data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"))
        sequence = int(headers["X-Frame-Id"])
        if previous is not None:
            self.assertGreater(sequence, previous)
        return sequence

    def test_http_frame_cursor_timeout_and_keep_alive(self):
        self.start_http_server()
        self.post("start")
        self.wait_for_camera("live", minimum_frame=1)
        with closing(self.connect()) as client:
            sequence = self.get_frame(client)
            transport = client.sock
            self.assertIsNotNone(transport)
            self.get_frame(client, sequence)
            self.assertIs(client.sock, transport)

            started = time.monotonic()
            status, _, body = self.get(client, "/frame.jpg?after=9223372036854775807")
            self.assertEqual((status, body), (204, b""))
            self.assertGreaterEqual(time.monotonic() - started, .4)
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertIs(client.sock, transport)

            for query in ("after=", "after=-1", "after=1&after=2", "after=9223372036854775808"):
                with self.subTest(query=query):
                    self.assertEqual(self.get(client, f"/frame.jpg?{query}")[0], 400)
            self.assertEqual(self.get(
                client, "/frame.jpg?after=0", Origin="http://localhost",
            )[0], 403)
            self.post("pause")
            self.wait_for_camera("paused")
            self.assertEqual(self.get(client, "/frame.jpg?after=0")[0], 404)
            self.assertEqual(self.get(client, "/frame.jpg")[0], 404)

    def test_http_slow_client_skips_old_frames_while_preview_exceeds_ten_fps(self):
        self.start_http_server()
        self.post("start")
        self.wait_for_camera("live", minimum_frame=1)
        with closing(self.connect()) as slow, closing(self.connect()) as fast:
            slow_sequence = self.get_frame(slow, 0)
            slow_transport = slow.sock
            sequence = self.get_frame(fast, slow_sequence)
            started = time.monotonic()
            slow_read_at = started + .45
            frames_read = 0
            frames_skipped = 0
            while time.monotonic() - started < 1.5:
                sequence = self.get_frame(fast, sequence)
                frames_read += 1
                if time.monotonic() >= slow_read_at:
                    current = self.get_frame(slow, slow_sequence)
                    self.assertGreaterEqual(current, sequence)
                    frames_skipped += current - slow_sequence - 1
                    slow_sequence = current
                    slow_read_at = time.monotonic() + .45
            self.assertGreater(frames_read / (time.monotonic() - started), 10)
            self.assertGreater(frames_skipped, 10)
            self.assertIs(slow.sock, slow_transport)
            status, _, data = self.get(fast, "/api/status")
            self.assertEqual(status, 200)
            rates = json.loads(data)
            self.assertGreater(rates["capture_fps"], 10)
            self.assertGreater(rates["preview_fps"], 10)
            self.assertGreaterEqual(rates["jpeg_ms"], 0)

        self.post("pause")
        paused = self.wait_for_camera("paused")
        for field in ("capture_fps", "preview_fps", "jpeg_ms"):
            self.assertIsNone(paused[field])

    def test_http_metrics_distinguish_slow_encoding_from_fast_capture(self):
        encode = camera_module.encode

        def slow_encode(*args, **kwargs):
            time.sleep(.14)
            return encode(*args, **kwargs)

        self.start_http_server()
        with patch.object(camera_module, "encode", slow_encode):
            self.post("start")
            self.wait_for_camera("live", minimum_frame=8)
            with closing(self.connect()) as client:
                status, _, data = self.get(client, "/api/status")
            self.post("pause")
            self.wait_for_camera("paused")
        self.assertEqual(status, 200)
        rates = json.loads(data)
        self.assertGreater(rates["capture_fps"], 10)
        self.assertGreater(rates["preview_fps"], 0)
        self.assertLess(rates["preview_fps"], 8)
        self.assertGreaterEqual(rates["jpeg_ms"], 130)

    def test_http_pause_wakes_waiting_client_and_quit_closes_idle_keep_alive(self):
        self.start_http_server()
        self.post("start")
        self.wait_for_camera("live", minimum_frame=1)
        with closing(self.connect()) as idle, closing(self.connect()) as waiting:
            self.get_frame(idle, 0)
            waiting.request("GET", "/frame.jpg?after=9223372036854775807")
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(waiting.getresponse)
                time.sleep(.08)
                if pending.done():
                    with pending.result():
                        self.fail("frame wait finished before pause")
                self.post("pause")
                with pending.result(timeout=1) as response:
                    self.assertEqual(response.status, 404)
                    response.read()
            self.wait_for_camera("paused")
            started = time.monotonic()
            self.post("quit")
            self.server_thread.join(timeout=2)
            self.assertFalse(self.server_thread.is_alive(), "quit waited for idle HTTP connections")
            self.assertLess(time.monotonic() - started, 2)
            self.assertFalse(self.busy.exists())

    def test_http_wait_requests_do_not_renew_heartbeat(self):
        with patch.object(live_console, "HEARTBEAT_SECONDS", 1.2):
            self.start_http_server()
            self.post("start")
            self.wait_for_camera("live", minimum_frame=1)
            with closing(self.connect()) as client:
                sequence = self.get_frame(client)
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    status, headers, _ = self.get(client, f"/frame.jpg?after={sequence}")
                    if status == 404:
                        break
                    self.assertIn(status, (200, 204))
                    if status == 200:
                        sequence = int(headers["X-Frame-Id"])
                else:
                    self.fail("frame requests kept the preview alive without a status heartbeat")
                self.wait_for_camera("paused")
                self.assertEqual(self.get(client, "/frame.jpg")[0], 404)


if __name__ == "__main__":
    unittest.main()
