"""Run the Maix AVC codec in an isolated, pull-driven Linux process."""

from contextlib import contextmanager
import ctypes
import math
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
from threading import Condition, Thread
import time

from native.video.maix_avc import (
    AVC_EXIT_SIGNALS, AVC_FAILURE_KINDS, AVC_STAGES, AVCWorkerError, AccessUnit,
    DecodeResult, JpegFrame, JpegUnavailable, MAX_AU_BYTES, valid_vin_size,
)


_LIBRARY_PATH = "/usr/local/lib:/usr/lib:/opt/lib:/opt/usr/lib:/soc/lib"
_ENVIRONMENT = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "LD_LIBRARY_PATH": _LIBRARY_PATH,
}
_AU = struct.Struct("!Idd?QQddI")
_DECODE = struct.Struct("!IIIdB")
_FAILURE = struct.Struct("!cBBH")
_VIN_SIZE = struct.Struct("!II")
_IVPS_TIMING = struct.Struct("!ddQQ")
_JPEG = struct.Struct("!QQHH")
_MAX_JPEG_BYTES = 128 * 1024
_JPEG_SIZE = (640, 360)
_JPEG_ERRORS = {
    b"U": "jpeg_unsupported",
    b"C": "jpeg_encoder_unavailable",
    b"I": "jpeg_capture_failed",
    b"E": "jpeg_encode_failed",
    b"G": "jpeg_get_stream_failed",
    b"F": "jpeg_invalid_frame",
    b"D": "jpeg_invalid_stream",
}
_ERRORS = {
    b"L": ("avc_library_unavailable", "native C++ AVC library unavailable"),
    b"M": ("maix_unavailable", "MaixPy codec unavailable"),
    b"E": ("encode_failed", "MaixPy camera or H.264 encoder failed"),
    b"D": ("decode_failed", "MaixPy H.264 hardware decoder failed"),
}


_EXIT_SIGNALS = {
    -getattr(signal, name): name for name in AVC_EXIT_SIGNALS if hasattr(signal, name)
}
_PROCESS_FAILURES = frozenset({"worker_disconnected", "worker_exited", "request_failed"})


class _Stopped(Exception):
    pass


class _Progress:
    stage = AVC_STAGES[0]
    source_size = (None, None)
    timing = (None, None, None, None)


class _JpegRelay:
    """Keep one pending update while the JPEG consumer handles the prior one."""

    def __init__(self, sock, callback, startup_timeout):
        self.sock = sock
        self.callback = callback
        self.deadline = time.monotonic() + startup_timeout + 2
        self.condition = Condition()
        self.closed = False
        self.pending = None
        self.number = 0
        self.reader = Thread(target=self._receive, daemon=True)
        self.consumer = Thread(target=self._deliver, daemon=True)

    def __enter__(self):
        self.sock.settimeout(.1)
        self.consumer.start()
        self.reader.start()
        return self

    def __exit__(self, *_):
        self.close()
        self.reader.join(timeout=.2)

    def close(self, code=None, line=None):
        with self.condition:
            if not self.closed:
                self.closed = True
                self.pending = JpegUnavailable(code, line) if code else None
                self.condition.notify()

    def _receive(self):
        while True:
            with self.condition:
                if self.closed:
                    return
            try:
                packet = self.sock.recv(_JPEG.size + _MAX_JPEG_BYTES + 2)
            except TimeoutError:
                if time.monotonic() >= self.deadline:
                    self.close("jpeg_frame_timeout")
                    return
                continue
            except OSError:
                self.close("jpeg_transport_unavailable")
                return
            if len(packet) == 2 and packet[:1] == b"!":
                self.close(_JPEG_ERRORS.get(packet[1:], "jpeg_invalid_response"))
                return
            if len(packet) == 4 and packet[:2] == b"!P":
                self.close("jpeg_ivps_config_failed", int.from_bytes(packet[2:], "big") or None)
                return
            frame = _jpeg_frame(packet, self.number)
            if frame is None:
                self.close("jpeg_invalid_response")
                return
            self.number = frame.number
            self.deadline = time.monotonic() + 4
            with self.condition:
                if not self.closed:
                    self.pending = frame
                    self.condition.notify()

    def _deliver(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending is not None or self.closed)
                update = self.pending
                self.pending = None
            if update is None:
                return
            if not _notify_jpeg(self.callback, update):
                self.close()
                return


def _notify_jpeg(callback, update):
    try:
        callback(update)
    except Exception:
        return False
    return True


def _jpeg_frame(packet, previous):
    if not (_JPEG.size + 5 <= len(packet) <= _JPEG.size + _MAX_JPEG_BYTES + 1
            and packet[:1] == b"J"):
        return None
    at, number, width, height = _JPEG.unpack_from(packet, 1)
    data = packet[1 + _JPEG.size:]
    if (not at or number <= previous or (width, height) != _JPEG_SIZE
            or not (data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"))):
        return None
    return JpegFrame(at / 1_000_000_000, number, width, height, data)


@contextmanager
def _worker(mode, *args, extra_fds=()):
    if sys.platform != "linux":
        raise AVCWorkerError("MaixPy AVC requires the Linux board", code="board_required",
                             kind="AVCWorkerError")
    root = Path(__file__).resolve().parents[2]
    try:
        parent, child = socket.socketpair()
    except OSError:
        raise AVCWorkerError("could not open AVC worker socket", code="launch_failed",
                             kind="OSError") from None
    with parent, child:
        command = [
            sys.executable, "-B", "-E", "-s", "-m", "native.video.avc_worker",
            str(os.getpid()), str(child.fileno()), mode, *map(str, args),
        ]
        try:
            process = subprocess.Popen(
                command, cwd=root, env=_ENVIRONMENT, pass_fds=(child.fileno(), *extra_fds),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            raise AVCWorkerError("could not launch AVC worker", code="launch_failed",
                                 kind="OSError") from None
        failure = None
        try:
            child.close()
            parent.settimeout(.04)
            yield parent
        except BaseException as error:
            failure = error
            raise
        finally:
            parent.close()
            status = None
            try:
                status = process.wait(timeout=3.5)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    if failure is None or isinstance(failure, _Stopped):
                        raise AVCWorkerError("AVC worker did not exit after termination",
                                             code="reap_timeout", kind="TimeoutError") from None
            if isinstance(failure, AVCWorkerError) and status is not None:
                failure.signal = _EXIT_SIGNALS.get(status)
                if failure.code in _PROCESS_FAILURES:
                    failure.kind = "ProcessSignal" if status < 0 else "ProcessExit"


def _read(sock, size, deadline, stop=None):
    # recv already creates immutable bytes. Only allocate a reassembly buffer
    # if the stream actually splits a header or an encoded picture.
    remaining = None
    while True:
        if stop is not None and stop.is_set():
            raise _Stopped
        if time.monotonic() >= deadline:
            raise AVCWorkerError("AVC worker response timed out", code="response_timeout",
                                 kind="TimeoutError")
        try:
            if remaining is None:
                chunk = sock.recv(size)
                if len(chunk) == size:
                    return chunk
                count = len(chunk)
                if count:
                    data = bytearray(size)
                    data[:count] = chunk
                    del chunk
                    remaining = memoryview(data)
            else:
                count = sock.recv_into(remaining)
        except TimeoutError:
            continue
        except OSError:
            raise AVCWorkerError("AVC worker disconnected", code="worker_disconnected",
                                 kind="OSError") from None
        if not count:
            raise AVCWorkerError("AVC worker exited", code="worker_exited", kind="ProcessExit")
        remaining = remaining[count:]
        if not remaining:
            return bytes(data)


def _expect(sock, tag, deadline, stop=None, progress=None):
    while True:
        actual = _read(sock, 1, deadline, stop)
        if actual == b"S":
            stage = _read(sock, 1, deadline, stop)[0]
            if stage >= len(AVC_STAGES):
                raise AVCWorkerError("invalid AVC worker stage", code="invalid_worker_response",
                                     kind="AVCWorkerError")
            if progress is not None:
                progress.stage = AVC_STAGES[stage]
        elif actual == b"V" and progress is not None:
            size = _VIN_SIZE.unpack(_read(sock, _VIN_SIZE.size, deadline, stop))
            if not valid_vin_size(*size):
                raise AVCWorkerError("invalid AVC VIN source size", code="invalid_worker_response",
                                     kind="AVCWorkerError")
            progress.source_size = size
        elif actual == b"T" and progress is not None:
            read_at, copy_at, sequence, pts = _IVPS_TIMING.unpack(
                _read(sock, _IVPS_TIMING.size, deadline, stop)
            )
            if read_at == 0 and copy_at == 0:
                read_at = copy_at = None
            elif not (math.isfinite(copy_at) and 0 < read_at <= copy_at):
                raise AVCWorkerError("invalid AVC IVPS timing", code="invalid_worker_response",
                                     kind="AVCWorkerError")
            if sequence == 0 and pts == 0:
                sequence = pts = None
            progress.timing = (read_at, copy_at, sequence, pts)
        else:
            break
    if actual == b"!":
        failure, kind, stage, line = _FAILURE.unpack(_read(sock, _FAILURE.size, deadline, stop))
        code, error = _ERRORS.get(failure, ("avc_error", "AVC worker failed"))
        label = AVC_FAILURE_KINDS[kind] if kind < len(AVC_FAILURE_KINDS) else "Exception"
        step = AVC_STAGES[stage] if stage < len(AVC_STAGES) else None
        source_line = line if failure in _ERRORS and step is not None and line else None
        raise AVCWorkerError(error, code=code, kind=label, step=step, line=source_line)
    if actual != tag:
        raise AVCWorkerError("unexpected AVC worker response", code="invalid_worker_response",
                             kind="AVCWorkerError")


def stream(stop, publish, *, width=1920, height=1080, fps=30, bitrate=4_000_000,
           gop=None, synthetic=False, startup_timeout=12, jpeg_callback=None, prefetch=False):
    """Publish one complete Annex B access unit at a time until stopped.

    For live capture, the caller holds the camera BusyLease throughout this call.
    Invoke this with an encoder-only lease as appropriate when using synthetic input.
    The H.264 callback runs on the calling thread and should return promptly.
    The startup timeout bounds the wait for the first complete access unit.
    Continuous consumers can prefetch one request before publishing a complete
    access unit. A callback that sets stop can then leave one request in flight.
    An optional live-only JPEG callback runs on a separate thread. It receives
    the latest JpegFrame or a terminal JpegUnavailable update. Intermediate
    frames can be dropped while it is handling a prior frame.
    """
    gop = fps if gop is None else gop
    numbers = (width, height, fps, bitrate, gop)
    if (not all(type(value) is int for value in numbers)
            or not (64 <= width <= 1920 and 64 <= height <= 1080)
            or width % 16 or height % 2 or not 1 <= fps <= 30
            or bitrate != 4_000_000 or not 1 <= gop <= fps * 2
            or (not synthetic and fps != 30)
            or type(prefetch) is not bool
            or type(synthetic) is not bool):
        raise ValueError("invalid AVC stream parameters")
    if type(startup_timeout) not in (int, float) or not 0 < startup_timeout <= 12:
        raise ValueError("invalid AVC startup timeout")
    if jpeg_callback is not None and (synthetic or not callable(jpeg_callback)):
        raise ValueError("JPEG callback requires live AVC")
    if stop.is_set():
        return
    progress = _Progress()
    try:
        if jpeg_callback is None:
            with _worker("encode", *numbers, int(synthetic)) as sock:
                _stream_access_units(sock, stop, publish, progress, startup_timeout,
                                     prefetch=prefetch)
        else:
            _stream_with_jpeg(stop, publish, progress, startup_timeout, numbers, jpeg_callback,
                              prefetch=prefetch)
    except _Stopped:
        return
    except AVCWorkerError as error:
        error.last_stage = progress.stage
        error.source_width, error.source_height = progress.source_size
        raise


def _stream_with_jpeg(stop, publish, progress, startup_timeout, numbers, callback, *, prefetch):
    try:
        receive, send = socket.socketpair(type=socket.SOCK_DGRAM)
    except (OSError, ValueError):
        Thread(target=_notify_jpeg, args=(callback, JpegUnavailable("jpeg_transport_unavailable")),
               daemon=True).start()
        with _worker("encode", *numbers, 0) as sock:
            _stream_access_units(sock, stop, publish, progress, startup_timeout, prefetch=prefetch)
        return
    with receive, send, _JpegRelay(receive, callback, startup_timeout) as relay:
        jpeg_fd = send.fileno()
        try:
            with _worker("encode_jpeg", *numbers, 0, jpeg_fd, extra_fds=(jpeg_fd,)) as sock:
                send.close()
                _stream_access_units(sock, stop, publish, progress, startup_timeout,
                                     prefetch=prefetch)
        except _Stopped:
            raise
        except Exception:
            relay.close("jpeg_worker_exited")
            raise


def _request_access_unit(sock):
    try:
        sock.sendall(b"N")
    except OSError:
        return False
    return True


def _stream_access_units(sock, stop, publish, progress, timeout, *, prefetch=False):
    request_sent = None
    while not stop.is_set():
        deadline = time.monotonic() + timeout
        progress.timing = (None, None, None, None)
        if request_sent is None:
            request_sent = _request_access_unit(sock)
        # Even after a failed send, the child may have queued a diagnostic.
        _expect(sock, b"A", deadline, stop, progress)
        if not request_sent:
            raise AVCWorkerError("AVC worker could not receive request", code="request_failed",
                                 kind="OSError") from None
        header = _read(sock, _AU.size, deadline, stop)
        size, at, capture_at, keyframe, captured, encoded, spent, device_fps, requested = (
            _AU.unpack(header)
        )
        if not 0 < size <= MAX_AU_BYTES:
            raise AVCWorkerError("invalid AVC worker packet size", code="invalid_packet_size",
                                 kind="AVCWorkerError")
        data = _read(sock, size, deadline, stop)
        progress.stage = "streaming access units"
        if prefetch and not stop.is_set():
            # Publish the completed unit even if the next request could not be sent.
            request_sent = _request_access_unit(sock)
        else:
            request_sent = None
        if not stop.is_set():
            publish(AccessUnit(
                at, data, keyframe, captured, encoded, spent, capture_at,
                device_fps if device_fps > 0 else None, requested, *progress.source_size,
                *progress.timing,
            ))
        timeout = 3


def verify_synthetic_decode(path, *, max_frames=30, timeout=20):
    """Return hardware decoder counts for an authorized temporary synthetic file."""
    if sys.platform != "linux":
        raise AVCWorkerError("MaixPy AVC requires the Linux board", code="board_required")
    if (type(max_frames) is not int or not 1 <= max_frames <= 300
            or not math.isfinite(timeout) or not 0 < timeout <= 60):
        raise ValueError("invalid hardware decoder limits")
    try:
        path = Path(path).resolve(strict=True)
        temporary = Path(tempfile.gettempdir()).resolve()
        if (not path.is_relative_to(temporary)
                or path.suffix.lower() not in (".mp4", ".h264")):
            raise ValueError("expected a temporary synthetic .mp4 or .h264 file")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise AVCWorkerError("temporary synthetic video could not be opened", code="source_open_failed") from None
    try:
        file = os.fstat(descriptor)
        if not stat.S_ISREG(file.st_mode) or not 0 < file.st_size <= 64 * 1024 * 1024:
            raise ValueError("invalid temporary synthetic video")
        head = os.pread(descriptor, 12, 0)
        if path.suffix.lower() == ".mp4":
            valid = len(head) >= 8 and head[4:8] == b"ftyp"
        else:
            valid = head.startswith((b"\0\0\1", b"\0\0\0\1"))
        if not valid:
            raise ValueError("invalid temporary synthetic video container")
        # MaixPy uses the filename suffix as well as the FFmpeg probe.
        with tempfile.TemporaryDirectory(prefix="door-avc-decode-") as directory:
            alias = Path(directory) / ("input" + path.suffix.lower())
            alias.symlink_to(f"/proc/self/fd/{descriptor}")
            with _worker("decode", descriptor, alias, max_frames, extra_fds=(descriptor,)) as sock:
                deadline = time.monotonic() + timeout
                _expect(sock, b"D", deadline)
                reply = _DECODE.unpack(_read(sock, _DECODE.size, deadline))
                frames, width, height, seconds, layout = reply
                if not (0 < frames <= max_frames and width > 0 and height > 0 and layout in (12, 21)):
                    raise AVCWorkerError("invalid hardware decoder result", code="invalid_decode_result")
                return DecodeResult(frames, width, height, seconds, f"NV{layout}")
    finally:
        os.close(descriptor)


def _watch_parent(pid):
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != pid:
        raise RuntimeError("could not watch AVC parent")


def _native():
    library_path = Path(__file__).resolve().parents[1] / "libdoor_avc.so"
    # The C++ session calls the CPython API in this interpreter, with its GIL held.
    library = ctypes.PyDLL(str(library_path))
    library.door_avc_encode.argtypes = (ctypes.c_int,) * 7
    library.door_avc_encode.restype = ctypes.c_int
    library.door_avc_decode.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
    library.door_avc_decode.restype = ctypes.c_int
    return library


def main(pid, fd, mode, *args):
    try:
        _watch_parent(pid)
        with socket.socket(fileno=fd) as sock:
            sock.set_inheritable(False)
            try:
                library = _native()
            except (AttributeError, OSError):
                if mode not in {"encode", "encode_jpeg"} or sock.recv(1) == b"N":
                    sock.sendall(b"!" + _FAILURE.pack(b"L", 5, 0, 0))
                return 1
            if mode == "encode":
                return library.door_avc_encode(fd, *map(int, args))
            if mode == "encode_jpeg":
                with socket.socket(fileno=int(args[-1])) as jpeg:
                    jpeg.set_inheritable(False)
                    try:
                        encode = library.door_avc_encode_with_jpeg
                    except AttributeError:
                        try:
                            jpeg.send(b"!U", socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL)
                        except OSError:
                            pass
                        return library.door_avc_encode(fd, *map(int, args[:-1]))
                    encode.argtypes = (ctypes.c_int,) * 8
                    encode.restype = ctypes.c_int
                    return encode(fd, *map(int, args))
            if mode == "decode":
                descriptor, alias, maximum = args
                os.set_inheritable(int(descriptor), False)
                return library.door_avc_decode(fd, os.fsencode(alias), int(maximum))
    except Exception:
        pass
    return 1


if __name__ == "__main__":
    raise SystemExit(main(int(sys.argv[1]), int(sys.argv[2]), *sys.argv[3:]))
