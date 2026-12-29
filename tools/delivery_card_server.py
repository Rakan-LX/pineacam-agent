"""Serve the notification bot's owner-message and card-action loopback routes."""

from datetime import datetime
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import socket
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic

from tools.delivery_cards import BEIJING, MESSAGE_TTL
from tools.feishu import _is_id


LOOPBACK = "127.0.0.1"
OWNER_PATH = "/v1/owner-message"
CALLBACK_PATH = "/v1/card-action"
MAX_OWNER_BODY = 4096
MAX_CALLBACK_BODY = 256 * 1024
MAX_WORKERS = 8
MAX_OWNER_WORKERS = 2
TIMEOUT = 5
_REJECT_DRAIN_TIMEOUT = 0.25
_FIELDS = {"app_id": "cli_", "chat_id": "oc_", "message_id": "om_", "sender_id": "ou_"}
_EVENT_FIELDS = {
    "app_id": "larkAppId", "chat_id": "chatId", "message_id": "messageId", "sender_id": "senderOpenId",
}
_STATUS = {
    "accepted": 200, "duplicate": 200, "unsupported": 422, "expired": 410,
    "forbidden": 403, "unavailable": 503, "send_failed": 502,
}
_COUNTS = (*_STATUS, "callback_success", "callback_failed")
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]{1,512}={0,2}")
_LENGTH = re.compile(r"[0-9]{1,6}")


def _authorization(token):
    if not isinstance(token, str) or not _BEARER.fullmatch(token):
        raise ValueError("An explicit local bearer token is required.")
    return f"Bearer {token}"


def _object_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field.")
    return result


def _invalid_constant(value):
    raise ValueError("Invalid JSON constant.")


def _card_nonce(card):
    if not isinstance(card, dict):
        return None
    body = card.get("body")
    elements = body.get("elements") if isinstance(body, dict) else None
    if not isinstance(elements, list):
        return None
    nonces = {
        value["nonce"]
        for element in elements if isinstance(element, dict) and element.get("tag") == "button"
        for behavior in element.get("behaviors", []) if isinstance(behavior, dict)
        if behavior.get("type") == "callback" and isinstance(value := behavior.get("value"), dict)
        and isinstance(value.get("nonce"), str) and value["nonce"]
    }
    return next(iter(nonces)) if len(nonces) == 1 else None


def _matches_event(reference, event):
    return (
        isinstance(event, dict) and event.get("chatType") == "p2p"
        and event.get("senderType") == "user" and event.get("msgType") == "text"
        and all(event.get(_EVENT_FIELDS[key]) == value for key, value in reference.items())
    )


class DeliveryCardServer:
    def __init__(self, cards, transport, owner_token, callback_token, *, port=18768):
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Expected a valid loopback port.")
        self._owner_authorization = _authorization(owner_token)
        self._callback_authorization = _authorization(callback_token)
        if compare_digest(self._owner_authorization, self._callback_authorization):
            raise ValueError("The owner and callback routes require different tokens.")
        self._cards = cards
        self._transport = transport
        self._requested_port = port
        self._server = self._thread = None
        self._lock = Lock()
        self._active_messages = set()
        self._owner_workers = BoundedSemaphore(MAX_OWNER_WORKERS)
        self._counts = dict.fromkeys(_COUNTS, 0)

    @property
    def port(self):
        return self._server.server_port if self._server is not None else self._requested_port

    def __enter__(self):
        if self._server is not None:
            raise RuntimeError("Delivery card server is already running.")
        server = _Server(self._requested_port, self)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, name="delivery-card-server")
        try:
            thread.start()
        except BaseException:
            server.server_close()
            raise
        self._server, self._thread = server, thread
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        self._server = self._thread = None

    def health(self):
        with self._lock:
            return {"ok": self._thread is not None and self._thread.is_alive(), "counts": dict(self._counts)}

    def _record(self, code):
        with self._lock:
            self._counts[code] += 1

    def _owner_result(self, code, *, status=None):
        self._record(code)
        body = {"accepted": code == "accepted"}
        if code != "accepted":
            body["code"] = code
        return status if status is not None else _STATUS[code], body

    def _allowed(self, path, authorization):
        expected = self._owner_authorization if path == OWNER_PATH else self._callback_authorization
        return (
            isinstance(authorization, str) and authorization.isascii()
            and compare_digest(authorization, expected)
        )

    def _owner_message(self, reference):
        if reference.keys() != _FIELDS.keys() or not all(
            _is_id(reference[field], prefix) for field, prefix in _FIELDS.items()
        ):
            return self._owner_result("forbidden", status=400)
        key = tuple(reference[field] for field in _FIELDS)
        with self._lock:
            duplicate = key in self._active_messages
            if not duplicate:
                self._active_messages.add(key)
        if duplicate:
            return self._owner_result("duplicate")
        try:
            if not self._owner_workers.acquire(blocking=False):
                return self._owner_result("unavailable")
            try:
                code = self._apply(reference)
            finally:
                self._owner_workers.release()
        finally:
            with self._lock:
                self._active_messages.discard(key)
        return self._owner_result(code)

    def _already_saved(self, message_id):
        with self._cards.store.transaction() as database:
            return database.execute(
                "SELECT 1 FROM owner_events WHERE message_id = ?", (message_id,),
            ).fetchone() is not None

    def _apply(self, reference):
        try:
            event = self._transport.lookup(reference)
            if not _matches_event(reference, event):
                return "forbidden"
            message_id = reference["message_id"]
            if self._already_saved(message_id):
                return "duplicate"
            now, created = self._cards.store.clock(), event.get("ts")
            if (
                type(created) not in (int, float) or not 0 <= now - created < MESSAGE_TTL
                or datetime.fromtimestamp(created, BEIJING).date() != datetime.fromtimestamp(now, BEIJING).date()
            ):
                return "expired"
            response = self._cards.submit_message(event, trusted=True)
            if response.get("code") == "unavailable":
                return "unavailable"
            reply = response.get("reply", {})
            card = reply.get("card")
            if card is None:
                if "text" in reply:
                    return "unsupported"
                return "duplicate" if self._already_saved(message_id) else "unavailable"
            nonce = _card_nonce(card)
        except Exception:
            return "unavailable"
        try:
            if nonce is None:
                return "send_failed"
            receipt = self._transport.send_card(card, message_id)
            if (
                not _is_id(receipt, "om_") or receipt == message_id
                or not self._cards.bind_card(receipt, nonce=nonce)
            ):
                return "send_failed"
            return "accepted"
        except Exception:
            return "send_failed"

    def _card_action(self, payload):
        try:
            response = self._cards.handle_card(payload, authorization=self._callback_authorization)
            if (
                not isinstance(response, dict) or type(response.get("schemaVersion")) is not int
                or response["schemaVersion"] != 1
            ):
                raise ValueError("Invalid callback result.")
            ack = response.get("ack")
            toast = ack.get("toast") if isinstance(ack, dict) else None
            success = isinstance(toast, dict) and toast.get("type") in ("success", "info")
            self._record("callback_success" if success else "callback_failed")
            return 200, response
        except Exception:
            self._record("callback_failed")
            return 503, {}


class _Server(ThreadingHTTPServer):
    # Drain accepted handlers before cards/storage are closed by the caller.
    daemon_threads = False
    request_queue_size = MAX_WORKERS

    def __init__(self, port, service):
        self.service = service
        self._workers = BoundedSemaphore(MAX_WORKERS)
        super().__init__((LOOPBACK, port), _Handler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(TIMEOUT)
        return connection, address

    def process_request(self, request, address):
        if not self._workers.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self._workers.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self._workers.release()

    def handle_error(self, request, address):
        pass


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _respond(self, status, body):
        raw = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self._respond(200, self.server.service.health())
        else:
            self._respond(404, {})

    def _content_length(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) == 1 and _LENGTH.fullmatch(lengths[0])
            and self.headers.get("Transfer-Encoding") is None
        ):
            return int(lengths[0])
        return None

    def _finish_early_response(self, remaining):
        # Preserve the response even when the client has unread bytes queued.
        # Only discard a bounded prefix, without interpreting invalid framing.
        self.close_connection = True
        deadline = monotonic() + _REJECT_DRAIN_TIMEOUT
        try:
            self.connection.shutdown(socket.SHUT_WR)
            while remaining:
                timeout = deadline - monotonic()
                if timeout <= 0:
                    return
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(min(remaining, 8192))
                if not chunk:
                    return
                remaining -= len(chunk)
        except OSError:
            pass

    def _rejected(self, status, *, discard=None):
        service = self.server.service
        if self.path == OWNER_PATH:
            self._respond(*service._owner_result("forbidden", status=status))
        else:
            service._record("callback_failed")
            self._respond(status, {})
        if discard is not None:
            self._finish_early_response(discard)

    def do_POST(self):
        service = self.server.service
        path = self.path
        length = self._content_length()
        limit = MAX_CALLBACK_BODY if path == CALLBACK_PATH else MAX_OWNER_BODY
        discard = limit if length is None else min(length, limit)
        if path not in (OWNER_PATH, CALLBACK_PATH):
            self._respond(404, {})
            self._finish_early_response(discard)
            return
        authorization = self.headers.get_all("Authorization", [])
        if len(authorization) != 1 or not service._allowed(path, authorization[0]):
            self._rejected(401, discard=discard)
            return
        if length is None:
            self._rejected(400, discard=discard)
            return
        if length > limit:
            self._rejected(413, discard=discard)
            return
        if (
            self.headers.get_content_type() != "application/json"
            or self.headers.get("Content-Encoding", "identity").lower() != "identity"
        ):
            self._rejected(415, discard=discard)
            return
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete body.")
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_object_pairs, parse_constant=_invalid_constant)
            if not isinstance(body, dict):
                raise ValueError("Expected a JSON object.")
        except (ValueError, OSError, RecursionError):
            self._rejected(400)
            return
        if path == OWNER_PATH:
            self._respond(*service._owner_message(body))
        else:
            self._respond(*service._card_action(body))
