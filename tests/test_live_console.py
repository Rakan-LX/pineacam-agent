"""Independent acceptance of the live console, using only simulated devices."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest


CONSOLE = Path(__file__).resolve().with_name("live_console.py")
SUCCESS = (200, 202)
GUARD_MARKER = "LIVE_CONSOLE_TEST_GUARD"
GUARDED_ENTRY = """
import os
import runpy
import sys

def audit(event, args):
    blocked = event in {
        'socket.connect', 'socket.sendto', 'subprocess.Popen', 'os.system',
        'os.exec', 'os.posix_spawn', 'os.fork', 'os.startfile',
        'os.mkdir', 'os.rename', 'os.remove', 'os.rmdir',
    }
    if event == 'socket.bind':
        address = args[1]
        blocked = address != ('127.0.0.1', int(sys.argv[-1]))
    if event in {'socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr'}:
        blocked = args[0] not in {'127.0.0.1', 'localhost'}
    if event == 'socket.getnameinfo':
        blocked = args[0][0] != '127.0.0.1'
    if event == 'open':
        path, mode, flags = args
        blocked = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
    if blocked:
        print('LIVE_CONSOLE_TEST_GUARD ' + event, file=sys.stderr, flush=True)
        raise PermissionError(event)

sys.addaudithook(audit)
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""


class LiveConsoleAcceptanceTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="yingmen-console-test-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            self.port = reservation.getsockname()[1]
        self.host = f"127.0.0.1:{self.port}"
        self.origin = f"http://{self.host}"
        self.process = subprocess.Popen(
            [sys.executable, "-B", "-c", GUARDED_ENTRY, str(CONSOLE),
             "--simulate", "--port", str(self.port)],
            cwd=self.directory,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.addCleanup(self.close_console)
        deadline = monotonic() + 8
        while monotonic() < deadline:
            if self.process.poll() is not None:
                _, stderr = self.process.communicate()
                self.fail(f"Simulated console exited before serving HTTP\n{stderr}")
            try:
                self.status()
            except OSError:
                sleep(0.05)
            else:
                return
        self.fail("Simulated console did not serve HTTP within eight seconds")

    def close_console(self):
        if self.process.poll() is None:
            try:
                self.post("quit")
            except OSError:
                pass
        try:
            stdout, stderr = self.process.communicate(timeout=6)
        except subprocess.TimeoutExpired:
            self.process.kill()
            stdout, stderr = self.process.communicate(timeout=3)
            self.fail(f"Simulated console did not exit after /api/quit\n{stdout}\n{stderr}")
        self.assertNotIn(GUARD_MARKER, stderr, stderr)
        self.assertEqual(self.process.returncode, 0, stdout + stderr)
        self.assertEqual(list(self.directory.iterdir()), [])

    def request(self, method, path, *, headers=None, body=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def post(self, action, *, headers=None, body=b"{}"):
        if headers is None:
            headers = {
                "Origin": self.origin,
                "X-Yingmen": "1",
                "Content-Type": "application/json",
            }
        code, _, content = self.request("POST", f"/api/{action}", headers=headers, body=body)
        return code, json.loads(content)

    def status(self):
        code, headers, body = self.request("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        return json.loads(body)

    def action(self, action):
        code, payload = self.post(action)
        self.assertIn(code, SUCCESS, payload)
        return payload

    def wait_for_status(self, predicate, timeout=5):
        deadline = monotonic() + timeout
        state = self.status()
        while not predicate(state) and monotonic() < deadline:
            sleep(0.05)
            state = self.status()
        self.assertTrue(predicate(state), state)
        return state

    def assert_idle(self, state):
        self.assertEqual(state["camera"], "paused")
        self.assertEqual(state["audio"], "idle")
        self.assertEqual(state["phase"], "idle")
        self.assertIsNone(state["mic_level"])

    def test_home_defaults_to_idle_and_uses_same_origin_assets(self):
        code, headers, body = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn(b"https://", body)
        state = self.status()
        self.assertEqual(state["mode"], "simulate")
        self.assert_idle(state)
        self.assertEqual(state["frame_id"], 0)
        self.assertFalse(state["closing"])
        self.assertEqual(self.request("GET", "/frame.jpg")[0], 404)

    def test_start_and_pause_advances_frames_then_clears_preview(self):
        self.action("start")
        first = self.wait_for_status(lambda state: state["camera"] == "live" and state["frame_id"] > 0)
        with ThreadPoolExecutor(max_workers=4) as threads:
            responses = list(threads.map(lambda _: self.request("GET", "/frame.jpg"), range(8)))
        for code, headers, frame in responses:
            self.assertEqual(code, 200)
            self.assertEqual(headers["Content-Type"], "image/jpeg")
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertGreaterEqual(int(headers["X-Frame-Id"]), first["frame_id"])
            self.assertTrue(frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9"))
        self.wait_for_status(lambda state: state["frame_id"] > first["frame_id"])
        self.action("pause")
        self.wait_for_status(lambda state: state["camera"] == "paused")
        self.assertEqual(self.request("GET", "/frame.jpg")[0], 404)

    def test_concurrent_audio_has_one_owner_and_controls_release_devices(self):
        self.action("start")
        self.wait_for_status(lambda state: state["camera"] == "live" and state["frame_id"] > 0)
        with ThreadPoolExecutor(max_workers=6) as threads:
            responses = list(threads.map(self.post, ["mic"] * 6))
        codes = [code for code, _ in responses]
        self.assertEqual(sum(code in SUCCESS for code in codes), 1, responses)
        self.assertEqual(codes.count(409), 5, responses)
        state = self.wait_for_status(lambda state: state["mic_level"] is not None)
        self.assertEqual(state["audio"], "mic")
        self.assertEqual(state["phase"], "listening")
        self.assertGreaterEqual(state["mic_level"], 0)
        self.assertLessEqual(state["mic_level"], 1)
        self.action("stop")
        state = self.wait_for_status(lambda state: state["audio"] == "idle")
        self.assertEqual(state["camera"], "live")
        self.assertIsNone(state["mic_level"])
        self.assertEqual(self.request("GET", "/frame.jpg")[0], 200)
        self.action("mic")
        self.wait_for_status(lambda state: state["mic_level"] is not None)
        self.action("pause")
        state = self.wait_for_status(lambda state: state["camera"] == "paused" and state["audio"] == "idle")
        self.assert_idle(state)
        self.assertEqual(self.request("GET", "/frame.jpg")[0], 404)

    def test_speaker_and_dialog_report_phases_and_match(self):
        self.action("speaker")
        state = self.wait_for_status(lambda state: state["phase"] == "playing")
        self.assertEqual(state["audio"], "speaker")
        self.wait_for_status(lambda state: state["audio"] == "idle")
        self.action("dialog")
        self.wait_for_status(lambda state: state["phase"] == "playing")
        self.wait_for_status(lambda state: state["phase"] == "listening")
        self.wait_for_status(lambda state: state["phase"] == "recognizing")
        state = self.wait_for_status(lambda state: state["audio"] == "idle")
        self.assertEqual(state["dialog_result"], "match")
        self.assert_idle(state)

    def test_expired_heartbeat_releases_camera_and_discards_last_frame(self):
        self.action("start")
        self.wait_for_status(lambda state: state["camera"] == "live" and state["frame_id"] > 0)
        last_heartbeat = monotonic()
        deadline = last_heartbeat + 19
        while monotonic() < deadline:
            status, _, _ = self.request("GET", "/api/status?passive=1")
            self.assertEqual(status, 200)
            code, _, _ = self.request("GET", "/frame.jpg")
            if code == 404:
                break
            self.assertEqual(code, 200)
            sleep(0.3)
        else:
            self.fail("Preview retained its last frame after the 15-second status heartbeat expired")
        self.assertGreaterEqual(monotonic() - last_heartbeat, 14)
        self.assert_idle(self.wait_for_status(lambda state: state["camera"] == "paused"))

    def test_host_origin_and_control_header_are_required(self):
        valid = {"Origin": self.origin, "X-Yingmen": "1", "Content-Type": "application/json"}
        rejected = {
            "wrong host": {**valid, "Host": "other.invalid"},
            "other origin": {**valid, "Origin": "http://other.invalid"},
            "missing origin": {key: value for key, value in valid.items() if key != "Origin"},
            "missing control header": {key: value for key, value in valid.items() if key != "X-Yingmen"},
            "wrong control header": {**valid, "X-Yingmen": "0"},
            "cross-site fetch": {**valid, "Sec-Fetch-Site": "cross-site"},
        }
        for reason, headers in rejected.items():
            with self.subTest(reason=reason):
                code, _ = self.post("start", headers=headers)
                self.assertIn(code, (400, 403))
        for body in (b"{", b"[]", b'{"unexpected":true}'):
            with self.subTest(body=body):
                code, _ = self.post("start", headers=valid, body=body)
                self.assertEqual(code, 400)
        for headers in ({"Host": "other.invalid"}, {"Origin": "http://other.invalid"},
                        {"Sec-Fetch-Site": "cross-site"}):
            with self.subTest(headers=headers):
                code, response_headers, _ = self.request("GET", "/api/status", headers=headers)
                self.assertIn(code, (400, 403))
                self.assertIsNone(response_headers["Access-Control-Allow-Origin"])
        self.assert_idle(self.status())

    def test_quit_exits_with_active_devices_and_releases_the_port(self):
        self.action("start")
        self.wait_for_status(lambda state: state["camera"] == "live" and state["frame_id"] > 0)
        self.action("mic")
        self.wait_for_status(lambda state: state["phase"] == "listening")
        self.action("quit")
        self.assertEqual(self.process.wait(timeout=6), 0)
        with self.assertRaises(OSError):
            self.request("GET", "/api/status")


if __name__ == "__main__":
    unittest.main()
