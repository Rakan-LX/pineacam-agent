"""Locally authorized H.264 camera relay for a single tablet over RTSP/TCP."""

from base64 import b64encode
import http.client
from ipaddress import ip_address, ip_network
import re
import secrets
import select
import socket
import socketserver
import struct
from threading import BoundedSemaphore, Lock, Thread
import time
from urllib.parse import urlsplit


MIRROR_PORT = 8554
_LAN = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")))
_START_CODE = re.compile(b"\x00\x00\x00?\x01")
_PAYLOAD = 1350


def _nals(data):
    return [part for part in _START_CODE.split(data) if part]


_HEADER = struct.Struct("!IQB3x")  # tests/live_avc.py, version 1


class _Camera:
    """Relay hardware-encoded access units. Only the authenticated RTSP client opens this reader."""

    def __init__(self, port):
        self.port = port
        self.stream = http.client.HTTPConnection("127.0.0.1", port, timeout=2.5)
        self.response = None

    def _heartbeat(self):
        # The AVC preview slot expires after 15 seconds without a live viewer.
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=1)
        try:
            connection.request("GET", "/api/status")
            with connection.getresponse() as response:
                if response.status != 200:
                    raise OSError("preview heartbeat unavailable")
                response.read(128 * 1024)
        finally:
            connection.close()
        self.renew = time.monotonic() + 5

    def open(self):
        self._heartbeat()
        self.stream.request("GET", "/stream.avc")
        self.response = self.stream.getresponse()
        if self.response.status == 409:
            raise BlockingIOError("preview slot busy")
        if (self.response.status != 200 or
                self.response.getheader("Content-Type") != "application/x-yingmen-avc; version=1"):
            raise OSError("camera preview unavailable")
        self.first, self.origin = self.read()
        params = {nal[0] & 31: nal for nal in self.first}
        if not {5, 7, 8} <= params.keys() or len(params[7]) < 4:
            raise ValueError("expected an AVC keyframe with parameter sets")
        self.sps, self.pps = params[7], params[8]

    def read(self):
        if time.monotonic() >= self.renew:
            self._heartbeat()
        head = self.response.read(_HEADER.size)
        if len(head) != _HEADER.size:
            raise EOFError
        length, pts, flags = _HEADER.unpack(head)
        if not 0 < length <= 4 * 1024 * 1024 or (flags & 2 and not flags & 1):
            raise ValueError("invalid AVC access unit")
        unit = self.response.read(length)
        if len(unit) != length:
            raise EOFError
        return _nals(unit), pts

    def close(self):
        if self.response is not None:
            self.response.close()
        self.stream.close()

    def description(self):
        params = ",".join(b64encode(n).decode("ascii") for n in (self.sps, self.pps))
        return (
            "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Yingmen Camera\r\n"
            "c=IN IP4 0.0.0.0\r\nt=0 0\r\na=control:*\r\na=range:npt=now-\r\n"
            "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
            f"a=fmtp:96 packetization-mode=1;profile-level-id={self.sps[1:4].hex()};"
            f"sprop-parameter-sets={params}\r\na=control:trackID=0\r\n"
        ).encode("ascii")


def _fragments(nal):
    """RFC 6184 single NAL or FU-A. Only the last packet of the picture gets M=1."""
    if len(nal) <= _PAYLOAD:
        yield nal
        return
    for start in range(1, len(nal), _PAYLOAD - 2):
        end = start + _PAYLOAD - 2
        flags = (128 if start == 1 else 0) | (64 if end >= len(nal) else 0)
        yield bytes(((nal[0] & 224) | 28, (nal[0] & 31) | flags)) + nal[start:end]


class _Rtp:
    def __init__(self):
        self.seq = secrets.randbits(16)
        self.start = secrets.randbits(31)
        self.ssrc = secrets.randbits(32)

    def picture(self, nals, elapsed):
        timestamp = (self.start + round(90000 * elapsed)) & 0xffffffff
        frame = bytearray()
        for nal in nals:
            for part in _fragments(nal):
                mark = len(frame) + 5
                frame.extend(struct.pack("!BBHBBHII", 36, 0, len(part) + 12, 128, 96,
                                         self.seq, timestamp, self.ssrc))
                frame.extend(part)
                self.seq = (self.seq + 1) & 65535
        if frame:
            frame[mark] |= 128
        return frame


class CameraRelay:
    """Only the physical UI can issue a short-lived code. Nothing queues behind a slow viewer."""

    def __init__(self, host, port=MIRROR_PORT, *, status_port=18764):
        self.status_port = status_port
        self._lock = Lock()
        self._pin = self._owner = self._viewer = None
        self._expires = self._attempts = 0
        self._closed = False
        self._server = _Server((host, port), _Session)
        self._server.mirror = self
        self.port = self._server.server_address[1]
        self._thread = Thread(target=self._server.serve_forever, args=(.15,),
                              name="camera-rtsp", daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        with self._lock:
            self._closed = True
            self._reset()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def _reset(self):
        self._pin = self._owner = self._viewer = None

    def _expire(self):
        if self._viewer is None and self._pin and time.monotonic() >= self._expires:
            self._reset()

    def panel(self):
        with self._lock:
            self._expire()
            return (None if self._owner else self._pin), self._owner is not None

    def toggle(self):
        with self._lock:
            self._expire()
            if self._pin:
                self._reset()
            elif not self._closed:
                self._pin = f"{secrets.randbelow(1_000_000):06d}"
                self._expires = time.monotonic() + 120
                self._attempts = 5

    def acquire(self, viewer, address, auth):
        with self._lock:
            self._expire()
            if not self._pin or self._closed or (self._owner and address != self._owner):
                return 401
            if not self._matches(auth):
                if auth and self._owner is None:
                    self._attempts -= 1
                    if self._attempts <= 0:
                        self._reset()
                return 401
            if self._viewer is not None:
                return 453
            self._owner, self._viewer = address, viewer
            return 200

    def release(self, viewer):
        with self._lock:
            if self._viewer is viewer:
                self._viewer = None
                self._expires = time.monotonic() + 300

    def revoke(self):
        with self._lock:
            self._reset()

    def authorized(self, address, auth):
        with self._lock:
            self._expire()
            return self._owner == address and self._matches(auth)

    def _matches(self, auth):
        if not self._pin:
            return False
        expected = b"Basic " + b64encode(f"yingmen:{self._pin}".encode("ascii"))
        return secrets.compare_digest(expected, auth)

    def active(self, viewer):
        with self._lock:
            return self._viewer is viewer


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *args):
        self._slots = BoundedSemaphore(3)
        super().__init__(*args)

    def verify_request(self, request, address):
        return any(ip_address(address[0]) in network for network in _LAN)

    def process_request(self, request, address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self._slots.release()


class _Session(socketserver.BaseRequestHandler):
    """A single video track, live only, interleaved RTP/RTCP channels 0 and 1."""

    def handle(self):
        self.request.settimeout(2)
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.request.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 96000)
        self.mirror = self.server.mirror
        self.session = secrets.token_hex(8)
        self.buffer = bytearray()
        self.camera = None
        self.ready = False
        self.playing = False
        try:
            while self._command():
                if self.playing:
                    self._play()
                    return
        except (OSError, ValueError, EOFError, http.client.HTTPException):
            pass
        finally:
            if self.camera is not None:
                self.camera.close()
            self.mirror.release(self)

    def _receive(self):
        block = self.request.recv(4096)
        if not block:
            raise EOFError
        self.buffer.extend(block)
        if len(self.buffer) > 16384:
            raise ValueError

    def _read(self):
        # Skip client RTCP reports without interpreting their payload.
        while True:
            if not self.buffer:
                self._receive()
            if self.buffer[0] != 36:
                break
            while len(self.buffer) < 4:
                self._receive()
            end = 4 + int.from_bytes(self.buffer[2:4], "big")
            while len(self.buffer) < end:
                self._receive()
            del self.buffer[:end]
            if self.playing and not self.buffer:
                return None
        while b"\r\n\r\n" not in self.buffer:
            self._receive()
        head, _, self.buffer = self.buffer.partition(b"\r\n\r\n")
        line, *fields = bytes(head).split(b"\r\n")
        method, url, version = line.decode("ascii").split()
        headers = {}
        for field in fields:
            key, value = field.split(b":", 1)
            headers[key.lower()] = value.strip()
        seq = headers.get(b"cseq", b"")
        if version != "RTSP/1.0" or not seq.isdigit() or len(seq) > 10:
            raise ValueError
        self.seq = int(seq)
        size = int(headers.get(b"content-length", b"0"))
        if not 0 <= size <= 4096:
            raise ValueError
        while len(self.buffer) < size:
            self._receive()
        del self.buffer[:size]
        return method, urlsplit(url).path.rstrip("/"), headers

    def _reply(self, result="200 OK", extra="", body=b""):
        reply = (f"RTSP/1.0 {result}\r\nCSeq: {self.seq}\r\n{extra}"
                 f"Content-Length: {len(body)}\r\n\r\n")
        self.request.sendall(reply.encode("ascii") + body)

    def _command(self):
        request = self._read()
        if request is None:
            return True
        method, path, headers = request
        if method == "OPTIONS":
            self._reply(extra="Public: OPTIONS, DESCRIBE, SETUP, PLAY, GET_PARAMETER, TEARDOWN\r\n")
            return True
        if path not in ("/camera", "/camera/trackID=0"):
            self._reply("404 Not Found")
            return False
        if self.camera is None:
            result = self.mirror.acquire(self, self.client_address[0], headers.get(b"authorization", b""))
            if result == 401:
                self._reply("401 Unauthorized", 'WWW-Authenticate: Basic realm="Yingmen"\r\n')
                return not headers.get(b"authorization")
            if result == 453:
                self._reply("453 Not Enough Bandwidth")
                return False
            if method != "DESCRIBE":
                self._reply("455 Method Not Valid in This State")
                return False
            self.camera = _Camera(self.mirror.status_port)
            try:
                self.camera.open()
            except BlockingIOError:
                self._reply("453 Not Enough Bandwidth")
                return False
            except (OSError, EOFError, ValueError, http.client.HTTPException):
                self._reply("503 Service Unavailable")
                return False
        if not self.mirror.active(self):
            return False
        ip, port = self.request.getsockname()
        base = f"rtsp://{ip}:{port}/camera/"
        session = f"Session: {self.session}\r\n"
        if method == "DESCRIBE":
            self._reply(extra=f"Content-Base: {base}\r\nContent-Type: application/sdp\r\n",
                        body=self.camera.description())
        elif method == "SETUP" and not self.playing:
            transport = headers.get(b"transport", b"").upper()
            if b"RTP/AVP/TCP" not in transport or b"INTERLEAVED=0-1" not in transport:
                self._reply("461 Unsupported Transport")
                return False
            self.ready = True
            self._reply(extra=f"Session: {self.session};timeout=60\r\n"
                        "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
        elif not self.ready or headers.get(b"session", b"").split(b";")[0] != self.session.encode():
            self._reply("454 Session Not Found")
            return False
        elif method == "PLAY" and not self.playing:
            self.rtp = _Rtp()
            self._reply(extra=session + "Range: npt=0.000-\r\n" +
                        f"RTP-Info: url={base}trackID=0;seq={self.rtp.seq};rtptime={self.rtp.start}\r\n")
            self.playing = True
        elif method in ("GET_PARAMETER", "TEARDOWN"):
            self._reply(extra=session)
            return method != "TEARDOWN"
        else:
            self._reply("455 Method Not Valid in This State")
            return False
        return True

    def _play(self):
        nals, pts = self.camera.first, self.camera.origin
        self.camera.first = None
        while self.mirror.active(self):
            if self.buffer or select.select([self.request], [], [], 0)[0]:
                if not self._command():
                    return
                continue
            data = self.rtp.picture(nals, (pts - self.camera.origin) / 1_000_000)
            if not self.mirror.active(self):
                return
            self.request.sendall(data)
            nals, pts = self.camera.read()
