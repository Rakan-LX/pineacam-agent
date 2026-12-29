#!/usr/bin/env python3
"""BotMux Remote Runner v1 entry point for the notification bot.

This program runs only as a dedicated BotMux provider. The host process and
its stdin are the trusted boundary. The local delivery service independently
checks the paired owner and obtains the original Feishu message using its ID.
"""

from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import re
import stat
import sys


PROTOCOL = "botmux.remote-runner"
VERSION = 1
PROVIDER = "pineacam-delivery"
CAPABILITIES = ("start", "resume", "turn", "cancel", "detach", "reattach", "status")
MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_RESPONSE_BYTES = 4096
REQUEST_TIMEOUT = 18
_OWNER_MESSAGE = "/v1/owner-message"
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_LARK_ID_BODY = re.compile(r"[A-Za-z0-9_-]{1,160}")
_TOKEN = re.compile(rb"[A-Za-z0-9._~+/-]+={0,2}")
_MESSAGES = {
    "forbidden": "请在已配对主人的私聊中下发快递任务。",
    "unavailable": "快递任务服务暂不可用，请稍后查看任务状态。",
    "unsupported": "请说明是送件还是取件，并写清包裹位置。取件还需提供手机尾号和取件码，各四位。值守请使用任务卡片。",
    "expired": "这条任务消息已过期，请重新发送。",
    "send_failed": "未能确认任务卡片已送达，请稍后查看任务状态。",
}


def _matching(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _lark_id(value, prefix):
    return isinstance(value, str) and value.startswith(prefix) and _matching(value[len(prefix):], _LARK_ID_BODY)


@dataclass(frozen=True)
class HostContext:
    session_id: str
    chat_type: str
    chat_id: str
    app_id: str

    @classmethod
    def from_env(cls, env):
        session_id = env.get("BOTMUX_SESSION_ID")
        chat_type = env.get("BOTMUX_CHAT_TYPE")
        chat_id = env.get("BOTMUX_CHAT_ID")
        app_id = env.get("BOTMUX_LARK_APP_ID")
        if (
            not _matching(session_id, _SESSION_ID) or chat_type != "p2p"
            or not _lark_id(chat_id, "oc_") or not _lark_id(app_id, "cli_")
        ):
            raise ValueError("需要 BotMux 提供已授权的飞书私聊会话。")
        return cls(session_id, chat_type, chat_id, app_id)


def _read_token(path):
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "geteuid"):
        raise ValueError("Protected token files require POSIX file permissions.")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        info = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
            or info.st_mode & 0o027 or not 0 < info.st_size <= 512
        ):
            raise ValueError("Invalid delivery service token file.")
        token = source.read(513).rstrip(b"\r\n")
        if len(token) > 512 or not _TOKEN.fullmatch(token):
            raise ValueError("Invalid delivery service token.")
        return token.decode("ascii")


class LoopbackClient:
    def __init__(self, port, token_file, *, connection_factory=http.client.HTTPConnection, token_reader=_read_token):
        self._port = int(port)
        self._token_file = Path(token_file)
        if not 1 <= self._port <= 65535 or not self._token_file.is_absolute():
            raise ValueError("Delivery service requires a local port and absolute token path.")
        self._connect = connection_factory
        self._read_token = token_reader

    def submit(self, payload):
        """Return None for acceptance or the stable business rejection code."""
        try:
            token = self._read_token(self._token_file)
            connection = self._connect("127.0.0.1", self._port, timeout=REQUEST_TIMEOUT)
            try:
                connection.request("POST", _OWNER_MESSAGE, json.dumps(payload).encode("ascii"), {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                })
                response = connection.getresponse()
                if response.status != 200 and not 400 <= response.status <= 599:
                    return "unavailable"
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    return "unavailable"
                result = json.loads(raw.decode("utf-8"))
            finally:
                connection.close()
        except (OSError, ValueError, http.client.HTTPException, RecursionError):
            return "unavailable"
        if not isinstance(result, dict):
            return "unavailable"
        if response.status == 200 and result.get("accepted") is True:
            return None
        code = result.get("code")
        if result.get("accepted") is False and isinstance(code, str) and (
            code in _MESSAGES or code == "duplicate"
        ):
            return code
        return "unavailable"


def _frame(event, **fields):
    return {"protocol": PROTOCOL, "version": VERSION, "type": event, **fields}


def _failure(request_id, code, message, *, turn_id=None):
    fields = {"requestId": request_id, "code": code, "message": message, "status": "failed", "retryable": False}
    if turn_id is not None:
        fields["turnId"] = turn_id
    return _frame("failure", **fields)


class DeliveryRunner:
    provider = PROVIDER
    session_prefix = "delivery"

    def __init__(self, context: HostContext, *, submit):
        self._context = context
        self._submit = submit
        self._hello = False
        self._status = "starting"
        self._close_only = False
        self._state = None

    def run(self, command):
        if not isinstance(command, dict) or not _matching(command.get("requestId"), _REQUEST_ID):
            raise ValueError("Invalid Remote Runner command.")
        request_id = command["requestId"]
        if command.get("protocol") != PROTOCOL or type(command.get("version")) is not int or command["version"] != VERSION:
            yield _failure(request_id, "protocol_mismatch", "BotMux 协议版本不匹配。")
            return
        kind = command.get("type")
        if kind == "hello":
            required = command.get("requiredCapabilities")
            if (
                self._hello or command.get("sessionId") != self._context.session_id
                or not isinstance(required, list) or any(capability not in CAPABILITIES for capability in required)
            ):
                yield _failure(request_id, "invalid_hello", "快递任务入口无法验证 BotMux 会话。")
                return
            self._hello = True
            yield _frame("hello", requestId=request_id, provider=self.provider, capabilities=list(CAPABILITIES))
            return
        if not self._hello:
            yield _failure(request_id, "not_ready", "快递任务入口尚未连接到 BotMux。")
            return
        if kind in ("start", "resume"):
            try:
                self._open(command)
            except ValueError:
                yield _failure(request_id, "invalid_session", "快递任务入口无法打开这个 BotMux 会话。")
                return
            yield _frame("ready", requestId=request_id, state=dict(self._state))
        elif kind == "turn":
            yield from self._turn(command)
        elif kind == "status":
            yield self._status_frame(request_id)
        else:
            transition = {
                ("ready", "detach"): "detached",
                ("detached", "reattach"): "ready",
                ("ready", "cancel"): "closed",
                ("detached", "cancel"): "closed",
                ("closed", "cancel"): "closed",
            }.get((self._status, kind)) if isinstance(kind, str) else None
            if transition is None:
                yield _failure(request_id, "invalid_command", "当前会话无法处理该操作。")
                return
            self._status = transition
            yield self._status_frame(request_id)

    def _open(self, command):
        if (
            self._status != "starting" or command.get("sessionId") != self._context.session_id
            or not isinstance(command.get("cwd"), str) or not command["cwd"]
        ):
            raise ValueError("Invalid provider startup.")
        generation = 1
        session_key = f"{self.session_prefix}:{self._context.session_id}"
        if command["type"] == "resume":
            state = command.get("state")
            mode = command.get("resumeMode", "reattach")
            if (
                not isinstance(state, dict) or type(state.get("version")) is not int or state["version"] != VERSION
                or state.get("provider") != self.provider or state.get("remoteSessionId") != session_key
                or type(state.get("generation")) is not int or not 1 <= state["generation"] < 2**53 - 1
                or mode not in ("reattach", "rebuild", "close-control")
            ):
                raise ValueError("Invalid provider resume state.")
            generation = state["generation"] + (mode == "rebuild")
            self._close_only = mode == "close-control"
        self._state = {"version": VERSION, "provider": self.provider, "generation": generation, "remoteSessionId": session_key}
        self._status = "ready"

    def _status_frame(self, request_id):
        fields = {"state": dict(self._state)} if self._state is not None else {}
        return _frame("status", requestId=request_id, status=self._status, **fields)

    def _owner_reference(self, command):
        turn_id = command.get("turnId")
        caller = command.get("trustedCaller")
        attempt = command.get("dispatchAttempt", 1)
        context = self._context
        if (
            context.chat_type != "p2p" or not _lark_id(context.chat_id, "oc_")
            or not _lark_id(context.app_id, "cli_") or not _lark_id(turn_id, "om_")
            or not isinstance(caller, dict) or caller.get("senderType") != "user"
            or caller.get("requestLarkAppId") != context.app_id
            or not _lark_id(caller.get("requestUserOpenId"), "ou_")
            or any(field in caller for field in ("source", "taskId", "taskContinuation", "botOwner"))
            or type(attempt) is not int or attempt != 1
        ):
            return None
        return {
            "message_id": turn_id, "chat_id": context.chat_id,
            "sender_id": caller["requestUserOpenId"], "app_id": context.app_id,
        }

    def _turn(self, command):
        request_id = command["requestId"]
        turn_id = command.get("turnId")
        correlated_id = turn_id if _matching(turn_id, _SESSION_ID) else None
        if self._status != "ready" or self._close_only:
            yield _failure(request_id, "not_ready", "快递任务入口尚未就绪。", turn_id=correlated_id)
            return
        reference = self._owner_reference(command)
        if reference is None:
            yield _failure(request_id, "forbidden", _MESSAGES["forbidden"], turn_id=correlated_id)
            return
        self._status = "busy"
        try:
            yield self._status_frame(request_id)
            code = self._submit(reference)
        finally:
            self._status = "ready"
        if code in (None, "duplicate"):
            yield _frame("final", turnId=turn_id, content="", state=dict(self._state))
        else:
            if not isinstance(code, str) or code not in _MESSAGES:
                code = "unavailable"
            yield _failure(request_id, code, _MESSAGES[code], turn_id=turn_id)


def serve(source, destination, runner):
    """Run the BotMux JSONL channel over binary stdin and stdout."""
    while line := source.readline(MAX_FRAME_BYTES + 2):
        if len(line.rstrip(b"\r\n")) > MAX_FRAME_BYTES:
            raise ValueError("BotMux protocol frame is too large.")
        command = json.loads(line.decode("utf-8"))
        for event in runner.run(command):
            payload = json.dumps(event, ensure_ascii=False).encode("utf-8")
            destination.write(payload + b"\n")
            destination.flush()


def main():
    try:
        context = HostContext.from_env(os.environ)
        client = LoopbackClient(os.environ["DELIVERY_BOTMUX_PORT"], os.environ["DELIVERY_BOTMUX_TOKEN_FILE"])
        serve(sys.stdin.buffer, sys.stdout.buffer, DeliveryRunner(context, submit=client.submit))
    except (OSError, ValueError, KeyError, RecursionError):
        print("快递任务入口未能启动，或 BotMux 协议连接已中断。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
