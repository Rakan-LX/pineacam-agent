"""Verify one-request AVC prefetch against a scripted child transport."""

from collections import deque
from contextlib import contextmanager
from io import BytesIO
from queue import Queue
import struct
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from native.video import avc_worker
from native.video.maix_avc import AVCWorkerError


def access_unit(sequence, *, timing=False):
    payload = b"\x00\x00\x01\x65" + bytes((sequence,))
    capture = 20 + sequence / 30
    before = b"T" + struct.pack("!ddQQ", capture - .003, capture - .001, sequence, sequence * 33333)
    return (before if timing else b"") + b"A" + struct.pack(
        "!Idd?QQddI", len(payload), capture + .004, capture, True, sequence, sequence, .004, 30., 30,
    ) + payload


class PullSocket:
    """Expose one scripted response per N and fail if its predecessor was unread."""

    def __init__(self, replies):
        self.replies = deque(replies)
        self.active = BytesIO()
        self.commands = []
        self.closed = Event()
        self.received = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def settimeout(self, timeout):
        pass

    def fileno(self):
        return 91

    def close(self):
        self.closed.set()

    def sendall(self, data):
        if data != b"N" or self.active.read(1):
            raise AssertionError("only one response can be in flight")
        self.commands.append(data)
        self.received = 0
        reply = self.replies.popleft() if self.replies else b""
        error = None
        if isinstance(reply, tuple):
            reply, error = reply
        self.active = BytesIO(reply)
        if error is not None:
            raise error

    def recv(self, size):
        packet = self.active.read(min(size, 5))
        self.received += len(packet)
        return packet

    def recv_into(self, target):
        # Exercise exact-length parsing without assuming one recv per field.
        count = self.active.readinto(target[:min(len(target), 5)])
        self.received += count
        return count


class PrefetchTest(unittest.TestCase):
    def simulated_worker(self, receiver):
        @contextmanager
        def worker(mode, *args):
            self.assertEqual((mode, args), ("encode", (1920, 1080, 30, 4_000_000, 30, 0)))
            with receiver:
                yield receiver

        return patch.object(avc_worker, "_worker", worker)

    def test_default_stop_on_first_frame_never_requests_another(self):
        parent = PullSocket([access_unit(1), access_unit(2)])
        stop = Event()
        delivered = []

        def publish(unit):
            delivered.append(unit.encoded)
            stop.set()

        with self.simulated_worker(parent):
            avc_worker.stream(stop, publish)
        self.assertEqual(delivered, [1])
        self.assertEqual(parent.commands, [b"N"])
        self.assertTrue(parent.closed.is_set())

    def test_slow_publish_keeps_one_request_in_flight_and_preserves_unit_order(self):
        responses = [access_unit(index, timing=index != 2) for index in range(1, 5)]
        for prefetch in (False, True):
            with self.subTest(prefetch=prefetch):
                parent = PullSocket(responses)
                stop, started, resume = Event(), Event(), Event()
                delivered = []
                failures = Queue()

                def publish(unit):
                    delivered.append((unit.encoded, unit.data[-1], unit.hardware_sequence))
                    if unit.encoded == 1:
                        started.set()
                        if not resume.wait(2):
                            raise AssertionError("publish gate was not released")
                    if unit.encoded == 3:
                        stop.set()

                def run():
                    try:
                        avc_worker.stream(stop, publish, prefetch=prefetch)
                    except Exception as error:
                        failures.put(error)

                with self.simulated_worker(parent):
                    thread = Thread(target=run)
                    thread.start()
                    try:
                        self.assertTrue(started.wait(2))
                        self.assertEqual(parent.commands, [b"N"] * (2 if prefetch else 1))
                        if prefetch:
                            self.assertEqual(parent.received, 0, "the second response is not read during publish")
                    finally:
                        resume.set()
                        thread.join(3)
                self.assertFalse(thread.is_alive())
                if not failures.empty():
                    raise failures.get_nowait()
                self.assertEqual(delivered, [(1, 1, 1), (2, 2, None), (3, 3, 3)])
                self.assertEqual(parent.commands, [b"N"] * (4 if prefetch else 3))
                self.assertTrue(parent.closed.is_set())

    def test_incomplete_first_unit_is_never_published_or_prefetched(self):
        parent = PullSocket([access_unit(1)[:-1], access_unit(2)])
        publish = Mock()
        with self.simulated_worker(parent), self.assertRaises(AVCWorkerError) as failed:
            avc_worker.stream(Event(), publish, prefetch=True)
        self.assertEqual(failed.exception.code, "worker_exited")
        publish.assert_not_called()
        self.assertEqual(parent.commands, [b"N"])
        self.assertTrue(parent.closed.is_set())

    def test_prefetch_send_error_preserves_last_complete_unit_and_native_failure(self):
        parent = PullSocket([
            access_unit(1),
            (b"S\x09!E\x06\x09\x01\x02", BrokenPipeError("fixture worker write failed")),
        ])
        delivered = []
        with self.simulated_worker(parent), self.assertRaises(AVCWorkerError) as failed:
            avc_worker.stream(Event(), delivered.append, prefetch=True)
        self.assertEqual([unit.encoded for unit in delivered], [1])
        self.assertEqual(failed.exception.code, "encode_failed")
        self.assertEqual(failed.exception.step, "reading initial ISP AE parameters")
        self.assertEqual(failed.exception.line, 258)
        self.assertEqual(parent.commands, [b"N", b"N"])
        self.assertTrue(parent.closed.is_set())

    def test_publish_exception_closes_prefetched_child_and_reaps_once(self):
        parent = PullSocket([access_unit(1), access_unit(2)])
        child = PullSocket([])
        process = Mock(wait=Mock(return_value=0))
        fail = RuntimeError("scripted publish error")
        publish = Mock(side_effect=fail)
        with (
            patch.object(avc_worker.sys, "platform", "linux"),
            patch.object(avc_worker.socket, "socketpair", return_value=(parent, child)),
            patch.object(avc_worker.subprocess, "Popen", return_value=process),
            self.assertRaises(RuntimeError) as caught,
        ):
            avc_worker.stream(Event(), publish, prefetch=True)
        self.assertIs(caught.exception, fail)
        self.assertEqual(parent.commands, [b"N", b"N"])
        self.assertEqual(parent.received, 0)
        self.assertTrue(parent.closed.is_set())
        self.assertTrue(child.closed.is_set())
        self.assertEqual(publish.call_count, 1)
        process.wait.assert_called_once_with(timeout=3.5)
        process.kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
