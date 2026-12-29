"""Run one supervised 20-second AVC and Agent observation check on the board."""

import argparse
from collections import deque
from contextlib import contextmanager
from heapq import heappush, heapreplace
from importlib.util import find_spec
import os
from pathlib import Path
import signal
import sys
from threading import Event, Lock
from time import monotonic

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.permissions import OwnerBinding, OwnerMessage
from core.station import Station
from core.storage import Store
from core.vision import stream_with_agent
from native.camera.agent import AgentCamera
from native.video.maix_avc import JpegFrame
from tests.live_console import Console, Rejected, Server
from tests.probe_avc import ProbeFailure
from tests.probe_avc_session import _IvpsTiming, jpeg_dimensions


_WINDOW_SECONDS = 20
_STARTUP_SECONDS = 12
_BLOCK_SECONDS = 3
_LATE_SECONDS = .050
_MAX_ANOMALIES = 8
_JPEG_SIZE = (640, 360)
_OWNER = OwnerBinding("probe-owner", "probe-private-chat")
_TASK = "probe-observe"


class _Cadence:
    def __init__(self):
        self.count = self.seq_breaks = self.time_breaks = 0
        self.first = self.previous = self.max_interval = None

    def add(self, at, seq):
        if self.previous is None:
            self.first = at
        else:
            previous_at, previous_seq = self.previous
            seconds = at - previous_at
            self.seq_breaks += seq != previous_seq + 1
            self.time_breaks += seconds <= 0
            self.max_interval = max(self.max_interval or 0, seconds)
        self.previous = at, seq
        self.count += 1

    def report(self):
        span = self.previous[0] - self.first if self.count > 1 else 0
        return {
            "frames": self.count,
            "average_fps": round((self.count - 1) / span, 3) if span > 0 else None,
            "max_interval_ms": round(self.max_interval * 1000, 2) if self.max_interval is not None else None,
            "sequence_discontinuities": self.seq_breaks,
            "nonincreasing_intervals": self.time_breaks,
        }


def _ms(seconds):
    return round(seconds * 1000, 3) if seconds is not None else None


class _FrameAnomalies:
    def __init__(self):
        self.gaps = []
        self.largest_pts = []

    def observe(self, unit, number, now, published, captured, read, hardware, timing):
        previous_at, previous_seq = captured
        capture_gap = unit.capture_at - previous_at
        publish_gap = now - published[0]
        read_at = timing.read_previous
        read_gap = read_at - read if read_at is not None and read is not None else None
        sequence_delta = pts_delta = None
        if hardware is not None and timing.hardware_previous is not None:
            seq, pts = timing.hardware_previous
            sequence_delta = seq - hardware[0]
            if sequence_delta == 1 - 2**64:
                sequence_delta = 1
            pts_delta = pts - hardware[1]

        capture_late = capture_gap > _LATE_SECONDS
        publish_late = publish_gap > _LATE_SECONDS
        read_late = read_gap is not None and read_gap > _LATE_SECONDS
        sequence_break = sequence_delta is not None and sequence_delta != 1
        pts_backwards = pts_delta is not None and pts_delta <= 0
        known = capture_late or publish_late or read_late or sequence_break or pts_backwards
        priority = 2 if sequence_break or pts_backwards else int(capture_late or read_late)
        keep_gap = known and (len(self.gaps) < _MAX_ANOMALIES or priority > self.gaps[0][0])
        largest = pts_delta is not None and pts_delta > 0 and (
            len(self.largest_pts) < _MAX_ANOMALIES or pts_delta > self.largest_pts[0][0])
        if not keep_gap and not largest:
            return
        sample = {
            "capture_at": unit.capture_at,
            "previous_capture_at": previous_at,
            "published_at": now,
            "capture_interval_ms": _ms(capture_gap),
            "publish_interval_ms": _ms(publish_gap),
            "ivps_read_interval_ms": _ms(read_gap),
            "ivps_copy_ms": _ms(unit.copy_done_at - read_at if read_at is not None else None),
            "capture_sequence_delta": unit.captured - previous_seq,
            "encoded_sequence_delta": unit.encoded - published[1],
            "hardware_sequence_delta": sequence_delta,
            "hardware_pts_delta_ticks": pts_delta,
            "reasons": [name for flagged, name in (
                (capture_late, "capture_interval_over_50ms"),
                (publish_late, "publish_interval_over_50ms"),
                (read_late, "ivps_read_interval_over_50ms"),
                (sequence_break, "hardware_sequence_discontinuity"),
                (pts_backwards, "hardware_pts_nonincreasing"),
            ) if flagged],
        }
        if keep_gap:
            candidate = priority, -number, sample
            if len(self.gaps) < _MAX_ANOMALIES:
                heappush(self.gaps, candidate)
            else:
                heapreplace(self.gaps, candidate)
        if largest:
            candidate = pts_delta, number, sample
            if len(self.largest_pts) < _MAX_ANOMALIES:
                heappush(self.largest_pts, candidate)
            else:
                heapreplace(self.largest_pts, candidate)

    def report(self, first_capture, first_publish, median_pts, decisions, wait):
        samples = {-number: (priority, sample, False) for priority, number, sample in self.gaps}
        if median_pts is not None and median_pts > 0:
            for delta, number, sample in self.largest_pts:
                if delta > 1.5 * median_pts:
                    samples[number] = 2, sample, True

        result = []
        selected = sorted(samples, key=lambda number: (-samples[number][0], number))[:_MAX_ANOMALIES]
        for number in sorted(selected):
            _, sample, late_pts = samples[number]
            entry = sample.copy()
            at = entry.pop("capture_at")
            previous = entry.pop("previous_capture_at")
            published = entry.pop("published_at")
            nearest = min((start for start, _ in decisions), key=lambda start: abs(at - start), default=None)
            entry.update(
                capture_elapsed_ms=_ms(at - first_capture),
                publish_elapsed_ms=_ms(published - first_publish),
                nearest_decision_delta_ms=_ms(at - nearest if nearest is not None else None),
                in_decision_parse=any(start <= at <= end for start, end in decisions),
                overlaps_decision_parse=any(start <= at and previous <= end for start, end in decisions),
                in_block_wait=wait is not None and wait[0] <= at <= wait[1],
                overlaps_block_wait=wait is not None and wait[0] <= at and previous <= wait[1],
            )
            if late_pts:
                entry["reasons"] = [*entry["reasons"], "hardware_pts_over_1_5x_median"]
            result.append(entry)
        return result


class _Metrics:
    def __init__(self):
        self.lock = Lock()
        self.avc, self.capture, self.jpeg, self.agent = (_Cadence() for _ in range(4))
        self.ivps = _IvpsTiming()
        self.anomalies = _FrameAnomalies()
        self.decision_parses = deque(maxlen=256)
        self.block_wait = None
        self.publish_max = 0.
        self.avc_snapshot = self._avc_report()
        self.next_avc_snapshot = 0.
        self.jpeg_accepted = self.agent_frames = 0
        self.resolve_errors = self.dimension_errors = 0
        self.jpeg_error = self.jpeg_error_line = None
        self.station_errors = {}
        self.reason = self.finished_at = self.stop_at = None
        self.block = None
        self.motion_thumbnail = find_spec("PIL") is not None

    def _avc_report(self):
        return {**self.avc.report(), "capture": self.capture.report(),
                "publish_max_ms": _ms(self.publish_max) if self.avc.count else None}

    def publish(self, unit, now, started):
        # Only the AVC callback writes these counters and publishes fresh snapshots.
        published, captured = self.avc.previous, self.capture.previous
        read, hardware = self.ivps.read_previous, self.ivps.hardware_previous
        self.avc.add(now, unit.encoded)
        self.capture.add(unit.capture_at, unit.captured)
        self.ivps.observe(unit)
        if captured is not None:
            self.anomalies.observe(unit, self.avc.count, now, published, captured, read, hardware, self.ivps)
        snapshot = None
        if now >= self.next_avc_snapshot:
            self.next_avc_snapshot = now + 1
            snapshot = self._avc_report()
        self.publish_max = max(self.publish_max, monotonic() - started)
        if snapshot is not None:
            snapshot["publish_max_ms"] = _ms(self.publish_max)
            self.avc_snapshot = snapshot

    def receive_jpeg(self, update, accepted, error, line):
        with self.lock:
            if self.finished_at is not None:
                return
            if isinstance(update, JpegFrame) and self.avc.first is not None and update.at >= self.avc.first:
                self.jpeg.add(update.at, update.number)
                self.jpeg_accepted += accepted
            if error is not None:
                self.jpeg_error, self.jpeg_error_line = error, line

    def resolve_error(self, *, dimensions=False):
        with self.lock:
            if dimensions:
                self.dimension_errors += 1
            else:
                self.resolve_errors += 1

    def observe(self, seq, latest, now):
        with self.lock:
            if self.avc.first is None:
                return False
            self.agent_frames += 1
            if seq is not None:
                self.agent.add(now, seq)
            if self.agent_frames == 1:
                return False
            if self.block is None:
                self.block = {
                    "started_at": now,
                    "before_avc": self.avc.count,
                    "before_jpeg": self.jpeg.count,
                    "before_accepted": self.jpeg_accepted,
                    "before_agent_sequence": seq,
                }
                return True
            if "seconds" in self.block and "recovered_latest" not in self.block:
                before = self.block["before_agent_sequence"]
                self.block.update(
                    recovered_latest=seq is not None and seq == latest,
                    recovered_sequence=seq,
                    latest_sequence_at_recovery=latest,
                    skipped_frames=max(0, seq - before - 1)
                    if seq is not None and before is not None else None,
                )
            return False

    def unblock(self, *, cancelled, latest, now):
        with self.lock:
            self.block.update(
                seconds=round(now - self.block["started_at"], 3),
                cancelled=cancelled,
                avc_frames=self.avc.count - self.block["before_avc"],
                jpeg_frames=self.jpeg.count - self.block["before_jpeg"],
                accepted_jpeg_frames=self.jpeg_accepted - self.block["before_accepted"],
                latest_sequence_at_unblock=latest,
            )

    def deadline_reason(self, started, now):
        first = self.avc.first
        if first is None:
            return "first_frame_timeout" if now >= started + _STARTUP_SECONDS else None
        return "window_complete" if now >= first + _WINDOW_SECONDS else None

    def request_stop(self, reason):
        with self.lock:
            if self.reason is None:
                self.reason = reason
                self.stop_at = monotonic()

    def finish(self, reason, ended, station_errors):
        # The AVC stream and Station workers have now both finished.
        timing = self.ivps.summarize(self.avc.count)
        anomalies = self.anomalies.report(self.capture.first, self.avc.first,
                                          timing["hardware_pts_median_interval_ticks"],
                                          self.decision_parses, self.block_wait)
        avc_snapshot = {**self._avc_report(), **timing, "anomalies": anomalies}
        with self.lock:
            self.finished_at = monotonic()
            self.reason = self.reason or reason
            self.stop_at = self.stop_at or ended
            self.station_errors = station_errors
            self.avc_snapshot = avc_snapshot

    def report(self):
        with self.lock:
            avc = self.avc_snapshot
            jpeg = self.jpeg.report()
            jpeg.update(width=_JPEG_SIZE[0], height=_JPEG_SIZE[1], accepted_frames=self.jpeg_accepted,
                        error=self.jpeg_error, error_line=self.jpeg_error_line)
            block = {key: value for key, value in (self.block or {}).items()
                     if not key.startswith(("before_", "started_"))}
            if self.block is not None and not block:
                block["running"] = True
            agent = self.agent.report()
            agent.update(frames=self.agent_frames, sequence_samples=self.agent.count,
                         resolve_errors=self.resolve_errors, dimension_errors=self.dimension_errors,
                         worker_errors=self.station_errors.copy(), motion_thumbnail=self.motion_thumbnail)
            return {
                "window_seconds": _WINDOW_SECONDS,
                "elapsed_seconds": (round((self.stop_at or monotonic()) - self.avc.first, 3)
                                    if self.avc.first is not None else None),
                "stop_reason": self.reason,
                "finished": self.finished_at is not None,
                "avc": avc,
                "jpeg": jpeg,
                "agent": agent,
                "blocked_decision": block or None,
            }


class _ProbeCamera(AgentCamera):
    def __init__(self, metrics, stop):
        super().__init__()
        self.metrics, self.stop = metrics, stop

    @contextmanager
    def subscription(self):
        with super().subscription() as deliver:
            def receive(update):
                if self.stop.is_set():
                    return
                previous = self.latest()
                deliver(update)
                current = self.latest()
                accepted = current is not None and current is not previous
                self.metrics.receive_jpeg(update, accepted, self.error, self.error_line)

            yield receive


class ProbeConsole(Console):
    def __init__(self):
        super().__init__(True, avc=True)
        self.metrics = _Metrics()
        self.started_at = None

    def snapshot(self, *, heartbeat=False):
        status = super().snapshot(heartbeat=heartbeat)
        return {**status, "audio_available": False, "agent_probe": True,
                "agent_metrics": self.metrics.report()}

    def _start_job(self, action):
        if action != "start":
            raise Rejected(409, "视觉验收不使用音频设备。")
        if self.started_at is not None:
            raise Rejected(409, "本验收进程只能启动一次。")
        started = monotonic()
        super()._start_job(action)
        self.started_at = started

    def act(self, action):
        if action == "stop":
            raise Rejected(409, "视觉验收不使用音频设备。")
        return super().act(action)

    def _expire(self):
        super()._expire()
        if self.camera_job is None or self.camera_job.stop.is_set() or self.started_at is None:
            return
        reason = self.metrics.deadline_reason(self.started_at, monotonic())
        if reason is not None:
            self.metrics.request_stop(reason)
            self._pause()
            self.warning = ("20 秒视觉验收窗口已结束。" if reason == "window_complete"
                            else "等待首帧超时，采集已暂停。")

    def _avc_frames(self, stop):
        feed = _ProbeCamera(self.metrics, stop)
        station = None
        window_end = None
        limit_reached_at = None
        ended = None
        station_errors = {}

        def publish(unit):
            nonlocal window_end, limit_reached_at
            started = monotonic()
            if window_end is not None and started >= window_end:
                limit_reached_at = started
                stop.set()
                return
            previous = self.frame_id
            self._publish_avc(stop, unit)
            if self.frame_id != previous:
                published = monotonic()
                self.metrics.publish(unit, published, started)
                if window_end is None:
                    window_end = published + _WINDOW_SECONDS

        def decide(request):
            if request["event"]["kind"] == "observation" and not stop.is_set():
                self._check_observation(station, feed, stop, request)
            return {"presence": "uncertain"}

        try:
            with Store(":memory:") as store:
                with Station(store, _OWNER, hardware=False, agent_camera=feed, decide=decide,
                             sample_interval=.1, idle_review=.5,
                             motion_threshold=5.0 if self.metrics.motion_thumbnail else None) as station:
                    owner = OwnerMessage("probe-grant", _OWNER.sender_id, _OWNER.chat_id,
                                         "p2p", "视觉验收合成任务")
                    if station.authorize(owner, _TASK, capabilities=("observe",),
                                         expires_at=store.clock() + _STARTUP_SECONDS + _WINDOW_SECONDS + 5) is None:
                        raise RuntimeError("probe authorization failed")
                    try:
                        stream_with_agent(stop, publish, agent_camera=feed, width=self.width,
                                          height=self.height, fps=self.fps, bitrate=self.bitrate,
                                          gop=self.fps, startup_timeout=_STARTUP_SECONDS)
                        if not stop.is_set():
                            raise RuntimeError("AVC worker stopped")
                    finally:
                        ended = monotonic()
                        station_errors = station.status()["worker_errors"]
        finally:
            feed.close()
            reason = "paused" if stop.is_set() else "stream_error"
            if limit_reached_at is not None:
                reason = "window_complete"
            self.metrics.finish(reason, limit_reached_at or ended or monotonic(), station_errors)

    def _check_observation(self, station, feed, stop, request):
        started = monotonic()
        try:
            observation = self._resolve_observation(station, feed, stop, request)
        finally:
            self.metrics.decision_parses.append((started, monotonic()))
        if observation is not None and self.metrics.observe(*observation, monotonic()):
            wait_started = monotonic()
            interrupted = stop.wait(_BLOCK_SECONDS)
            wait_ended = monotonic()
            self.metrics.block_wait = wait_started, wait_ended
            latest = feed.latest()
            self.metrics.unblock(cancelled=interrupted, latest=latest.seq if latest is not None else None,
                                 now=wait_ended)

    def _resolve_observation(self, station, feed, stop, request):
        latest = feed.latest()
        data = station.resolve_frame(request, "current", request["event"].get("frame_ref"))
        if data is None:
            if not stop.is_set():
                self.metrics.resolve_error()
            return
        try:
            valid = jpeg_dimensions(data) == _JPEG_SIZE
        except ProbeFailure:
            valid = False
        if not valid:
            self.metrics.resolve_error(dimensions=True)
            return
        current = feed.latest()
        # The references identify the resolved frame without a JPEG copy or digest.
        observed = next((frame.seq for frame in (current, latest)
                         if frame is not None and frame.jpeg() is data), None)
        latest_seq = current.seq if current is not None else None
        return observed, latest_seq


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hardware", action="store_true", required=True)
    parser.add_argument("--port", type=int, default=18763)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port must be 1–65535")
    if sys.platform != "linux":
        parser.error("hardware requires the Linux board")

    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.environ.clear()
    os.environ.update(PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", LANG="C.UTF-8")
    down = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: down.set())

    console = ProbeConsole()
    try:
        with Server(args.port, console) as server:
            while not console.maintain(shutdown=down.is_set()):
                server.handle_request()
    except OSError:
        print("Failed to open the loopback Agent probe.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
