"""Fetch delivery messages and send task cards through the paired Feishu app."""

import json
from pathlib import Path
import subprocess
import time
from collections import deque
from threading import Lock
from uuid import NAMESPACE_URL, uuid5

from tools.delivery_inbox import _CLI, _MAX_JSON, _TIMEOUT, _event, _local_time, _read_json
from tools.feishu import _binding_valid, _is_id, _json


_MESSAGES = "/open-apis/im/v1/messages"
_REFERENCE_FIELDS = {"app_id", "chat_id", "message_id", "sender_id"}
_MAX_OWNER_TEXT = 256
_MAX_MESSAGE_AGE = 300


def _response_data(result):
    if result.returncode or not 0 < len(result.stdout) <= _MAX_JSON:
        raise ValueError("Feishu request failed")
    response = json.loads(result.stdout)
    if "ok" in response:
        if response["ok"] is not True:
            raise ValueError("Feishu CLI rejected the request")
        response = response["data"]
    if "code" in response:
        if type(response["code"]) is not int or response["code"] != 0:
            raise ValueError("Feishu rejected the request")
        response = response["data"]
    if not isinstance(response, dict):
        raise ValueError("Invalid Feishu response")
    return response


class FeishuCardTransport:
    def __init__(self, binding, app_id, *, run=subprocess.run, clock=time.time, profile_home="/root"):
        if not _binding_valid(binding) or not _is_id(app_id, "cli_"):
            raise ValueError("Expected a paired Feishu owner and application")
        self._binding = binding
        self._app_id = app_id
        self._profile_home = Path(profile_home)
        if not self._profile_home.is_absolute():
            raise ValueError("Expected an absolute Feishu profile home")
        self._clock = clock
        self._run = run
        self._receipts = deque(maxlen=8)
        self._receipt_lock = Lock()

    def _request(self, verb, path, *args, body=None, authorize=None):
        profile = _read_json(self._profile_home / ".lark-cli" / "config.json")
        apps = profile["apps"]
        if not isinstance(apps, list) or len(apps) != 1 or apps[0]["appId"] != self._app_id:
            raise ValueError("Feishu profile mismatch")
        source = {"stdin": subprocess.DEVNULL} if body is None else {"input": body}
        if authorize is not None and authorize() is not True:
            raise ValueError("Feishu delivery authorization is no longer current")
        return _response_data(self._run(
            [_CLI, "api", verb, path, *args, "--as", "bot"],
            env={"HOME": str(self._profile_home), "LANG": "C.UTF-8",
                 "PATH": "/usr/local/bin:/usr/bin:/bin", "NO_COLOR": "1"},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=_TIMEOUT, check=False,
            **source,
        ))

    def lookup(self, ref):
        """Return the verified original message, or None if it cannot be trusted."""
        if (
            not isinstance(ref, dict) or ref.keys() != _REFERENCE_FIELDS
            or ref["app_id"] != self._app_id or ref["chat_id"] != self._binding.chat_id
            or ref["sender_id"] != self._binding.sender_id or not _is_id(ref["message_id"], "om_")
        ):
            return None
        message_id = ref["message_id"]
        try:
            items = self._request("GET", f"{_MESSAGES}/{message_id}")["items"]
            if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
                return None
            item = items[0]
            if item.get("deleted") is not False or item.get("updated") is not False:
                return None
            stamp = item.get("create_time")
            if isinstance(stamp, str) and stamp.isascii() and stamp.isdecimal() and len(stamp) <= 16:
                stamp = int(stamp)
            if type(stamp) is not int or not 0 < stamp < 10**16:
                return None
            event = _event(item, message_id, stamp)
            # GET may omit chat_type. The exact locally paired chat is the private-chat anchor.
            if (
                event is None or event["chat_id"] != self._binding.chat_id or event["chat_type"] != "p2p"
                or event["sender_id"] != self._binding.sender_id or event["sender_type"] != "user"
            ):
                return None
            created = stamp / 1000
            now = self._clock()
            if not 0 <= now - created < _MAX_MESSAGE_AGE or _local_time(now).date() != _local_time(created).date():
                return None
            content = event["content"]
            if not isinstance(content, str) or not content.strip() or len(content) > _MAX_OWNER_TEXT or "\x00" in content:
                return None
            content.encode("utf-8")
        except Exception:
            return None
        return {
            "larkAppId": self._app_id, "chatId": self._binding.chat_id, "chatType": "p2p",
            "senderOpenId": self._binding.sender_id, "senderType": "user", "msgType": "text",
            "messageId": message_id, "ts": created, "content": content,
        }

    def send_card(self, card, message_id):
        """Send one card to the paired owner and return its confirmed message ID."""
        if not isinstance(card, dict) or not card or not _is_id(message_id, "om_"):
            return None
        identity = _json([self._app_id, self._binding.chat_id, self._binding.sender_id, message_id])
        try:
            result = self._send("interactive", card, "delivery-card", identity)
        except Exception:
            return None
        card_id = result.get("message_id")
        if (
            not _is_id(card_id, "om_") or card_id == message_id
            or result.get("chat_id", self._binding.chat_id) != self._binding.chat_id
        ):
            return None
        with self._receipt_lock:
            self._receipts.append(card_id)
        return card_id

    def _send(self, msg_type, content, purpose, identity, *, authorize=None):
        request_id = str(uuid5(NAMESPACE_URL, f"pineacam-door/{purpose}/" + identity))
        body = _json({
            "receive_id": self._binding.sender_id, "msg_type": msg_type,
            "content": json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
            "uuid": request_id,
        }).encode("utf-8")
        if len(body) > _MAX_JSON:
            raise ValueError("Feishu message is too large")
        return self._request(
            "POST", _MESSAGES, "--params", '{"receive_id_type":"open_id"}',
            "--data", "-", body=body, authorize=authorize,
        )

    def send_duty_end(self, message_id, run_id, text, *, authorize):
        """Send one text-only result to the original card's paired private chat."""
        if (
            not _is_id(message_id, "om_") or not _is_id(run_id, "") or not callable(authorize)
            or not isinstance(text, str) or not 0 < len(text) <= 256
        ):
            return False
        with self._receipt_lock:
            if message_id not in self._receipts:
                return False
        identity = _json([self._app_id, self._binding.chat_id, self._binding.sender_id, message_id, run_id])
        try:
            result = self._send("text", {"text": text}, "delivery-end", identity, authorize=authorize)
            sent_id = result.get("message_id")
            return (
                _is_id(sent_id, "om_") and sent_id != message_id
                and result.get("chat_id") == self._binding.chat_id
            )
        except Exception:
            return False

    def update_card(self, message_id, card):
        """Patch only a card this instance delivered to the paired owner."""
        if not _is_id(message_id, "om_") or not isinstance(card, dict) or not card:
            return False
        with self._receipt_lock:
            if message_id not in self._receipts:
                return False
        try:
            body = _json({"content": json.dumps(
                card, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
            )}).encode("utf-8")
            if len(body) > _MAX_JSON:
                return False
            result = self._request(
                "PATCH", f"{_MESSAGES}/{message_id}", "--data", "-", body=body,
            )
            return (
                result.get("message_id", message_id) == message_id
                and result.get("chat_id", self._binding.chat_id) == self._binding.chat_id
            )
        except Exception:
            return False
