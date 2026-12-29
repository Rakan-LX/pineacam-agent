"""Lightweight LAN HTTP + SSE sync server for mirroring board UI state to Android."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Condition, Event, Lock, Thread
import time


DEFAULT_SYNC_PORT = 18766
_MAX_SSE_CLIENTS = 6
_MAX_POST_BYTES = 1024


class _SyncHub:
    def __init__(self, *, on_demo_mode=None):
        self._cond = Condition(Lock())
        self._seq = 0
        self._payload = b'{"schema":1,"mode":"standby","mode_label":"\xe5\xbe\x85\xe6\x9c\xba","phase":"standby"}'
        self._tablet_payload = self._payload
        self._closed = False
        self._clients = 0
        self._on_demo_mode = on_demo_mode

    def publish(self, state_dict: dict, *, panel=None):
        encoded = json.dumps(state_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self._cond:
            self._payload = encoded
            self._tablet_payload = encoded if panel is None else json.dumps(
                {**state_dict, "panel": panel}, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            self._seq += 1
            self._cond.notify_all()

    def snapshot(self) -> bytes:
        with self._cond:
            return self._payload

    def snapshot_with_seq(self, tablet=False) -> tuple[int, bytes]:
        with self._cond:
            return self._seq, self._tablet_payload if tablet else self._payload

    def acquire_client(self) -> bool:
        with self._cond:
            if self._closed or self._clients >= _MAX_SSE_CLIENTS:
                return False
            self._clients += 1
            return True

    def release_client(self):
        with self._cond:
            self._clients = max(0, self._clients - 1)

    def client_count(self) -> int:
        with self._cond:
            return self._clients

    def wait_next(self, last_seq: int, timeout: float = 1.0, *, tablet=False) -> tuple[int, bytes | None, bool]:
        with self._cond:
            if not self._closed and self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            if self._closed:
                return self._seq, None, True
            if self._seq == last_seq:
                return last_seq, None, False
            return self._seq, self._tablet_payload if tablet else self._payload, False

    def set_demo_mode(self, mode: str) -> str | None:
        if self._on_demo_mode is None:
            return None
        return self._on_demo_mode(mode)

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, host: str, port: int, hub: _SyncHub):
        self.hub = hub
        self.tablet_access = None
        super().__init__((host, port), _Handler)

    def handle_error(self, request, client_address):
        pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status: int, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.partition("?")[0]
        hub: _SyncHub = self.server.hub
        if path == "/health":
            payload = json.dumps({"ok": True, "clients": hub.client_count()}).encode("utf-8")
            self._send_json(200, payload)
        elif path == "/ui/state":
            self._send_json(200, hub.snapshot())
        elif path == "/ui/tablet":
            if not self._authorized():
                self._send_json(401, b'{"error":"pair_first"}')
                return
            self._stream_sse(hub, tablet=True)
        elif path == "/ui/stream":
            self._stream_sse(hub)
        else:
            self._send_json(404, b'{"error":"not_found"}')

    def do_POST(self):
        # LAN clients mirror the UI. Only local, non-browser controls can change it.
        self.close_connection = True
        if self.client_address[0] != "127.0.0.1" or self.headers.get("Origin") is not None:
            self._send_json(403, b'{"error":"local_only"}')
            return
        path = self.path.partition("?")[0]
        if path != "/ui/demo":
            self._send_json(404, b'{"error":"not_found"}')
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, b'{"error":"bad_length"}')
            return
        if not 0 < length <= _MAX_POST_BYTES:
            self._send_json(400, b'{"error":"bad_length"}')
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            mode = data.get("mode") if isinstance(data, dict) else None
            if not isinstance(mode, str):
                raise ValueError("missing mode")
            applied = self.server.hub.set_demo_mode(mode)
            if applied is None:
                self._send_json(405, b'{"error":"demo_disabled"}')
                return
            self._send_json(200, json.dumps({"ok": True, "demo_mode": applied}).encode("utf-8"))
        except ValueError as err:
            self._send_json(400, json.dumps({"error": str(err)}).encode("utf-8"))

    def _authorized(self):
        check = self.server.tablet_access
        auth = self.headers.get("Authorization", "").encode("latin1")
        return check is not None and check(self.client_address[0], auth)

    def _stream_sse(self, hub: _SyncHub, *, tablet=False):
        if not hub.acquire_client():
            self._send_json(503, b'{"error":"too_many_clients"}')
            return
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

            last_seq, initial = hub.snapshot_with_seq(tablet)
            self.wfile.write(b"data: " + initial + b"\n\n")
            self.wfile.flush()

            while True:
                seq, payload, closed = hub.wait_next(last_seq, timeout=1.0, tablet=tablet)
                if closed or (tablet and not self._authorized()):
                    return
                if payload is not None:
                    last_seq = seq
                    self.wfile.write(b"data: " + payload + b"\n\n")
                    self.wfile.flush()
                else:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except OSError:
            pass
        finally:
            hub.release_client()


class BoardSyncServer:
    """Manage the background HTTP+SSE server for real-time UI state mirroring."""

    def __init__(self, *, host: str = "0.0.0.0", port: int = DEFAULT_SYNC_PORT, on_demo_mode=None):
        self._host = host
        self._requested_port = int(port)
        self._hub = _SyncHub(on_demo_mode=on_demo_mode)
        self._server: _Server | None = None
        self._thread: Thread | None = None

    @property
    def port(self) -> int:
        return self._server.server_port if self._server is not None else self._requested_port

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()

    def start(self):
        if self._server is not None:
            return self
        server = _Server(self._host, self._requested_port, self._hub)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, name="board-ui-sync", daemon=True)
        thread.start()
        self._server = server
        self._thread = thread
        return self

    def enable_tablet(self, authorize):
        self._server.tablet_access = authorize

    def publish(self, state_dict: dict, *, panel=None):
        self._hub.publish(state_dict, panel=panel)

    def close(self):
        self._hub.close()
        server, self._server = self._server, None
        thread, self._thread = self._thread, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=1.5)
