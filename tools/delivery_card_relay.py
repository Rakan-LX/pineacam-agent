#!/usr/bin/env python3
"""Relay BotMux card actions to the private board delivery service."""

from hmac import compare_digest
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
from time import monotonic

if __package__:
    from .delivery_runner import _read_token
else:
    from delivery_runner import _read_token


LOOPBACK = "127.0.0.1"
CALLBACK_PATH = "/botmux/card-actions/v1"
DELIVERY_PORT = 18768
DELIVERY_PATH = "/v1/card-action"
TOKEN_FILE = Path("/run/pineacam-delivery/callback.token")
TIMEOUT = 4
MAX_REQUEST = 256 * 1024
MAX_RESPONSE = 1024 * 1024
_REJECT_DRAIN_TIMEOUT = 0.25
_DECIMAL = re.compile(r"[0-9]{1,6}")
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]{1,512}={0,2}")


def _reject_constant(value):
    raise ValueError("Non-JSON constant.")


def _json_object(body):
    try:
        return isinstance(json.loads(body.decode("utf-8"), parse_constant=_reject_constant), dict)
    except (ValueError, RecursionError):
        return False


def _forward(body, *, connect=http.client.HTTPConnection, read_token=_read_token):
    """Send the original bytes once to the fixed board service."""
    token = read_token(TOKEN_FILE)
    connection = connect(LOOPBACK, DELIVERY_PORT, timeout=TIMEOUT)
    try:
        connection.request("POST", DELIVERY_PATH, body, {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        })
        response = connection.getresponse()
        if response.status != 200:
            return None
        result = response.read(MAX_RESPONSE + 1)
        if len(result) <= MAX_RESPONSE and _json_object(result):
            return result
        return None
    finally:
        connection.close()


def _raise_timeout(*_):
    raise TimeoutError("Delivery callback timed out.")


def _timed_forward(body):
    # HTTP socket timeouts alone allow a peer to keep a call open by trickling
    # bytes. The synchronous Linux service applies one deadline to the hop.
    signal.setitimer(signal.ITIMER_REAL, TIMEOUT)
    try:
        return _forward(body)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


class RelayServer(HTTPServer):
    def __init__(self, port, host_token, *, forward=_timed_forward):
        self.authorization = f"Bearer {host_token}".encode("ascii")
        self.forward = forward
        super().__init__((LOOPBACK, port), _Handler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(TIMEOUT)
        return connection, address

    def handle_error(self, request, address):
        # A dropped connection must never cause request data to be logged.
        pass


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _respond(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if body:
            self.send_header("Content-Type", "application/json")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _content_length(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) == 1 and _DECIMAL.fullmatch(lengths[0])
            and self.headers.get("Transfer-Encoding") is None
        ):
            return int(lengths[0])
        return None

    def _reject(self, status, length):
        # Write the error and FIN first. Closing with unread request bytes can
        # reset the connection before the client receives the status line.
        self.close_connection = True
        self._respond(status)
        remaining = MAX_REQUEST if length is None else min(length, MAX_REQUEST)
        deadline = monotonic() + _REJECT_DRAIN_TIMEOUT
        try:
            self.connection.shutdown(socket.SHUT_WR)
            while remaining:
                timeout = deadline - monotonic()
                if timeout <= 0:
                    return
                self.connection.settimeout(timeout)
                # For invalid framing, discard raw connection bytes under the
                # same cap without interpreting the rejected request body.
                chunk = self.rfile.read1(min(remaining, 8192))
                if not chunk:
                    return
                remaining -= len(chunk)
        except OSError:
            pass  # The client closed or withheld the rest of the body.

    def do_GET(self):
        if self.path == "/health":
            self._respond(200, b'{"ok":true}')
        else:
            self._respond(404)

    def do_POST(self):
        length = self._content_length()
        if self.path != CALLBACK_PATH:
            self._reject(404, length)
            return
        auth = self.headers.get_all("Authorization", [])
        if (
            len(auth) != 1 or not auth[0].isascii()
            or not compare_digest(auth[0].encode("ascii"), self.server.authorization)
        ):
            self._reject(401, length)
            return
        if length is None:
            self._reject(400, length)
            return
        if length > MAX_REQUEST:
            self._reject(413, length)
            return
        if (
            self.headers.get_content_type() != "application/json"
            or self.headers.get("Content-Encoding", "identity").lower() != "identity"
        ):
            self._reject(415, length)
            return
        body = self.rfile.read(length)
        if len(body) != length or not _json_object(body):
            self._respond(400)
            return
        try:
            result = self.server.forward(body)
        except (OSError, ValueError, http.client.HTTPException):
            result = None
        if result is None:
            self._respond(502)
        else:
            self._respond(200, result)


def main():
    port = os.environ.get("PORT", "")
    token = os.environ.get("BOTMUX_PLUGIN_CARD_ACTION_TOKEN", "")
    if (
        not _DECIMAL.fullmatch(port) or not 1 <= int(port) <= 65535
        or int(port) == DELIVERY_PORT or not _BEARER.fullmatch(token)
    ):
        return 1
    try:
        signal.signal(signal.SIGALRM, _raise_timeout)
        with RelayServer(int(port), token) as server:
            server.serve_forever()
    except (AttributeError, OSError, ValueError):
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
