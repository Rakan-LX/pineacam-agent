"""Exercise Remote Runner v1 frames in memory with synthetic Feishu inputs.

Run with --demo for protocol frames, --emit-card for the Feishu fixture,
--emit-exchange for three consecutive card callbacks, or --fixture-stdio to
feed protocol commands for the same single synthetic message. This script never
reads Botmux configuration, runs a command or sends messages. Remote Runner v1
final.content carries text. The probe simulates verified message lookup and
raw-card delivery separately.
"""

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re
from secrets import token_urlsafe
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.probe_botmux_delivery import (
    ACTION_STANDBY, ACTION_START, ACTION_STOP, BEIJING, DeliveryProbe, OwnerBinding,
    _fixture_click,
)


PROTOCOL = "botmux.remote-runner"
VERSION = 1
PROVIDER = "delivery-offline"
CAPABILITIES = ("start", "turn", "status")
MAX_FRAME_BYTES = 4 * 1024 * 1024
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_PREFIX_TAGS = (
    "botmux_routing", "botmux_builtin_skills", "identity", "role", "botmux_credentials",
    "session_id", "summary_memory", "botmux_response_style", "botmux_formatting",
    "whiteboard", "chat_context_policy", "chat_context",
)
_SUFFIX_TAGS = ("sender", "available_bots", "botmux_skills")
_META_OPEN = re.compile(r'<([a-z_]+)(?: [a-z_]+="[^"<>\r\n]*")*>')
_SENDER = re.compile(r'<sender type="user" open_id="(ou_[A-Za-z0-9_-]+)"'
                     r'(?: name="[^"<>\r\n]*")?(?: email="[^"<>\r\n]*")? />')
_RESERVED_TAG = re.compile(r"</?(?:" + "|".join((*_PREFIX_TAGS, "user_message", *_SUFFIX_TAGS))
                           + r")(?=[\s/>])", re.IGNORECASE)


@dataclass(frozen=True)
class VerifiedMessage:
    """Out-of-band result of the host's trusted Feishu message verification."""

    chat_id: str
    chat_type: str
    message_id: str
    sender_id: str
    app_id: str
    created_at: float
    text: str


def _frame(event, **fields):
    return {"protocol": PROTOCOL, "version": VERSION, "type": event, **fields}


def _identifier(value, pattern=_ID):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _failure(request_id, code, message, *, turn_id=None):
    fields = {"code": code, "message": message, "status": "failed", "retryable": False}
    if request_id is not None:
        fields["requestId"] = request_id
    if turn_id is not None:
        fields["turnId"] = turn_id
    return _frame("failure", **fields)


def _metadata_matches(value, tags, session_id, sender_id):
    """Recognize this probe's opening DM envelope blocks in host order."""
    seen_session = False
    for tag in tags:
        start = f"<{tag}"
        if not value.startswith(start):
            continue
        current, separator, remainder = value.partition("\n\n") if tag == "sender" else (value, "", "")
        if tag == "sender":
            match = _SENDER.fullmatch(current)
            if match is None or match[1] != sender_id:
                return False
        else:
            opening = _META_OPEN.match(current)
            if opening is None or opening[1] != tag:
                return False
            end = f"</{tag}>"
            body, closing, tail = current[opening.end():].partition(end)
            if not closing or _RESERVED_TAG.search(body):
                return False
            separator, remainder = tail[:2], tail[2:]
            if tag == "session_id":
                if opening[0] != "<session_id>" or body != session_id:
                    return False
                seen_session = True
        if separator and (separator != "\n\n" or not remainder):
            return False
        value = remainder
    return not value and ("session_id" not in tags or seen_session)


def _matches_message(content, message, session_id):
    if not isinstance(content, str) or not isinstance(message.text, str) or _RESERVED_TAG.search(message.text):
        return False
    if content == message.text:
        return True
    # Compare the entire expected block to the independently verified message.
    # Metadata is only shape-checked. The task always uses message.text.
    block = f"<user_message>\n{message.text}\n</user_message>"
    prefix, observed, suffix = content.partition(block)
    return (
        bool(observed) and prefix.endswith("\n\n")
        and _metadata_matches(prefix[:-2], _PREFIX_TAGS, session_id, message.sender_id)
        and (not suffix or (
            suffix.startswith("\n\n") and bool(suffix[2:])
            and _metadata_matches(suffix[2:], _SUFFIX_TAGS, session_id, message.sender_id)
        ))
    )


class DeliveryRunner:
    def __init__(self, probe: DeliveryProbe, *, app_id: str):
        self._probe = probe
        self._app_id = app_id
        self._status = "starting"
        self._session_id = None
        self._state = None
        self.card = None

    def run(self, command, *, trusted_host: bool, verified_message: VerifiedMessage | None = None):
        """Yield provider frames in order. Only the fixture harness supplies trust."""
        if (
            trusted_host is not True or not isinstance(command, dict)
            or not _identifier(command.get("requestId"), _REQUEST_ID)
        ):
            return
        request_id = command["requestId"]
        if (
            command.get("protocol") != PROTOCOL or type(command.get("version")) is not int
            or command["version"] != VERSION
        ):
            yield _failure(request_id, "protocol_mismatch", "Expected Remote Runner v1.")
            return
        command_type = command.get("type")
        if command_type == "hello":
            session_id = command.get("sessionId")
            required = command.get("requiredCapabilities")
            if (
                self._session_id is not None or not _identifier(session_id)
                or not isinstance(required, list)
                or any(capability not in CAPABILITIES for capability in required)
            ):
                yield _failure(request_id, "invalid_hello", "Unsupported fixture handshake.")
                return
            self._session_id = session_id
            yield _frame("hello", requestId=request_id, provider=PROVIDER, capabilities=list(CAPABILITIES))
        elif command_type == "start":
            if (
                self._session_id is None or command.get("sessionId") != self._session_id
                or not isinstance(command.get("cwd"), str) or not command["cwd"]
                or self._state is not None
            ):
                yield _failure(request_id, "invalid_start", "Complete the fixture handshake first.")
                return
            self._state = {
                "version": VERSION, "provider": PROVIDER, "generation": 1,
                "remoteSessionId": f"delivery:{token_urlsafe(12)}",
            }
            self._status = "ready"
            yield _frame("ready", requestId=request_id, state=dict(self._state))
        elif command_type == "status":
            yield self._status_frame(request_id)
        elif command_type == "turn":
            yield from self._turn(command, verified_message)
        else:
            yield _failure(request_id, "unsupported_command", "Unsupported fixture command.")

    def _status_frame(self, request_id):
        fields = {"state": dict(self._state)} if self._state is not None else {}
        return _frame("status", requestId=request_id, status=self._status, **fields)

    def _turn(self, command, message):
        request_id = command["requestId"]
        turn_id = command.get("turnId")
        if self._status != "ready":
            yield _failure(request_id, "not_ready", "Fixture runner is not ready.")
            return
        self.card = None
        if not self._permits(command, message):
            yield _failure(
                request_id, "unverified_message", "需要一条来自配对主人私聊的已验证消息。",
                turn_id=turn_id if _identifier(turn_id) else None,
            )
            return
        self._status = "busy"
        try:
            yield self._status_frame(request_id)
            result = self._probe.submit_message({
                "larkAppId": message.app_id, "chatId": message.chat_id, "chatType": message.chat_type,
                "senderOpenId": message.sender_id, "senderType": "user", "msgType": "text",
                "messageId": message.message_id, "ts": message.created_at, "content": message.text,
            }, trusted=True).get("reply", {})
            self.card = result.get("card")
            if self.card is None and "text" not in result:
                terminal = _failure(
                    request_id, "not_applied", "任务消息已过期或已处理。", turn_id=turn_id,
                )
            else:
                content = "已保存快递接待任务。" if self.card else result["text"]
                terminal = _frame("final", turnId=turn_id, content=content, state=dict(self._state))
        finally:
            self._status = "ready"
        yield terminal

    def _permits(self, command, message):
        caller = command.get("trustedCaller")
        binding = self._probe.permissions.binding
        attempt = command.get("dispatchAttempt", 1)
        return (
            isinstance(caller, dict) and isinstance(message, VerifiedMessage)
            and caller.get("senderType") == "user"
            and caller.get("requestLarkAppId") == message.app_id == self._app_id
            and caller.get("requestUserOpenId") == message.sender_id == binding.sender_id
            and message.chat_type == "p2p" and message.chat_id == binding.chat_id
            and "source" not in caller and "taskId" not in caller
            and type(attempt) is int and attempt == 1
            and _identifier(command.get("turnId"))
            and message.message_id == command["turnId"]
            and _matches_message(command.get("content"), message, self._session_id)
        )


def _write_frame(payload):
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8"))
    sys.stdout.buffer.flush()


def _fixture_stdio(runner, message):
    # This fixture supplies the independent verified message out of band. The
    # stdin client can only match it, and cannot supply or override its fields.
    while line := sys.stdin.buffer.readline(MAX_FRAME_BYTES + 2):
        if len(line.rstrip(b"\r\n")) > MAX_FRAME_BYTES:
            raise SystemExit("Offline fixture received an oversized protocol frame.")
        try:
            command = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise SystemExit("Offline fixture received an invalid UTF-8 JSON frame.") from None
        for frame in runner.run(command, trusted_host=True, verified_message=message):
            _write_frame(frame)


def _fixture_exchange(probe, card, message, authorization):
    message_id = "om_offline_card"
    items = []
    for action, event_id in (
        (ACTION_STANDBY, "offline-card-standby"),
        (ACTION_START, "offline-card-start"),
        (ACTION_STOP, "offline-card-stop"),
    ):
        request = _fixture_click(card, action, probe.permissions.binding, message.app_id, message_id)
        request["eventId"] = event_id
        if action == ACTION_STANDBY:
            nonce = request["action"]["value"]["nonce"]
            if not probe.bind_card(message_id, nonce=nonce):
                raise RuntimeError("Could not bind the offline card receipt.")
        response = probe.handle_card(request, authorization=authorization)
        assert response["ack"]["toast"]["type"] == "success"
        assert probe.duty.active == (action == ACTION_START)
        items.append({"card": card, "request": request, "response": response})
        card = response["ack"]["card"]
    return items


def _main(mode):
    now = datetime(2026, 12, 22, 12, 0, tzinfo=BEIJING).timestamp()
    message = VerifiedMessage(
        "oc_offline_p2p", "p2p", "om_offline_turn", "ou_offline_owner",
        "cli_offline_notification", now,
        "今天有快递送来，请让快递员放在门口的置物凳上，放置后核实位置。",
    )
    binding = OwnerBinding(message.sender_id, message.chat_id)
    token = "offline-fixture-token"
    with DeliveryProbe(binding, message.app_id, token, clock=lambda: now) as probe:
        runner = DeliveryRunner(probe, app_id=message.app_id)
        if mode == "--fixture-stdio":
            _fixture_stdio(runner, message)
            return
        commands = (
            _frame("hello", requestId="h1", sessionId="fixture", requiredCapabilities=list(CAPABILITIES)),
            _frame("start", requestId="s1", sessionId="fixture", cwd="."),
            _frame("turn", requestId="t1", turnId=message.message_id, content=message.text, trustedCaller={
                "requestUserOpenId": message.sender_id,
                "requestLarkAppId": message.app_id,
                "senderType": "user",
            }),
            _frame("status", requestId="status1"),
        )
        frames = [
            event for command in commands
            for event in runner.run(command, trusted_host=True, verified_message=message)
        ]
        assert [frame["type"] for frame in frames] == ["hello", "ready", "status", "final", "status"]
        assert frames[2]["status"] == "busy" and frames[-1]["status"] == "ready"
        assert runner.card["schema"] == "2.0"
        if mode == "--emit-exchange":
            _write_frame(_fixture_exchange(probe, runner.card, message, f"Bearer {token}"))
            return
        payloads = [runner.card] if mode == "--emit-card" else frames
        for payload in payloads:
            _write_frame(payload)


if __name__ == "__main__":
    options = ("--demo", "--emit-card", "--emit-exchange", "--fixture-stdio")
    if len(sys.argv) > 2 or (len(sys.argv) == 2 and sys.argv[1] not in options):
        raise SystemExit(f"Usage: python tests/probe_botmux_runner.py [{'|'.join(options)}]")
    _main(sys.argv[1] if len(sys.argv) == 2 else "--demo")
