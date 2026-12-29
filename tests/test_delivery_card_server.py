"""Exercise delivery card HTTP boundaries with local sockets and synthetic inputs."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
import http.client
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from core.permissions import OwnerBinding
from tests.test_delivery_cards_live import card_intent_fixture
from tools import delivery_card_relay
from tools.delivery_card_server import DeliveryCardServer
from tools.delivery_cards import DeliveryCards


LOCAL = "127.0.0.1"
HOST_TOKEN = "synthetic-botmux-host-token"
OWNER_TOKEN = "synthetic-runner-token"
CARD_TOKEN = "synthetic-board-callback-token"
RELAY_PATH = "/botmux/card-actions/v1"
CARD_PATH = "/v1/card-action"
OWNER_PATH = "/v1/owner-message"
APP = "cli_local_notification"
CHAT = "oc_local_private"
OWNER = "ou_local_owner"
SOURCE = "om_local_owner_message"
CARD = "om_local_delivery_card"
ORIGINAL = "今天有快递送来，请让快递员放在门口的置物凳上，放置后核实位置。"
REFERENCE = {"app_id": APP, "chat_id": CHAT, "sender_id": OWNER, "message_id": SOURCE}


def action(card, selector, *, message_id=CARD):
    value = next(
        element["behaviors"][0]["value"] for element in card["body"]["elements"]
        if element["tag"] == "button" and element["behaviors"][0]["value"]["action"] == selector
    )
    return {
        "schemaVersion": 1,
        "eventId": None,
        "larkAppId": APP,
        "operator": {"open_id": OWNER},
        "context": {"open_chat_id": CHAT, "open_message_id": message_id},
        "actionName": selector,
        "action": {"name": None, "value": value, "option": None, "formValue": {}},
        "privileges": {"canTalk": True, "canOperate": True},
    }


class LocalHTTPTest(unittest.TestCase):
    def setUp(self):
        self.ports = set()
        actual_connection = socket.create_connection
        actual_bind = socket.socket.bind

        def local_connection(address, *args, **options):
            self.assertEqual(address[0], LOCAL)
            self.assertIn(address[1], self.ports)
            return actual_connection(address, *args, **options)

        def local_bind(server_socket, address):
            self.assertEqual(address, (LOCAL, 0))
            return actual_bind(server_socket, address)

        self.enterContext(patch("socket.create_connection", side_effect=local_connection))
        self.enterContext(patch("socket.socket.bind", new=local_bind))
        children = self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("subprocess")))
        self.addCleanup(children.assert_not_called)

    def serve(self, server):
        self.assertEqual(server.server_address[0], LOCAL)
        self.ports.add(server.server_port)
        self.addCleanup(server.server_close)
        worker = Thread(target=partial(server.serve_forever, poll_interval=.01), daemon=True)
        worker.start()

        def stop():
            server.shutdown()
            worker.join(2)
            self.assertFalse(worker.is_alive())

        self.addCleanup(stop)
        return server.server_port

    def request(self, port, path, *, method="POST", body=None, headers=()):
        with_connection = http.client.HTTPConnection(LOCAL, port, timeout=2)
        try:
            with_connection.putrequest(method, path)
            for name, value in headers:
                with_connection.putheader(name, value)
            with_connection.endheaders(body)
            response = with_connection.getresponse()
            return response.status, response.read()
        finally:
            with_connection.close()

    def post(self, port, path, payload, *, token):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, body = self.request(port, path, body=raw, headers=(
            ("Authorization", f"Bearer {token}"),
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(raw))),
        ))
        return status, json.loads(body) if body else None


class DeliveryRelayTest(LocalHTTPTest):
    def setUp(self):
        super().setUp()
        self.ack = b'{ "schemaVersion":1, "ack":{"toast":{"type":"success","content":"fixture"}} }'
        self.forward = Mock(return_value=self.ack)
        self.port = self.serve(delivery_card_relay.RelayServer(0, HOST_TOKEN, forward=self.forward))

    def headers(self, length, *, token=HOST_TOKEN, content_type="application/json"):
        return (
            ("Authorization", f"Bearer {token}"),
            ("Content-Type", content_type),
            ("Content-Length", str(length)),
        )

    def test_health_and_raw_callback_forwarding(self):
        status, health = self.request(self.port, "/health", method="GET")
        self.assertEqual((status, json.loads(health)), (200, {"ok": True}))
        self.forward.assert_not_called()

        raw = '{ "schemaVersion": 1, "action": {"value":{"sample":"置物凳"}} }\n'.encode("utf-8")
        status, reply = self.request(self.port, RELAY_PATH, body=raw, headers=self.headers(len(raw)))
        self.assertEqual((status, reply), (200, self.ack))
        self.forward.assert_called_once_with(raw)

    def test_wrong_route_or_auth_is_rejected_before_forwarding(self):
        raw = b"{}"
        for path, headers, code in (
            ("/v1/card-action", self.headers(len(raw)), 404),
            (RELAY_PATH, self.headers(len(raw), token=CARD_TOKEN), 401),
            (RELAY_PATH, self.headers(len(raw)) + (("Authorization", f"Bearer {HOST_TOKEN}"),), 401),
        ):
            with self.subTest(path=path, code=code):
                status, _ = self.request(self.port, path, body=raw, headers=headers)
                self.assertEqual(status, code)
        self.forward.assert_not_called()

    def test_auth_rejection_responds_before_the_declared_body_arrives(self):
        status, _ = self.request(
            self.port, RELAY_PATH, body=b"{", headers=self.headers(4096, token=CARD_TOKEN),
        )
        self.assertEqual(status, 401)
        self.forward.assert_not_called()
        raw = b"{}"
        status, reply = self.request(self.port, RELAY_PATH, body=raw, headers=self.headers(len(raw)))
        self.assertEqual((status, reply), (200, self.ack))
        self.forward.assert_called_once_with(raw)

    def test_malformed_or_oversized_request_never_reaches_the_board(self):
        for raw, headers, code in (
            (b"{}", self.headers(2) + (("Content-Length", "2"),), 400),
            (b"{}", self.headers(2) + (("Transfer-Encoding", "chunked"),), 400),
            (None, self.headers(delivery_card_relay.MAX_REQUEST + 1), 413),
            (b"{}", self.headers(2, content_type="text/plain"), 415),
            (b"{}", self.headers(2) + (("Content-Encoding", "gzip"),), 415),
            (b"[]", self.headers(2), 400),
            (b'{"x": NaN}', self.headers(10), 400),
        ):
            with self.subTest(raw=raw, expected=code):
                status, _ = self.request(self.port, RELAY_PATH, body=raw, headers=headers)
                self.assertEqual(status, code)
        self.forward.assert_not_called()

    def test_forward_errors_become_bad_gateway_and_keep_body_private(self):
        self.forward.side_effect = OSError("fixture-only error details")
        raw = b'{"private":"fixture-only task"}'
        status, body = self.request(self.port, RELAY_PATH, body=raw, headers=self.headers(len(raw)))
        self.assertEqual((status, body), (502, b""))
        self.forward.assert_called_once_with(raw)

    def test_board_response_must_be_a_bounded_successful_json_object(self):
        connect = Mock()
        connection = connect.return_value
        response = connection.getresponse.return_value
        reader = Mock(return_value=CARD_TOKEN)
        for code, body in (
            (307, b'{"redirect": true}'),
            (200, b'["wrong shape"]'),
            (200, b" " * (delivery_card_relay.MAX_RESPONSE + 1)),
        ):
            with self.subTest(code=code, size=len(body)):
                response.status = code
                response.read.return_value = body
                result = delivery_card_relay._forward(b"{}", connect=connect, read_token=reader)
                self.assertIsNone(result)
        response.read.assert_called_with(delivery_card_relay.MAX_RESPONSE + 1)
        self.assertEqual(connection.close.call_count, 3)


class DeliveryCardServerTest(LocalHTTPTest):
    def setUp(self):
        super().setUp()
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.now = 1797998400.0
        self.active = False
        self.duty = Mock()
        self.duty.set_state.side_effect = self.set_duty
        self.duty.read_state.side_effect = lambda _task: self.active
        self.cards = self.enterContext(DeliveryCards(
            OwnerBinding(OWNER, CHAT), APP, CARD_TOKEN, clock=lambda: self.now,
            duty=self.duty, store_path=folder / "task.sqlite", intent_model=card_intent_fixture,
        ))
        self.transport = Mock()
        self.transport.lookup.return_value = {
            "larkAppId": APP, "chatId": CHAT, "chatType": "p2p",
            "senderOpenId": OWNER, "senderType": "user", "msgType": "text",
            "messageId": SOURCE, "ts": self.now, "content": ORIGINAL,
        }
        self.transport.send_card.return_value = CARD
        server = self.enterContext(DeliveryCardServer(
            self.cards, self.transport, OWNER_TOKEN, CARD_TOKEN, port=0,
        ))
        self.port = server.port
        self.assertGreater(self.port, 0)
        self.ports.add(self.port)

    def set_duty(self, _task, active):
        self.active = active

    def owner_request(self, payload=REFERENCE, *, token=OWNER_TOKEN):
        return self.post(self.port, OWNER_PATH, payload, token=token)

    def create_card(self):
        status, reply = self.owner_request()
        self.assertEqual(status, 200)
        self.assertEqual(reply, {"accepted": True})
        self.transport.lookup.assert_called_once_with(REFERENCE)
        self.transport.send_card.assert_called_once()
        card, source = self.transport.send_card.call_args.args
        self.assertEqual(source, SOURCE)
        self.assertEqual(card["schema"], "2.0")
        self.assertEqual(self.cards.snapshot()["rule"], ORIGINAL)
        self.duty.set_state.assert_not_called()
        return card

    def test_real_local_posts_bind_receipt_and_route_through_relay(self):
        offer = self.create_card()
        self.enterContext(patch.object(delivery_card_relay, "DELIVERY_PORT", self.port))
        token_reader = Mock(return_value=CARD_TOKEN)
        forward = partial(delivery_card_relay._forward, read_token=token_reader)
        relay_port = self.serve(delivery_card_relay.RelayServer(0, HOST_TOKEN, forward=forward))
        start = action(offer, "delivery.start")
        result, started = self.post(relay_port, RELAY_PATH, start, token=HOST_TOKEN)
        self.assertEqual(result, 200)
        self.assertEqual(started["schemaVersion"], 1)
        self.assertEqual(started["ack"]["toast"]["type"], "success")
        self.assertTrue(self.active)

        stop = action(started["ack"]["card"], "delivery.stop")
        result, stopped = self.post(relay_port, RELAY_PATH, stop, token=HOST_TOKEN)
        self.assertEqual(result, 200)
        self.assertEqual(stopped["ack"]["toast"]["type"], "success")
        self.assertFalse(self.active)
        self.assertEqual(self.cards.snapshot()["rule"], ORIGINAL)
        self.assertEqual(
            [(args[0].text, args[1]) for args, _ in self.duty.set_state.call_args_list],
            [(ORIGINAL, True), (ORIGINAL, False)],
        )
        self.assertEqual(token_reader.call_count, 2)

    def test_tokens_are_not_interchangeable_between_post_routes(self):
        self.assertEqual(self.owner_request(token=CARD_TOKEN)[0], 401)
        self.assertEqual(self.post(self.port, CARD_PATH, {}, token=OWNER_TOKEN)[0], 401)
        self.assertEqual(self.post(self.port, CARD_PATH, {}, token=HOST_TOKEN)[0], 401)
        self.transport.lookup.assert_not_called()
        self.transport.send_card.assert_not_called()
        self.duty.set_state.assert_not_called()

    def test_owner_auth_rejection_responds_before_the_declared_body_arrives(self):
        status, reply = self.request(self.port, OWNER_PATH, body=b"{", headers=(
            ("Authorization", f"Bearer {CARD_TOKEN}"),
            ("Content-Type", "application/json"),
            ("Content-Length", "4096"),
        ))
        self.assertEqual((status, json.loads(reply)), (401, {"accepted": False, "code": "forbidden"}))
        self.transport.lookup.assert_not_called()
        self.transport.send_card.assert_not_called()
        self.create_card()

    def test_bad_owner_request_framing_does_not_invoke_transport(self):
        valid = (
            ("Authorization", f"Bearer {OWNER_TOKEN}"),
            ("Content-Type", "application/json"),
            ("Content-Length", "2"),
        )
        duplicate_fields = b'{"message_id":"om_good","message_id":"om_other"}'
        for raw, headers in (
            (b"[]", valid),
            (b"{}", valid + (("Content-Length", "2"),)),
            (b"{}", valid + (("Transfer-Encoding", "chunked"),)),
            (b"{}", valid + (("Content-Encoding", "gzip"),)),
            (duplicate_fields, valid[:-1] + (("Content-Length", str(len(duplicate_fields))),)),
        ):
            with self.subTest(raw=raw, headers=len(headers)):
                status, _ = self.request(self.port, OWNER_PATH, body=raw, headers=headers)
                self.assertGreaterEqual(status, 400)
        self.transport.lookup.assert_not_called()
        self.transport.send_card.assert_not_called()

    def test_owner_post_rejects_unverified_or_body_bearing_input(self):
        status, reply = self.owner_request({**REFERENCE, "text": ORIGINAL})
        self.assertGreaterEqual(status, 400)
        self.assertFalse(reply["accepted"])
        self.transport.lookup.assert_not_called()
        self.transport.lookup.return_value = None
        status, reply = self.owner_request()
        self.assertGreaterEqual(status, 400)
        self.assertFalse(reply["accepted"])
        self.assertIsNone(self.cards.snapshot()["rule"])
        self.transport.send_card.assert_not_called()
        self.duty.set_state.assert_not_called()

    def test_send_failure_cannot_arm_a_callback_for_the_unsent_card(self):
        self.transport.send_card.return_value = None
        status, reply = self.owner_request()
        self.assertGreaterEqual(status, 400)
        self.assertEqual(reply, {"accepted": False, "code": "send_failed"})
        card, _ = self.transport.send_card.call_args.args
        result, rejected = self.post(self.port, CARD_PATH, action(card, "delivery.start"), token=CARD_TOKEN)
        self.assertEqual(result, 200)
        self.assertIn(rejected["ack"]["toast"]["type"], {"warning", "error"})
        self.duty.set_state.assert_not_called()

    def test_duplicate_owner_posts_do_not_send_another_card_and_health_hides_task(self):
        self.create_card()
        _, reply = self.owner_request()
        self.assertEqual(reply, {"accepted": False, "code": "duplicate"})
        self.transport.send_card.assert_called_once()
        status, body = self.request(self.port, "/health", method="GET")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIs(data["ok"], True)
        self.assertGreaterEqual(data["counts"]["duplicate"], 1)
        for private in (ORIGINAL, OWNER, CHAT, APP, CARD_TOKEN, OWNER_TOKEN, HOST_TOKEN):
            self.assertNotIn(private, body.decode("utf-8"))

    def test_in_flight_duplicate_never_runs_another_lookup_or_send(self):
        sending = Event()
        release = Event()

        def delayed_send(_card, _message_id):
            sending.set()
            if not release.wait(2):
                raise RuntimeError("synthetic send did not get released")
            return CARD

        self.transport.send_card.side_effect = delayed_send
        with ThreadPoolExecutor(max_workers=1) as executor:
            original = executor.submit(self.owner_request)
            try:
                self.assertTrue(sending.wait(1))
                status, duplicate = self.owner_request()
                self.assertEqual(status, 200)
                self.assertEqual(duplicate, {"accepted": False, "code": "duplicate"})
                self.transport.lookup.assert_called_once_with(REFERENCE)
                self.transport.send_card.assert_called_once()
            finally:
                release.set()
            self.assertEqual(original.result(timeout=2), (200, {"accepted": True}))


if __name__ == "__main__":
    unittest.main()
