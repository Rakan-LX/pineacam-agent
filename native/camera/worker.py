"""Isolate MaixPy camera and driver failures from the host."""

import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

from native.camera import HEIGHT, RGB_BYTES, WIDTH


_HEADER = struct.Struct("!d")
_PACKET_BYTES = _HEADER.size + RGB_BYTES
_MAIX_LIBRARY_PATH = "/usr/local/lib:/usr/lib:/opt/lib:/opt/usr/lib:/soc/lib"


class CameraWorkerError(RuntimeError):
    pass


def _spawn(child):
    command = [sys.executable, "-B", "-m", "native.camera.worker", str(os.getpid())]
    root = Path(__file__).resolve().parents[2]
    if os.name != "nt":
        env = None
        if sys.platform == "linux":
            # The supervised console clears its environment before starting capture.
            env = {**os.environ, "LD_LIBRARY_PATH": _MAIX_LIBRARY_PATH}
        return subprocess.Popen(
            command + [str(child.fileno())], cwd=root, pass_fds=(child.fileno(),),
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    process = subprocess.Popen(
        command, cwd=root, stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        with process.stdin:
            process.stdin.write(child.share(process.pid))
    except BaseException:
        process.kill()
        process.wait()
        raise
    return process


def capture(stop, publish):
    """Read at most one response per request and always reap the worker."""
    process = None
    try:
        parent, child = socket.socketpair()
        with parent, child:
            if stop.is_set():
                return
            process = _spawn(child)
            child.close()
            parent.settimeout(.04)
            packet = bytearray(_PACKET_BYTES)
            timeout = 10
            while not stop.is_set():
                try:
                    parent.sendall(b"R")
                    remaining = memoryview(packet)
                    deadline = time.monotonic() + timeout
                    while remaining and not stop.is_set():
                        if time.monotonic() >= deadline:
                            raise CameraWorkerError("timed out waiting for camera")
                        try:
                            received = parent.recv_into(remaining)
                        except TimeoutError:
                            continue
                        if received == 0:
                            raise CameraWorkerError("camera process exited")
                        remaining = remaining[received:]
                except ConnectionError:
                    raise CameraWorkerError("camera process disconnected") from None
                if not remaining and not stop.is_set():
                    at, = _HEADER.unpack_from(packet)
                    publish(at, bytes(memoryview(packet)[_HEADER.size:]))
                    timeout = 3
    finally:
        if process is not None:
            try:
                process.wait(timeout=3.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _watch_parent(pid):
    if sys.platform != "linux":
        return
    import ctypes
    import resource
    import signal

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "could not watch camera parent")
    if os.getppid() != pid:
        raise ConnectionError("camera parent exited")


class _ReadPacer:
    """Leave time for the UI on boards with a blocking Maix capture binding."""

    def __init__(self):
        self.previous = None
        self.lead = 0.0

    def wait(self, started, ready):
        if self.previous is not None:
            period = ready - self.previous
            if ready - started < .010 or not .060 < period < .140:
                self.lead = 0.0
            else:
                self.lead = min(.080, period - .020)
        self.previous = ready
        now = time.monotonic()
        time.sleep(max(.004, .050 - (now - started), self.lead - (now - ready)))


def _capture(sock):
    from maix import camera, image

    cam = camera.Camera(WIDTH, HEIGHT, image.Format.FMT_RGB888)
    try:
        if not cam.is_opened():
            raise CameraWorkerError("could not open camera")
        pacer = _ReadPacer()
        while sock.recv(1) == b"R":
            started = time.monotonic()
            for _ in range(3):
                frame = cam.read(block_ms=600)
                if frame is not None:
                    break
                time.sleep(.03)
            if frame is None:
                raise CameraWorkerError("camera frame unavailable")
            at = time.monotonic()
            rgb = frame.to_bytes()
            del frame
            if len(rgb) != RGB_BYTES:
                raise CameraWorkerError("invalid QVGA RGB frame")
            sock.sendall(_HEADER.pack(at))
            sock.sendall(rgb)
            pacer.wait(started, at)
    finally:
        cam.close()


def main(pid, fd=None):
    try:
        _watch_parent(pid)
        sock = (socket.socket(fileno=int(fd)) if fd is not None
                else socket.fromshare(sys.stdin.buffer.read()))
        with sock:
            sock.set_inheritable(False)
            _capture(sock)
    except ConnectionError:
        return 0
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(int(sys.argv[1]), *sys.argv[2:]))
