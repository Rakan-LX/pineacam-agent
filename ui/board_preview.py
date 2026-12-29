"""Receive the camera worker's local 640×360 NV21 packets, without opening a camera."""

import os
from pathlib import Path
import socket
import stat
import struct
import time


_PANEL = Path("/run/pineacam-door-panel.sock")
_TIMESTAMP = struct.Struct("=d")
_PEER = struct.Struct("=3i")
_SIZE = 640 * 360 * 3 // 2 + _TIMESTAMP.size


class BoardPreview:
    """The foreground app holds the single-instance lock before opening the socket."""

    def __init__(self, path=_PANEL, *, output_size=None):
        self.path = path
        self._output_size = output_size
        self._server = None
        self._stream = None
        self._packet = None
        self._convert = None
        self._frame = None
        self._at = 0.0

    def open(self):
        if self._server is not None:
            return
        from native.camera.panel import converter

        # One extra byte distinguishes oversized SEQPACKET messages from valid
        # frames. Conversion reads directly from the packet after its timestamp.
        packet = bytearray(_SIZE + 1)
        convert = converter(memoryview(packet)[_TIMESTAMP.size:-1], self._output_size)
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError("unexpected panel socket owner")
            self.path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            listener.bind(str(self.path))
            self.path.chmod(0o600)
            listener.listen(1)
            listener.setblocking(False)
        except BaseException:
            listener.close()
            raise
        self._server = listener
        self._packet, self._convert = packet, convert

    def _disconnect(self):
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        self._frame = None
        self._at = 0.0

    def close(self):
        self._disconnect()
        self._packet = self._convert = None
        if self._server is not None:
            self._server.close()
            self._server = None
            self.path.unlink(missing_ok=True)

    def latest(self):
        if self._server is None:
            return None
        try:
            if self._stream is None:
                peer, _ = self._server.accept()
                self._stream = peer
                _, uid, _ = _PEER.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size))
                if uid != os.getuid():
                    self._disconnect()
                    return None
                peer.setblocking(False)
            received = self._stream.recv_into(self._packet)
        except BlockingIOError:
            if time.monotonic() - self._at >= .5:
                self._frame = None
            return self._frame
        except OSError:
            self._disconnect()
            return None
        if received != _SIZE:
            self._disconnect()
            return None
        at, = _TIMESTAMP.unpack_from(self._packet)
        if not 0 <= time.monotonic() - at < .5:
            self._frame = None
            return None
        self._frame = self._convert()
        self._at = at
        return self._frame
