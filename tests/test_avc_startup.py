"""Check supervised AVC startup with fake child processes and temporary leases."""

from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from io import BytesIO, StringIO
import json
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, call, patch

from native.busy import BusyLease
from native.video import avc_worker
from native.video.maix_avc import AccessUnit, AVCWorkerError
from tests import live_console, probe_avc_startup


_PRIVATE = "fixture-only /tmp/redacted-output TestCredential=98765"
_IDR = b"\x00\x00\x01\x67\x64\x00\x28\x00\x00\x01\x68\xee\x00\x00\x01\x65\x88"


class Socket:
    def __init__(self, reply=b"", *, send_error=None, wait=False):
        self.reply = BytesIO(reply)
        self.send_error = send_error
        self.wait = wait
        self.closed = Event()
        self.commands = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.closed.set()

    def fileno(self):
        return 91

    def settimeout(self, timeout):
        self.timeout = timeout

    def sendall(self, packet):
        self.commands.append(packet)
        if self.send_error is not None:
            raise self.send_error

    def recv(self, size):
        data = self.reply.read(size)
        if not data and self.wait:
            self.closed.wait(self.timeout)
            raise TimeoutError
        return data

    def recv_into(self, buffer):
        data = self.recv(len(buffer))
        buffer[:len(data)] = data
        return len(data)


class StartupTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.busy = root / "busy"
        self.enterContext(patch.object(avc_worker.sys, "platform", "linux"))
        self.socketpair = self.enterContext(patch.object(avc_worker.socket, "socketpair"))
        self.popen = self.enterContext(patch.object(avc_worker.subprocess, "Popen"))
        self.enterContext(patch.object(live_console, "BusyLease", partial(BusyLease, self.busy)))

    def run_stream(self):
        publish = Mock()
        with self.assertRaises(AVCWorkerError) as raised:
            avc_worker.stream(Event(), publish)
        publish.assert_not_called()
        return raised.exception.diagnostics()

    def test_first_request_disconnect_keeps_pending_redacted_native_error(self):
        parent = Socket(b"S\x09!E\x06\x09\x01\x02" + _PRIVATE.encode(),
                        send_error=ConnectionResetError(_PRIVATE))
        child = Socket()
        process = Mock(poll=Mock(return_value=1), wait=Mock(return_value=1), returncode=1)
        self.socketpair.return_value = parent, child
        self.popen.return_value = process
        self.assertEqual(self.run_stream(), {
            "code": "encode_failed", "kind": "RuntimeError",
            "step": "reading initial ISP AE parameters", "line": 258, "signal": None,
        })
        self.assertEqual(parent.commands, [b"N"])
        self.assertTrue(parent.closed.is_set())
        self.assertTrue(child.closed.is_set())
        process.wait.assert_called()

    def test_checkpoint_remains_when_worker_dies_without_failure_packet(self):
        parent = Socket(b"S\x08S\x0f")
        process = Mock(poll=Mock(return_value=-11), wait=Mock(return_value=-11), returncode=-11)
        self.socketpair.return_value = parent, Socket()
        self.popen.return_value = process
        self.assertEqual(self.run_stream(), {
            "code": "worker_exited", "kind": "ProcessSignal", "step": "encoding initial camera frames",
            "line": None, "signal": "SIGSEGV",
        })

    def test_child_reads_first_request_before_reporting_library_load_error(self):
        for command in (b"N", b""):
            with self.subTest(command=command):
                sock = Mock()
                sock.recv.return_value = command
                with (patch.object(avc_worker, "_watch_parent"),
                      patch.object(avc_worker.socket, "socket") as socket,
                      patch.object(avc_worker, "_native", side_effect=OSError(_PRIVATE))):
                    socket.return_value.__enter__.return_value = sock
                    self.assertEqual(avc_worker.main(42, 91, "encode"), 1)
                sock.recv.assert_called_once_with(1)
                sent = sock.sendall.call_args
                if command:
                    self.assertEqual(sent.args, (b"!L\x05\0\0\0",))
                    self.assertLess(sock.mock_calls.index(call.recv(1)),
                                    sock.mock_calls.index(call.sendall(sent.args[0])))
                else:
                    sock.sendall.assert_not_called()

    def test_startup_sigsegv_reaps_worker_and_releases_camera_before_retry(self):
        disconnected = Socket()
        failed_process = Mock(poll=Mock(return_value=-11), wait=Mock(return_value=-11), returncode=-11)
        packet = b"A" + struct.pack("!Idd?QQddI", len(_IDR), 1.004, 1., True, 2, 1, .004, 30., 30)
        healthy = Socket(packet + _IDR, wait=True)
        healthy_process = Mock(poll=Mock(return_value=None), wait=Mock(return_value=0), returncode=None)
        self.socketpair.side_effect = ((disconnected, Socket()), (healthy, Socket()))

        def launch(*args, **options):
            self.assertTrue(self.busy.exists())
            self.assertEqual(options["stdout"], subprocess.DEVNULL)
            self.assertEqual(options["stderr"], subprocess.DEVNULL)
            return failed_process if self.popen.call_count == 1 else healthy_process

        self.popen.side_effect = launch
        console = live_console.Console(True, avc=True)
        self.addCleanup(self.pause_console, console)
        console.act("start")
        failed = self.camera_state(console, "error")
        self.assertEqual(failed["frame_id"], 0)
        self.assertEqual(failed["camera_error_stage"], "worker")
        self.assertEqual(failed["camera_error_code"], "worker_exited")
        self.assertEqual(failed["camera_error_kind"], "ProcessSignal")
        self.assertEqual(failed["camera_error_signal"], "SIGSEGV")
        self.assertIsNone(failed["camera_error_line"])
        self.assertFalse(self.busy.exists())
        self.assertTrue(disconnected.closed.is_set())
        failed_process.wait.assert_called()

        console.act("start")
        running = self.camera_state(console, "live")
        self.assertEqual(running["frame_id"], 1)
        self.assertEqual(running["device_fps"], 30.)
        for suffix in ("code", "line", "stage", "kind", "signal"):
            self.assertIsNone(running[f"camera_error_{suffix}"])
        self.assertTrue(self.busy.exists())

        self.pause_console(console)
        self.assertTrue(healthy.closed.is_set())
        healthy_process.wait.assert_called()
        self.assertFalse(self.busy.exists())

    def test_untrusted_launch_error_does_not_escape(self):
        self.socketpair.return_value = Socket(), Socket()
        self.popen.side_effect = OSError(_PRIVATE)
        publish = Mock()
        with self.assertRaises(AVCWorkerError) as raised:
            avc_worker.stream(Event(), publish)
        publish.assert_not_called()
        self.assertNotIn(_PRIVATE, str(raised.exception))
        self.assertEqual(raised.exception.diagnostics()["code"], "launch_failed")

    def camera_state(self, console, state):
        with console.frame_changed:
            self.assertTrue(console.frame_changed.wait_for(lambda: console.camera == state, 2), state)
        return console.snapshot()

    def pause_console(self, console):
        console.act("pause")
        self.camera_state(console, "paused")


class ProbeTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.busy = directory / "busy"
        self.enterContext(patch.object(probe_avc_startup, "BusyLease", partial(BusyLease, self.busy)))

    def test_default_requires_explicit_source(self):
        with patch.object(avc_worker, "stream") as stream, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as rejected:
                probe_avc_startup.main([])
        self.assertEqual(rejected.exception.code, 2)
        stream.assert_not_called()
        self.assertFalse(self.busy.exists())

    def test_only_first_unit_is_used_and_no_payload_is_printed(self):
        for flag, synthetic in (("--synthetic", True), ("--camera-first-frame", False)):
            with self.subTest(flag=flag):
                unit = AccessUnit(
                    1.004, _IDR + _PRIVATE.encode(), True, 2, 1, .004, 1.,
                    None if synthetic else 30., 30,
                )

                def stream(stop, publish, **options):
                    self.assertTrue(self.busy.exists())
                    limit = options.pop("startup_timeout")
                    self.assertGreater(limit, 0)
                    self.assertLessEqual(limit, 3)
                    self.assertEqual(options, {
                        "fps": 30, "bitrate": 4_000_000, "gop": 30, "synthetic": synthetic,
                    })
                    publish(unit)
                    self.assertTrue(stop.is_set())
                    publish(None)

                with patch.object(avc_worker, "stream", stream), redirect_stdout(StringIO()) as output:
                    self.assertEqual(probe_avc_startup.main([flag]), 0)
                self.assertNotIn(_PRIVATE, output.getvalue())
                result = json.loads(output.getvalue())
                self.assertEqual(result["status"], "passed")
                self.assertEqual(result["frames"], 1)
                self.assertIs(result["isp_fps_locked"], None if synthetic else True)
                self.assertTrue(result["busy_acquired"])
                self.assertTrue(result["busy_released"])
                self.assertFalse(self.busy.exists())

    def test_timeout_retains_checkpoint_kills_stuck_process_and_releases_marker(self):
        parent = Socket(b"S\x0e", wait=True)
        process = Mock(wait=Mock(side_effect=(subprocess.TimeoutExpired("worker", 3.5), -9)))
        with (patch.object(avc_worker.sys, "platform", "linux"),
              patch.object(avc_worker.socket, "socketpair", return_value=(parent, Socket())),
              patch.object(avc_worker.subprocess, "Popen", return_value=process),
              patch.object(probe_avc_startup, "_ACQUISITION_SECONDS", .01)):
            result = probe_avc_startup.probe(synthetic=False)
        self.assertEqual(result["camera_error_code"], "response_timeout")
        self.assertEqual(result["camera_error_stage"], "starting encoder")
        self.assertIsNone(result["camera_error_signal"])
        self.assertEqual(result["frames"], 0)
        self.assertIs(result["isp_fps_locked"], True)
        self.assertTrue(result["busy_released"])
        self.assertFalse(self.busy.exists())
        self.assertTrue(parent.closed.is_set())
        process.kill.assert_called_once_with()
        self.assertEqual(process.wait.call_args_list, [call(timeout=3.5), call(timeout=1)])

    def test_existing_busy_marker_prevents_camera_launch(self):
        owner = b"existing-owner"
        self.busy.write_bytes(owner)
        with patch.object(avc_worker, "stream") as stream:
            result = probe_avc_startup.probe(synthetic=False)
        stream.assert_not_called()
        self.assertEqual(self.busy.read_bytes(), owner)
        self.assertEqual(result["camera_error_code"], "device_busy")
        self.assertFalse(result["busy_acquired"])
        self.assertIsNone(result["busy_released"])

    def test_report_only_allows_known_diagnostics(self):
        failure = AVCWorkerError(_PRIVATE, code=_PRIVATE, kind=_PRIVATE, step=_PRIVATE, line=70000)
        with patch.object(avc_worker, "stream", side_effect=failure):
            result = probe_avc_startup.probe(synthetic=False)
        self.assertNotIn(_PRIVATE, json.dumps(result))
        self.assertEqual(result["camera_error_code"], "avc_error")
        self.assertIsNone(result["camera_error_stage"])
        self.assertIsNone(result["camera_error_line"])
        self.assertTrue(result["busy_released"])


if __name__ == "__main__":
    unittest.main()
