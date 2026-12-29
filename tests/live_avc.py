"""Bounded, in-memory transport for the isolated live AVC preview."""

from collections import deque
import struct


CONTENT_TYPE = "application/x-yingmen-avc; version=1"
PACKET_HEADER = struct.Struct("!IQB3x")
MAX_UNIT_BYTES = 4 * 1024 * 1024
PENDING_UNITS = 3
KEYFRAME = 1
DISCONTINUITY = 2


def avc_codec(data):
    """Read the AVC codec identifier from an Annex B SPS NAL."""
    offset = 0
    while (start := data.find(b"\x00\x00\x01", offset)) != -1:
        nal = start + 3
        if len(data) >= nal + 4 and data[nal] & 31 == 7:
            return "avc1." + data[nal + 1:nal + 4].hex().upper()
        offset = nal
    return None


class Reader:
    """A short queue for jitter. A missed reference invalidates the chain."""

    def __init__(self, changed):
        self._changed = changed
        self._pending = deque()
        self._needs_keyframe = True
        self._closed = False

    def offer(self, unit):
        """Called with the console condition held. Never performs network I/O."""
        if self._closed:
            return
        if len(self._pending) >= PENDING_UNITS:
            self._pending.clear()
            self._needs_keyframe = True
        if self._needs_keyframe and not unit.keyframe:
            return
        flags = KEYFRAME if unit.keyframe else 0
        if self._needs_keyframe:
            flags |= DISCONTINUITY
        self._needs_keyframe = False
        self._pending.append((unit.data, round(unit.at * 1_000_000), flags))
        self._changed.notify_all()

    def read(self, timeout):
        with self._changed:
            self._changed.wait_for(lambda: self._closed or self._pending, timeout)
            return self._closed, self._pending.popleft() if self._pending else None

    def close(self):
        """Called with the console condition held."""
        self._closed = True
        self._pending.clear()
        self._changed.notify_all()
