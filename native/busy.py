"""Process-wide leases for the OTA busy marker and exclusive local devices."""

import os
from pathlib import Path
import threading


BUSY_PATH = Path("/maixapp/modelbest/run/busy")


class DeviceBusy(RuntimeError):
    pass


class _Marker:
    def __init__(self, path, file, owner):
        self.path = path
        self.file = file
        self.owner = owner
        self.stat = os.fstat(file.fileno())
        self.leases = set()

    def _same_path(self):
        try:
            return os.path.samestat(self.path.lstat(), self.stat)
        except FileNotFoundError:
            return False

    def is_current(self):
        if not self._same_path():
            return False
        try:
            if self.file.closed:
                with self.path.open("rb") as file:
                    if not os.path.samestat(os.fstat(file.fileno()), self.stat):
                        return False
                    current = file.read(len(self.owner) + 1)
            else:
                self.file.seek(0)
                current = self.file.read(len(self.owner) + 1)
        except FileNotFoundError:
            return False
        return current == self.owner and self._same_path()

    def close(self, *, incomplete=False):
        try:
            if incomplete and os.name == "nt":
                self.file.close()
            owned = self._same_path() if incomplete else self.is_current()
            if owned:
                self.path.unlink(missing_ok=True)
        finally:
            self.file.close()


_lock = threading.Lock()
_markers = {}


class BusyLease:
    """Hold the marker for an optional device or a model session.

    Use the same path for local hardware and model sessions. An existing
    marker belongs to another owner, including after an unclean exit.
    """

    def __init__(self, path=BUSY_PATH, *, device=None):
        self.path = Path(os.path.abspath(path))
        self.device = device
        self._owner = f"{os.getpid()}\n".encode()
        self._held = False

    def acquire(self):
        with _lock:
            if self._held:
                raise RuntimeError("busy lease already held")
            marker = _markers.get(self.path)
            if marker is None:
                try:
                    file = self.path.open("x+b")
                except FileExistsError:
                    raise DeviceBusy("busy marker already exists") from None
                marker = _Marker(self.path, file, self._owner)
                try:
                    file.write(self._owner)
                    file.flush()
                except BaseException:
                    marker.close(incomplete=True)
                    raise
                if os.name == 'nt':
                    file.close()
                _markers[self.path] = marker
            elif not marker.is_current():
                raise DeviceBusy("busy marker changed while in use")
            if self.device is not None and any(
                lease.device == self.device for lease in marker.leases
            ):
                raise DeviceBusy(f"{self.device} already in use")
            marker.leases.add(self)
            self._held = True
        return self

    def close(self):
        with _lock:
            if not self._held:
                return
            self._held = False
            marker = _markers[self.path]
            marker.leases.remove(self)
            if not marker.leases:
                del _markers[self.path]
                marker.close()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.close()
