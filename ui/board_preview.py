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
        self._frame = None
        self._at = 0.0

    def open(self):
        if self._server is not None:
            return
        import cv2
        import numpy as np
        cv2.setNumThreads(1)
        self._cv = cv2
        self._np = np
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

    def _disconnect(self):
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        self._frame = None
        self._at = 0.0

    def close(self):
        self._disconnect()
        if self._server is not None:
            self._server.close()
            self._server = None
            self.path.unlink(missing_ok=True)

    def latest(self):
        from PIL import Image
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
            packet = self._stream.recv(_SIZE + 1)
        except BlockingIOError:
            if time.monotonic() - self._at >= .5:
                self._frame = None
            return self._frame
        except OSError:
            self._disconnect()
            return None
        if len(packet) != _SIZE:
            self._disconnect()
            return None
        at, = _TIMESTAMP.unpack_from(packet)
        if not 0 <= time.monotonic() - at < .5:
            self._frame = None
            return None
        pixels = self._np.frombuffer(packet, dtype=self._np.uint8, offset=_TIMESTAMP.size)
        rgb = self._cv.cvtColor(pixels.reshape(540, 640), self._cv.COLOR_YUV2RGB_NV21)
        # Resize while the RGB array is already in OpenCV. Never resample a held frame twice.
        if self._output_size is not None:
            rgb = self._cv.resize(rgb, self._output_size, interpolation=self._cv.INTER_LINEAR)
        self._frame = Image.fromarray(rgb)
        self._at = at
        return self._frame
