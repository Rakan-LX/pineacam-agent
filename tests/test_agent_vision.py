"""Exercise the shared AVC and Agent paths with synthetic packets and a local model."""

from base64 import b64decode
from contextlib import ExitStack, contextmanager
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread, enumerate as live_threads
from time import monotonic, sleep
import unittest
from unittest.mock import MagicMock, Mock, patch

from core.models import MAPClient
from core.permissions import OwnerBinding, OwnerMessage
from core.station import Station
from core.storage import Store
from core.vision import stream_with_agent
from native.camera.agent import AgentCamera
from native.camera.thumbnail import mean_difference
from native.video import avc_worker
from native.video.maix_avc import JpegFrame, JpegUnavailable
from tests.test_avc_jpeg_worker import Datagram
from tests.test_avc_prefetch import PullSocket, access_unit


OWNER = OwnerBinding("fixture-owner", "fixture-private-chat")
TASK = "fixture-observe"
GOAL = "今天送来的资料请放在玄关凳子上。"
SIZE = (640, 360)


def jpeg(gray, size=SIZE):
    from PIL import Image

    with Image.new("L", size, gray) as image, BytesIO() as output:
        image.save(output, format="JPEG")
        return output.getvalue()


def owner(message_id, sender=OWNER.sender_id):
    return OwnerMessage(message_id, sender, OWNER.chat_id, "p2p", GOAL)


def model_response(presence):
    result = {"choices": [{"message": {"content": json.dumps({"presence": presence})}}]}
    return 200, json.dumps(result).encode()


def model_error(station):
    state = station.runtime.get_state(TASK) or {}
    return (state.get("model_error") or {}).get("type")


class StationWorkerLifecycleTest(unittest.TestCase):
    def test_agent_starts_only_configured_workers_and_station_joins_them(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        store = self.enterContext(Store(directory / "station.sqlite3"))
        camera = AgentCamera()
        self.addCleanup(camera.close)
        required = ("station-control", "station-events", "station-actions")
        cases = (
            ("agent", camera, None, required),
            ("agent_with_sender", camera, Mock(return_value=Mock()), (*required, "station-outbox")),
            ("legacy_rgb", None, None, (*required, "station-outbox", "station-media")),
        )
        for mode, agent_camera, sender, expected in cases:
            with self.subTest(mode=mode):
                existing = set(live_threads())

                def started_workers():
                    return {worker for worker in live_threads()
                            if worker not in existing and worker.name.startswith("station-")}

                with Station(store, OWNER, decide=Mock(), hardware=False,
                             agent_camera=agent_camera, sender_factory=sender) as station:
                    workers = started_workers()
                    self.assertCountEqual([worker.name for worker in workers], expected)
                    station.pause()
                    station.start()
                    self.assertEqual(started_workers(), workers)
                self.assertFalse(started_workers())
                self.assertTrue(all(not worker.is_alive() for worker in workers))


class Clock:
    milliseconds = 100_000

    def __call__(self):
        return self.milliseconds / 1000

    def advance(self, seconds=.25):
        self.milliseconds += round(seconds * 1000)
        return self()


@unittest.skipUnless(find_spec("PIL"), "Pillow is needed for synthetic JPEGs")
class AgentFeedTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.feed = AgentCamera(clock=self.clock)
        self.addCleanup(self.feed.close)
        self.dark, self.light = jpeg(20), jpeg(211)

    def frame(self, number, data, at=None):
        return JpegFrame(self.clock() if at is None else at, number, *SIZE, data)

    def test_replaces_the_slot_and_preserves_jpeg_and_grayscale(self):
        with self.feed.subscription() as receive:
            receive(self.frame(1, self.dark))
            self.assertIsNone(self.feed.latest())
            self.feed.start()
            receive(self.frame(2, self.dark, self.clock.advance()))
            first = self.feed.latest()
            self.assertIs(first.jpeg(), self.dark)
            for number in range(3, 32):
                receive(self.frame(number, self.dark, self.clock.advance()))
            receive(self.frame(32, self.light, self.clock.advance()))
            newest = self.feed.latest()
            self.assertGreater(newest.seq, first.seq)
            self.assertEqual(newest.at, self.clock())
            self.assertIs(newest.jpeg(), self.light)
            self.assertEqual(newest.thumbnail(), b"\xd3" * (64 * 36))
            self.assertEqual(mean_difference(first.thumbnail(), newest.thumbnail()), 191)
            self.assertEqual(mean_difference(newest.thumbnail(), newest.thumbnail()), 0)
            self.assertIs(self.feed.latest(), newest)
        self.assertIsNone(self.feed.latest())

    def test_pause_terminal_failure_and_subscription_replacement_invalidate_old_input(self):
        self.feed.start()
        with self.feed.subscription() as previous:
            captured_at = self.clock.advance()
            previous(self.frame(1, self.dark))
            sequence = self.feed.latest().seq
            self.feed.pause()
            self.assertFalse(self.feed.running)
            previous(self.frame(2, self.dark))
            self.assertIsNone(self.feed.latest())
            self.clock.advance()
            self.feed.start()
            previous(self.frame(3, self.dark, captured_at))
            self.assertIsNone(self.feed.latest())
            previous(self.frame(4, self.light, self.clock.advance()))
            self.assertGreater(self.feed.latest().seq, sequence)
            previous(JpegUnavailable("jpeg_encode_failed"))
            self.assertEqual(self.feed.error, "jpeg_encode_failed")
            self.assertIsNone(self.feed.latest())
            previous(self.frame(5, self.dark, self.clock.advance()))
            self.assertIsNone(self.feed.latest())
        with self.feed.subscription() as current:
            self.assertIsNone(self.feed.error)
            current(self.frame(1, self.light, self.clock.advance()))
            newest = self.feed.latest()
            previous(self.frame(6, self.dark, self.clock.advance()))
            previous(JpegUnavailable("jpeg_capture_failed"))
            self.assertIs(self.feed.latest(), newest)
            self.assertIsNone(self.feed.error)

    def test_rejects_a_second_subscription_and_bad_time_or_dimensions(self):
        self.feed.start()
        with self.feed.subscription() as receive:
            with self.assertRaises(RuntimeError), self.feed.subscription():
                self.fail("second AVC subscription was accepted")
            received_at = self.clock.advance()
            receive(self.frame(1, self.dark))
            original = self.feed.latest()
            receive(self.frame(2, self.light, received_at))
            receive(self.frame(3, self.light, received_at - .1))
            receive(self.frame(50, self.light, self.clock() + 10))
            self.assertIs(self.feed.latest(), original)
            self.clock.advance()
            receive(self.frame(4, jpeg(90, (320, 180))))
            self.assertEqual(self.feed.error, "jpeg_invalid_frame")
            self.assertIs(self.feed.latest(), original)
            self.clock.advance()
            receive(self.frame(5, self.light))
            self.assertIsNone(self.feed.error)
            self.assertIs(self.feed.latest().jpeg(), self.light)


@unittest.skipUnless(find_spec("PIL"), "Pillow is needed for synthetic JPEGs")
class AgentStationTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.clock = Clock()
        self.store = self.enterContext(Store(
            self.directory / "station.sqlite3", clock=lambda: 1_800_000_000 + self.clock(),
        ))
        self.feed = AgentCamera(clock=self.clock)
        self.addCleanup(self.feed.close)
        self.legacy_camera = self.enterContext(patch(
            "core.station.Camera", side_effect=AssertionError("second camera opened"),
        ))
        self.boundary, self.first, self.intermediate, self.newest = (jpeg(gray) for gray in (2, 20, 95, 211))

    def wait_for(self, predicate):
        deadline = monotonic() + 2
        while monotonic() < deadline:
            if predicate():
                return
            sleep(.005)
        self.fail("shared camera did not reach the expected state")

    def grant(self, station, message_id, *, sender=OWNER.sender_id, capabilities=("observe",)):
        return station.authorize(owner(message_id, sender), TASK, capabilities=capabilities,
                                 expires_at=self.store.clock() + 45)

    def station(self, transport):
        station = Station(
            self.store, OWNER, model_client=MAPClient(transport=transport, timeout=8, min_interval=0),
            agent_camera=self.feed, hardware=False, clock=self.clock, sample_interval=.02, idle_review=.1,
        )
        self.addCleanup(station.close)
        station.start()
        return station

    def confirm_boundary(self, station, send):
        """Give the event pump two passes with the same boundary image available."""
        sampled = Event()
        sample = station._sample
        passes = 0

        def observe(capture):
            nonlocal passes
            frame = self.feed.latest()
            sample(capture)
            if frame is not None and frame.jpeg() == self.boundary:
                passes += 1
                if passes >= 2:
                    sampled.set()

        with patch.object(station, "_sample", observe):
            send()
            self.assertTrue(sampled.wait(2), "only the second fresh frame may start inference")

    def test_legacy_recording_and_agent_camera_are_mutually_exclusive(self):
        with self.assertRaises(ValueError):
            Station(self.store, OWNER, decide=Mock(), agent_camera=self.feed,
                    media_root=self.directory / "media")
        self.legacy_camera.assert_not_called()

    def test_slow_model_skips_intermediate_frames_without_stalling_avc(self):
        self.run_avc("slow")

    def test_failed_model_recovers_without_stalling_avc(self):
        self.run_avc("failure")

    def test_pause_discards_the_inflight_model_result_without_stopping_avc(self):
        self.run_avc("pause")

    def test_revocation_discards_the_inflight_model_result_without_stopping_avc(self):
        self.run_avc("revoke")

    def test_aged_observation_cannot_open_a_visit_after_the_model_returns(self):
        self.run_avc("aged")

    def test_station_replacement_consumes_fresh_frames_on_the_same_avc_session(self):
        self.run_avc("replace")

    def test_pause_before_transport_discards_resolved_jpeg(self):
        self.block_transport_then_cancel("pause")

    def test_revocation_before_transport_discards_resolved_jpeg(self):
        self.block_transport_then_cancel("revoke")

    def test_source_shutdown_before_transport_discards_resolved_jpeg(self):
        self.block_transport_then_cancel("source")

    def block_transport_then_cancel(self, reason):
        entered, release = Event(), Event()
        transport = Mock(return_value=model_response("present"))
        station = self.station(transport)
        self.assertIsNotNone(self.grant(station, "observe"))
        model_threads = []

        def start_thread(*args, **options):
            if options.get("name") != "map-request":
                return Thread(*args, **options)
            request = options["target"]

            def gated_request():
                entered.set()
                if release.wait(4):
                    request()

            worker = Thread(*args, **{**options, "target": gated_request})
            model_threads.append(worker)
            return worker

        with ExitStack() as source, patch("core.models.threading.Thread", side_effect=start_thread):
            receive = source.enter_context(self.feed.subscription())

            def send(number, data):
                receive(JpegFrame(self.clock.advance(), number, *SIZE, data))

            try:
                self.confirm_boundary(station, lambda: send(1, self.boundary))
                send(2, self.first)
                self.assertTrue(entered.wait(2), "model request never reached its transport thread")
                if reason == "pause":
                    station.pause()
                if reason == "revoke":
                    self.assertTrue(station.revoke(owner("revoke"), TASK))
                if reason == "source":
                    source.close()
                self.assertIsNone(self.feed.latest())
            finally:
                release.set()
                for model_thread in model_threads:
                    model_thread.join(2)
            self.assertEqual(len(model_threads), 1)
            self.assertFalse(model_threads[0].is_alive())
            transport.assert_not_called()

    def run_avc(self, scenario):
        release_first = Event()
        model_calls = Queue()
        first_entered = Event()
        stop = Event()
        received = []
        requests = []
        datagrams = Datagram()
        avc = PullSocket([access_unit(number) for number in range(1, 26)])
        sender = MagicMock()
        sender.__enter__.return_value = sender
        sender.fileno.return_value = 41

        def model(*_, body, **_options):
            payload = json.loads(body)["messages"][1]["content"]
            model_calls.put(payload)
            presence = "uncertain"
            if not first_entered.is_set():
                first_entered.set()
                if not release_first.wait(8):
                    raise TimeoutError("fixture gate was not released")
                if scenario == "failure":
                    raise OSError("offline fixture model failure")
                if scenario in ("pause", "revoke", "aged", "replace"):
                    presence = "present"
            return model_response(presence)

        station = self.station(model)
        self.addCleanup(release_first.set)
        self.assertIsNone(self.grant(station, "foreign", sender="fixture-other"))
        self.assertIsNotNone(self.grant(station, "notify", capabilities=("notify",)))
        self.assertFalse(self.feed.running)

        def send(number, data, *, at=None):
            when = self.clock() if at is None else at
            header = avc_worker._JPEG.pack(round(when * 1_000_000_000), number, *SIZE)
            datagrams.packets.put(b"J" + header + data)

        def assert_model_frame(expected):
            parts = model_calls.get(timeout=2)
            metadata = json.loads(parts[0]["text"])
            self.assertEqual(metadata["task"]["original_text"], GOAL)
            roles = json.loads(parts[-2]["text"])["frame_roles"]
            self.assertEqual(roles["current"], metadata["frames"]["current"])
            prefix, encoded = parts[-1]["image_url"]["url"].split(",", 1)
            self.assertEqual(prefix, "data:image/jpeg;base64")
            self.assertEqual(b64decode(encoded), expected)
            return metadata["frames"]["current"]

        @contextmanager
        def child(mode, *args, extra_fds=()):
            requests.append((mode, args, extra_fds))
            with avc:
                yield avc

        first_ref = None

        def publish(unit):
            nonlocal first_ref, station
            received.append(unit.encoded)
            if unit.encoded == 1:
                self.assertEqual(avc.commands, [b"N", b"N"])
                send(1, self.first)
                self.assertIsNone(self.feed.latest())
                self.clock.advance()
                self.assertIsNotNone(self.grant(station, "observe"))
                self.assertTrue(self.feed.running)
                self.confirm_boundary(station, lambda: send(2, self.boundary, at=self.clock.advance()))
                self.assertTrue(model_calls.empty())
                send(3, self.first, at=self.clock.advance())
                first_ref = assert_model_frame(self.first)
                self.assertTrue(first_entered.wait(2))
            if unit.encoded == 2:
                self.clock.advance()
                for number in range(4, 50):
                    send(number, self.intermediate, at=self.clock.advance(.001))
                send(50, self.newest, at=self.clock.advance(.001))
                self.wait_for(lambda: self.feed.latest() is not None
                              and self.feed.latest().jpeg() == self.newest)
            if unit.encoded == 20:
                self.assertEqual(received, list(range(1, 21)))
                self.assertFalse(release_first.is_set())
                self.assertTrue(model_calls.empty())
                if scenario in ("pause", "revoke", "replace"):
                    previous_at = self.clock()
                    if scenario == "pause":
                        station.pause()
                    if scenario == "revoke":
                        self.assertTrue(station.revoke(owner("revoke"), TASK))
                    if scenario == "replace":
                        closing = Thread(target=station.close, daemon=True)
                        closing.start()
                        try:
                            self.wait_for(lambda: not self.feed.running)
                        finally:
                            release_first.set()
                            closing.join(2)
                        self.assertFalse(closing.is_alive())
                    self.assertFalse(self.feed.running)
                    self.assertIsNone(self.feed.latest())
                    self.clock.advance()
                    if scenario == "pause":
                        station.start()
                    if scenario == "revoke":
                        self.assertIsNotNone(self.grant(station, "restore"))
                    if scenario == "replace":
                        station = self.station(model)
                        station.watch(TASK)
                    self.assertTrue(self.feed.running)
                    send(51, self.intermediate, at=previous_at)
                    # The first request must leave the Station event pump before it can sample.
                    release_first.set()
                    self.confirm_boundary(station, lambda: send(52, self.boundary, at=self.clock.advance()))
                    self.assertTrue(model_calls.empty())
                    send(53, self.newest, at=self.clock.advance())
                if scenario == "aged":
                    self.clock.advance(6)
                    send(51, self.newest)
                release_first.set()
                if scenario == "failure":
                    self.wait_for(lambda: model_error(station) == "MAPError")
                    self.clock.advance()
                self.assertNotEqual(assert_model_frame(self.newest), first_ref)
                open_session.assert_not_called()
            if unit.encoded == 21:
                datagrams.packets.put(b"!E")
                self.wait_for(lambda: self.feed.error == "jpeg_encode_failed")
                self.assertIsNone(self.feed.latest())
            if unit.encoded == 24:
                stop.set()

        with (
            patch.object(avc_worker.socket, "socketpair", return_value=(datagrams, sender)),
            patch.object(avc_worker, "_worker", child),
            patch.object(station.runtime, "open_session", wraps=station.runtime.open_session) as open_session,
        ):
            stream_with_agent(stop, publish, agent_camera=self.feed)
        self.assertEqual(received, list(range(1, 25)))
        self.assertEqual(requests, [("encode_jpeg", (1920, 1080, 30, 4_000_000, 30, 0, 41), (41,))])
        self.assertEqual(avc.commands, [b"N"] * 25)
        self.assertTrue(avc.closed.is_set())
        self.assertTrue(model_calls.empty())
        self.legacy_camera.assert_not_called()


if __name__ == "__main__":
    unittest.main()
