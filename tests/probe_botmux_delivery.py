"""Offline Botmux delivery probe. Run with Python; --emit-card prints fixture JSON.

The ordinary-message adapter assumes a verified, normalized private message.
Botmux prompt.submit can deny submission to the CLI, but its response cannot
send a plugin card. There is no Feishu connection, listener or CLI in this probe.
The Botmux card handler and delivery confirmation are called in memory.
"""

from datetime import datetime
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.permissions import OwnerBinding
from tools.delivery_cards import (
    ACTION_STANDBY, ACTION_START, ACTION_STOP, BEIJING, CARD_TTL, MESSAGE_TTL,
    SCHEMA_VERSION, TASK_ID, DeliveryCards,
)


class FakeDuty:
    """Represent the device controller without spawning a process."""

    def __init__(self):
        self.active = False

    def set_state(self, task, active):
        self.active = active

    def read_state(self, task):
        return self.active


class DeliveryProbe(DeliveryCards):
    def __init__(self, binding, app_id, host_token, *, clock, duty=None):
        from tests.test_delivery_cards_live import card_intent_fixture

        super().__init__(
            binding, app_id, host_token, clock=clock,
            intent_model=card_intent_fixture,
            duty=FakeDuty() if duty is None else duty, store_path=":memory:",
        )


def _fixture_click(card, action, binding, app_id, message_id):
    buttons = card["body"]["elements"]
    value = next(
        element["behaviors"][0]["value"] for element in buttons
        if element["tag"] == "button" and element["behaviors"][0]["value"]["action"] == action
    )
    return {
        "schemaVersion": SCHEMA_VERSION,
        "eventId": None,
        "larkAppId": app_id,
        "context": {"open_chat_id": binding.chat_id, "open_message_id": message_id},
        "operator": {"open_id": binding.sender_id},
        "privileges": {"canOperate": True, "canTalk": True},
        "actionName": action,
        "action": {"name": None, "value": value, "option": None, "formValue": {}},
    }


def _main(emit_card):
    now = datetime(2026, 12, 22, 12, 0, tzinfo=BEIJING).timestamp()
    binding = OwnerBinding("ou_offline_owner", "oc_offline_p2p")
    app_id = "cli_offline_notification"
    token = "offline-fixture-token"
    message_id = "om_offline_card"
    with DeliveryProbe(binding, app_id, token, clock=lambda: now) as probe:
        event = {
            "larkAppId": app_id, "chatId": binding.chat_id, "chatType": "p2p",
            "senderOpenId": binding.sender_id, "senderType": "user", "msgType": "text",
            "messageId": "om_offline_message", "ts": now,
            "content": "今天有快递送来，请让快递员放在门口的置物凳上，放置后核实位置。",
        }
        card = probe.submit_message(event, trusted=True)["reply"]["card"]
        if emit_card:
            # Use UTF-8 even when stdout is redirected on Windows.
            sys.stdout.buffer.write((json.dumps(card, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            return
        standby = _fixture_click(card, ACTION_STANDBY, binding, app_id, message_id)
        assert probe.bind_card(message_id, nonce=standby["action"]["value"]["nonce"])
        auth = f"Bearer {token}"
        ack = probe.handle_card(standby, authorization=auth)["ack"]
        assert ack["toast"]["type"] == "success"
        assert not probe.duty.active
        start = _fixture_click(ack["card"], ACTION_START, binding, app_id, message_id)
        ack = probe.handle_card(start, authorization=auth)["ack"]
        assert ack["toast"]["type"] == "success"
        assert probe.duty.active
        assert probe.handle_card(start, authorization=auth)["ack"]["toast"]["type"] == "warning"
        stop = _fixture_click(ack["card"], ACTION_STOP, binding, app_id, message_id)
        ack = probe.handle_card(stop, authorization=auth)["ack"]
        assert ack["toast"]["type"] == "success"
        assert not probe.duty.active
        assert probe.permissions.get(TASK_ID).text == event["content"]
    print("Offline probe passed: submit, standby, start, reject replay, stop and preserve task.")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--emit-card"]):
        raise SystemExit("Usage: python tests/probe_botmux_delivery.py [--emit-card]")
    _main("--emit-card" in sys.argv)
