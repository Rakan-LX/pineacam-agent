"""Exercise the optional JPEG relay without camera or codec hardware."""

from contextlib import nullcontext
from queue import Empty, Queue
from threading import Event
import unittest
from unittest.mock import MagicMock, Mock, patch

from native.video import avc_worker
from native.video.maix_avc import JPEG_UNAVAILABLE_CODES, AVCWorkerError, JpegFrame, JpegUnavailable


class Datagram:
    def __init__(self):
        self.packets = Queue()
        self.timeout = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def settimeout(self, seconds):
        self.timeout = seconds

    def recv(self, size):
        try:
            return self.packets.get(timeout=self.timeout)[:size]
        except Empty:
            raise TimeoutError from None


def packet(number, *, width=640, height=360):
    at_nanoseconds = 50_000_000_000 + number
    return b"J" + avc_worker._JPEG.pack(at_nanoseconds, number, width, height) + b"\xff\xd8\xff\xd9"


class JpegRelayTest(unittest.TestCase):
    def test_slow_callback_delivers_only_the_latest_pending_frame(self):
        transport = Datagram()
        delivered = Queue()
        entered = Event()
        resume = Event()
        self.addCleanup(resume.set)

        def callback(frame):
            if frame.number == 1:
                entered.set()
                resume.wait(2)
            delivered.put(frame)

        with avc_worker._JpegRelay(transport, callback, 1) as relay:
            transport.packets.put(packet(1))
            self.assertTrue(entered.wait(1))
            for number in range(2, 31):
                transport.packets.put(packet(number))
            with relay.condition:
                self.assertTrue(relay.condition.wait_for(
                    lambda: isinstance(relay.pending, JpegFrame) and relay.pending.number == 30,
                    timeout=1,
                ))
            resume.set()
            self.assertEqual(delivered.get(timeout=1).number, 1)
            latest = delivered.get(timeout=1)
            self.assertEqual((latest.number, latest.width, latest.height), (30, 640, 360))
            self.assertAlmostEqual(latest.at, 50.000000030, places=9)
            self.assertTrue(delivered.empty())

    def test_native_failure_categories_are_redacted_and_terminal(self):
        cases = (
            (b"!P\x00\x42", "jpeg_ivps_config_failed", 66),
            (b"!C", "jpeg_encoder_unavailable", None),
            (b"!I", "jpeg_capture_failed", None),
            (b"!F", "jpeg_invalid_frame", None),
            (b"!E", "jpeg_encode_failed", None),
            (b"!G", "jpeg_get_stream_failed", None),
            (b"!D", "jpeg_invalid_stream", None),
            (b"!private", "jpeg_invalid_response", None),
            (packet(1, width=1280), "jpeg_invalid_response", None),
        )
        for payload, code, line in cases:
            with self.subTest(code=code):
                transport = Datagram()
                delivered = Queue()
                with avc_worker._JpegRelay(transport, delivered.put, 1) as relay:
                    transport.packets.put(payload)
                    self.assertEqual(delivered.get(timeout=1), JpegUnavailable(code, line))
                    self.assertIn(code, JPEG_UNAVAILABLE_CODES)
                    relay.close("jpeg_worker_exited")
                    self.assertTrue(delivered.empty())

    def test_worker_exit_reaches_jpeg_callback_and_preserves_h264_failure(self):
        transport = Datagram()
        sender = MagicMock()
        sender.fileno.return_value = 99
        delivered = Queue()
        error = AVCWorkerError("worker exited", code="worker_exited")
        with (
            patch.object(avc_worker.socket, "socketpair",
                         return_value=(transport, sender)),
            patch.object(avc_worker, "_worker", return_value=nullcontext(Mock())) as worker,
            patch.object(avc_worker, "_stream_access_units", side_effect=error),
            self.assertRaises(AVCWorkerError) as raised,
        ):
            avc_worker.stream(Event(), Mock(), jpeg_callback=delivered.put)
        self.assertIs(raised.exception, error)
        self.assertEqual(delivered.get(timeout=1), JpegUnavailable("jpeg_worker_exited"))
        worker.assert_called_once_with("encode_jpeg", 1920, 1080, 30, 4_000_000, 30, 0, 99,
                                       extra_fds=(99,))

    def test_requested_worker_stop_does_not_report_failure(self):
        transport = Datagram()
        sender = MagicMock()
        delivered = Queue()
        with (
            patch.object(avc_worker.socket, "socketpair",
                         return_value=(transport, sender)),
            patch.object(avc_worker, "_worker", return_value=nullcontext(Mock())),
            patch.object(avc_worker, "_stream_access_units", side_effect=avc_worker._Stopped),
        ):
            avc_worker.stream(Event(), Mock(), jpeg_callback=delivered.put)
        self.assertTrue(delivered.empty())


if __name__ == "__main__":
    unittest.main()
