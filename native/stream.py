"""Bounded capture subscriptions and an independent recorder input."""

from collections import deque
import math
import threading
import time

from native.busy import BUSY_PATH, BusyLease


class Subscription:
    def __init__(self, run, interval, jpeg, capacity):
        self._run = run
        self._interval = interval
        self._jpeg = jpeg
        self._seq = run.seq
        self._pending = deque(maxlen=capacity) if capacity > 1 else None
        self.dropped = 0
        self._due = -math.inf
        self._closed = False

    def _offer(self, frame):
        if self._pending is not None and frame.at >= self._due:
            self.dropped += int(len(self._pending) == self._pending.maxlen)
            self._pending.append(frame)
            self._due = frame.at + self._interval

    def _ready(self):
        if self._pending is not None:
            return self._closed or self._run.stop.is_set() or bool(self._pending)
        frame = self._run.latest
        return self._closed or self._run.stop.is_set() or (
            frame is not None and frame.seq > self._seq and frame.at >= self._due
        )

    def take(self, timeout=None):
        """Read an eligible unread frame, or None on timeout or pause."""
        with self._run.condition:
            ready = self._run.condition.wait_for(self._ready, timeout)
            if not ready or self._closed or self._run.stop.is_set():
                return None
            frame = self._pending.popleft() if self._pending is not None else self._run.latest
            self._seq = frame.seq
            if self._pending is None:
                self._due = frame.at + self._interval
        if self._jpeg:
            frame.jpeg()
        return frame

    def latest(self):
        return self.take(0)

    def close(self):
        with self._run.condition:
            self._closed = True
            if self._pending is not None:
                self._pending.clear()
            self._run.subscribers.discard(self)
            self._run.condition.notify_all()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class _Run:
    def __init__(self, seq, recorder, record_frame, capacity):
        self.seq = seq
        self.latest = None
        self.error = None
        self.record_error = None
        self.record_dropped = 0
        self.subscribers = set()
        self.stop = threading.Event()
        self.condition = threading.Condition()
        self.pending = deque(maxlen=capacity)
        self.worker = None
        self.tap = None
        if recorder is not None:
            self.tap = threading.Thread(
                target=self._record, args=(recorder, record_frame),
                name="door-record-input", daemon=True,
            )

    def publish(self, factory, at, data):
        at = time.monotonic() if at is None else at
        if not math.isfinite(at):
            raise ValueError("frame time must be finite")
        with self.condition:
            if self.stop.is_set():
                return None
            if self.latest is not None and at <= self.latest.at:
                raise ValueError("frame times must increase")
            self.seq += 1
            frame = factory(self.seq, at, data)
            self.latest = frame
            for subscriber in self.subscribers:
                subscriber._offer(frame)
            if self.tap is not None and self.record_error is None:
                self.record_dropped += int(len(self.pending) == self.pending.maxlen)
                self.pending.append(frame)
            self.condition.notify_all()
            return frame

    def _record(self, recorder, record_frame):
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.pending or self.stop.is_set())
                    if self.stop.is_set():
                        return
                    frame = self.pending.popleft()
                recorder(frame.at, record_frame(frame))
        except Exception as exc:
            with self.condition:
                self.record_error = type(exc).__name__
                self.pending.clear()

    def close(self):
        with self.condition:
            self.stop.set()
            self.latest = None
            self.pending.clear()
            for subscriber in self.subscribers:
                if subscriber._pending is not None:
                    subscriber._pending.clear()
            self.subscribers.clear()
            self.condition.notify_all()


class Capture:
    """Lifecycle shared by a single hardware producer and test injection."""

    _subscriber_limit = 16
    _subscriber_capacity = 1
    _record_capacity = 8

    def __init__(self, *, hardware=False, on_record=None, busy_path=BUSY_PATH):
        self.hardware = hardware
        self._recorder = on_record
        self._busy_path = busy_path
        self._lifecycle = threading.Lock()
        self._run = None
        self._closed = False

    @property
    def running(self):
        run = self._run
        return run is not None and not run.stop.is_set()

    @property
    def error(self):
        run = self._run
        return None if run is None else run.error

    @property
    def record_error(self):
        run = self._run
        return None if run is None else run.record_error

    @property
    def record_dropped(self):
        run = self._run
        return 0 if run is None else run.record_dropped

    def start(self):
        with self._lifecycle:
            if self._closed:
                raise RuntimeError("capture closed")
            if self.running:
                return self
            self._join()
            lease = BusyLease(self._busy_path, device=self._device) if self.hardware else None
            if lease is not None:
                lease.acquire()
            old = self._run
            run = _Run(0 if old is None else old.seq, self._recorder,
                       self._record_frame, self._record_capacity)
            self._run = run
            try:
                if run.tap is not None:
                    run.tap.start()
                if self.hardware:
                    run.worker = threading.Thread(
                        target=self._produce, args=(run, lease),
                        name=f"door-{self._device}", daemon=True,
                    )
                    run.worker.start()
            except BaseException:
                run.close()
                if lease is not None:
                    lease.close()
                raise
            return self

    def _produce(self, run, lease):
        try:
            self._capture(run)
        except Exception as exc:
            if not run.stop.is_set():
                run.error = type(exc).__name__
        finally:
            run.close()
            lease.close()

    def pause(self):
        """Discard buffered inputs, wake consumers and reap hardware."""
        with self._lifecycle:
            if self._run is not None:
                self._run.close()
                self._join()

    def _join(self):
        if self._run is None:
            return
        for worker, timeout in ((self._run.worker, 5), (self._run.tap, 1)):
            if worker is not None and worker.ident is not None:
                worker.join(timeout)
                if worker.is_alive():
                    raise TimeoutError(f"{worker.name} did not stop")

    def close(self):
        with self._lifecycle:
            self._closed = True
            if self._run is not None:
                self._run.close()
                self._join()

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()

    def latest(self):
        run = self._run
        if run is None:
            return None
        with run.condition:
            return run.latest

    def _active_run(self):
        run = self._run
        if run is None or run.stop.is_set():
            raise RuntimeError("capture is paused")
        return run

    def subscribe(self, interval=0, *, jpeg=False):
        if not math.isfinite(interval) or interval < 0:
            raise ValueError("interval must be finite and nonnegative")
        if jpeg and not self._supports_jpeg:
            raise ValueError("this stream cannot produce JPEG")
        run = self._active_run()
        with run.condition:
            if run.stop.is_set():
                raise RuntimeError("capture is paused")
            if len(run.subscribers) >= self._subscriber_limit:
                raise RuntimeError("subscriber limit reached")
            result = Subscription(run, interval, jpeg, self._subscriber_capacity)
            run.subscribers.add(result)
            return result

    def _synthetic(self):
        if self.hardware:
            raise RuntimeError("cannot inject frames into hardware capture")
        return self._active_run()
