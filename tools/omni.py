"""MiniCPM-o 5.5 semantic-v5 video sessions for the device's I/O worker."""

import argparse
import base64
from contextlib import contextmanager, nullcontext
import math
from pathlib import Path
from socket import SHUT_RDWR
from threading import Condition, Thread
import time

from core.models import MAPError, _encode, _json_object, _read_key
from native.busy import BusyLease
from native.camera.agent import _valid_jpeg
from tools.speech import ASR_RATE, DEFAULT_KEY_FILE, MAX_PLAYBACK_SECONDS, TTS_RATE, _MAX_LINE


OMNI_MODEL = "MiniCPM-o-5.5"
OMNI_URL = f"wss://api.modelbest.cn/v1/realtime?model={OMNI_MODEL}&mode=video&ref_audio_lang=zh"
UNIT_SECONDS = 1
UNIT_BYTES = ASR_RATE * UNIT_SECONDS * 2
_MODEL_OUTPUT_RATE = 24_000
_MAX_PLAYBACK_BYTES = TTS_RATE * MAX_PLAYBACK_SECONDS * 2
_MAX_INSTRUCTIONS = 16_384
_MAX_TOOL_MESSAGE = 4096
_MAX_INIT = 128 * 1024
_WRITE_POLL = .025


@contextmanager
def _socket(url, *, headers, timeout):
    if url != OMNI_URL:
        raise MAPError("endpoint")
    from websockets.exceptions import InvalidStatus, WebSocketException
    from websockets.sync.client import connect

    try:
        with connect(
            url, additional_headers=headers, open_timeout=min(5, timeout),
            close_timeout=1, proxy=None, max_size=_MAX_LINE,
        ) as ws:
            yield ws
    except InvalidStatus as exc:
        raise MAPError("omni_http", exc.response.status_code) from None
    except TimeoutError:
        raise MAPError("timeout") from None
    except (OSError, WebSocketException):
        raise MAPError("omni_transport") from None


def _audio_input(pcm16k):
    import numpy as np

    signal = np.frombuffer(pcm16k, dtype="<i2").astype("<f4") / 32768
    return base64.b64encode(signal.tobytes()).decode("ascii")


def _audio_output(encoded, rate, remaining):
    import numpy as np

    if rate != _MODEL_OUTPUT_RATE or not isinstance(encoded, str):
        raise MAPError("omni_audio_format")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise MAPError("omni_audio_format") from None
    if len(data) % 4 or len(data) > remaining:
        raise MAPError("omni_audio_format")
    if not data:
        return b""
    source = np.frombuffer(data, dtype="<f4")
    if not np.isfinite(source).all():
        raise MAPError("omni_audio_format")
    source = np.clip(source, -1, 1)
    # The model emits 24 kHz mono. Interpolate to the speaker's 48 kHz format.
    samples = np.empty(2 * source.size, dtype="f4")
    samples[::2] = source
    samples[1:-1:2] = (source[:-1] + source[1:]) * .5
    samples[-1] = source[-1]
    return np.clip(samples * 32768, -32768, 32767).astype("<i2").tobytes()


class _WriteWatchdog:
    def __init__(self, ws, stop):
        shutdown = getattr(getattr(ws, "socket", None), "shutdown", None)
        # Injected transports can provide an equivalent nonblocking abort.
        self._abort = (lambda: shutdown(SHUT_RDWR)) if callable(shutdown) else getattr(ws, "abort", None)
        self._stop = stop
        self._changed = Condition()
        self._deadline = None
        self._failure = None
        self._done = False
        self._worker = None

    def __enter__(self):
        if callable(self._abort):
            self._worker = Thread(target=self._watch, name="omni-write-watchdog", daemon=True)
            self._worker.start()
        return self

    def __exit__(self, *_):
        with self._changed:
            self._done = True
            self._changed.notify()
        if self._worker is not None:
            self._worker.join()

    def _interrupt(self):
        if callable(self._abort):
            try:
                # The library's close method may wait for the stalled writer's lock.
                self._abort()
            except OSError:
                pass

    def _reason(self, deadline):
        if self._stop is not None and self._stop.is_set():
            return "cancelled"
        if time.monotonic() >= deadline:
            return "timeout"
        return None

    def _watch(self):
        with self._changed:
            while not self._done and self._failure is None:
                if self._deadline is None:
                    self._changed.wait()
                    continue
                reason = self._reason(self._deadline)
                if reason is not None:
                    self._failure = reason
                    break
                self._changed.wait(min(_WRITE_POLL, max(0, self._deadline - time.monotonic())))
            else:
                return
        self._interrupt()

    def check(self):
        with self._changed:
            if self._failure is not None:
                raise MAPError(self._failure)

    def run(self, operation, deadline):
        with self._changed:
            if self._failure is not None:
                raise MAPError(self._failure)
            self._deadline = deadline
            self._changed.notify()
        reason = None
        try:
            reason = self._reason(deadline)
            if reason is None:
                operation()
        finally:
            with self._changed:
                self._deadline = None
                reason = self._failure or reason or self._reason(deadline)
                interrupt = reason is not None and self._failure is None
                self._failure = reason
                self._changed.notify()
            if interrupt:
                self._interrupt()
            if reason is not None:
                raise MAPError(reason) from None


class OmniSession:
    """Open a single cancellable video session from a dedicated I/O worker."""

    def __init__(self, key_file=None, *, ws_connect=None, busy_path=None, timeout=12):
        if (type(timeout) not in (float, int) or not math.isfinite(timeout)
                or not 0 < timeout <= 60):
            raise ValueError("invalid session timeout")
        if ws_connect is not None and not callable(ws_connect):
            raise TypeError("WebSocket transport must be callable")
        if key_file is None and ws_connect is None:
            raise MAPError("key_required")
        self._key = _read_key(key_file) if key_file is not None else None
        self._ws = _socket if ws_connect is None else ws_connect
        self._busy_path = busy_path
        self._timeout = timeout

    @contextmanager
    def connect(self, *, instructions, tools=(), stop=None):
        if (not isinstance(instructions, str) or not 0 < len(instructions.strip()) <= _MAX_INSTRUCTIONS
                or not isinstance(tools, (list, tuple)) or len(tools) > 32):
            raise MAPError("omni_init_format")
        init = _encode({"type": "session.init", "payload": {
            "protocol_version": "5", "input_mode": "omni", "mode": "full_duplex",
            "fc_duplex": True, "generate_audio": True,
            "system": {"segments": [{"kind": "text", "text": instructions}], "tools": list(tools)},
            "config": {"decoding_policy": "constrained_decoding", "non_spoken_scheduling": "quality"},
        }})
        try:
            if len(init.encode("utf-8")) > _MAX_INIT:
                raise MAPError("omni_init_format")
        except UnicodeError:
            raise MAPError("omni_init_format") from None
        if stop is not None and stop.is_set():
            raise MAPError("cancelled")
        headers = {"Authorization": "Bearer " + self._key} if self._key else {}
        lease = BusyLease(self._busy_path) if self._busy_path is not None else nullcontext()
        deadline = time.monotonic() + self._timeout
        with lease, self._ws(OMNI_URL, headers=headers, timeout=self._timeout) as socket:
            with _WriteWatchdog(socket, stop) as writes:
                session = _VideoSession(socket, stop, self._timeout, writes)
                try:
                    initialized = False
                    while time.monotonic() < deadline:
                        event = session.recv(timeout=min(.25, max(0, deadline - time.monotonic())))
                        if event is None:
                            continue
                        if event["type"] == "session.queue_done" and not initialized:
                            session._send(init, deadline=deadline)
                            initialized = True
                        elif event["type"] == "session.created" and initialized:
                            yield session
                            return
                    raise MAPError("timeout")
                finally:
                    session.close()


class _VideoSession:
    def __init__(self, socket, stop, timeout, writes):
        self._socket = socket
        self._stop = stop
        self._timeout = timeout
        self._writes = writes
        self._unit_number = 0
        self._event_number = 0
        self._pending = None
        self._unit_index = None
        self._unit_deadline = None
        self._turn_bytes = 0
        self._turn_ended = False
        self._turn_end_unit = None
        self._closed = False
        self._tool_error_count = 0

    @property
    def tool_error_count(self):
        """Count rejected tool events without retaining their payloads."""
        return self._tool_error_count

    def _check(self):
        if self._stop is not None and self._stop.is_set():
            raise MAPError("cancelled")
        self._writes.check()
        if self._closed:
            raise MAPError("omni_closed")
        if self._unit_deadline is not None and time.monotonic() >= self._unit_deadline:
            raise MAPError("timeout")

    def _send(self, message, *, deadline=None):
        self._check()
        deadline = min(item for item in (
            deadline, self._unit_deadline, time.monotonic() + self._timeout,
        ) if item is not None)
        self._writes.run(lambda: self._socket.send(message), deadline)

    def send_unit(self, pcm16k, jpeg, *, force_listen=False):
        """Send one second of PCM16LE and the 640 × 360 JPEG at that unit's end."""
        self._check()
        if self._pending is not None:
            raise MAPError("omni_unit_pending")
        if not isinstance(pcm16k, bytes) or len(pcm16k) != UNIT_BYTES:
            raise MAPError("audio_format")
        if not _valid_jpeg(jpeg) or type(force_listen) is not bool:
            raise MAPError("omni_unit_format")
        self._unit_number += 1
        input_id = f"unit_{self._unit_number}"
        payload = {
            "input_id": input_id, "audio_base64": _audio_input(pcm16k),
            "sample_rate": ASR_RATE, "video_frames": [base64.b64encode(jpeg).decode("ascii")],
        }
        if force_listen:
            payload["force_listen"] = True
        self._send(_encode({"type": "input.append", "input": payload}))
        self._pending = input_id
        self._unit_deadline = time.monotonic() + self._timeout
        return input_id

    def send_text(self, text):
        if not isinstance(text, str) or not text.strip() or len(text) > _MAX_TOOL_MESSAGE:
            raise MAPError("omni_text_format")
        self._event_number += 1
        event_id = f"event_{self._event_number}"
        self._send(_encode({"type": "input.standalone_event", "content": text, "event_id": event_id}))
        return event_id

    def send_tool_result(self, tool_call_id, content):
        if (not isinstance(tool_call_id, str) or not 0 < len(tool_call_id) <= 128
                or not isinstance(content, str) or len(content) > _MAX_TOOL_MESSAGE):
            raise MAPError("omni_tool_format")
        self._send(_encode({"type": "input.tool_result", "tool_call_id": tool_call_id, "content": content}))

    def recv(self, *, timeout=.05):
        """Receive one event. Spoken deltas include PCM16LE at 48 kHz and text."""
        if (type(timeout) not in (float, int) or not math.isfinite(timeout)
                or not 0 <= timeout <= 60):
            raise ValueError("invalid receive timeout")
        self._check()
        try:
            raw = self._socket.recv(timeout=min(.25, timeout))
        except TimeoutError:
            self._check()
            return None
        self._check()
        if not isinstance(raw, str) or len(raw) > _MAX_LINE:
            raise MAPError("omni_protocol")
        try:
            event = _json_object(raw)
        except (ValueError, RecursionError):
            raise MAPError("omni_protocol") from None
        kind = event.get("type")
        if not isinstance(kind, str):
            raise MAPError("omni_protocol")
        if kind in ("session.closed", "error"):
            self._closed = True
            raise MAPError("omni_rejected" if kind == "error" else "omni_closed")
        if kind == "response.tool_call.done" and "error" in event:
            self._tool_error_count += 1
            return None
        if kind.startswith(("response.think.", "response.non_spoken.")):
            return None
        if kind == "response.unit.started":
            if (self._pending is None or event.get("input_id") != self._pending
                    or type(event.get("unit_index")) is not int):
                raise MAPError("omni_unit_protocol")
            self._unit_index = event["unit_index"]
        elif kind == "response.unit.committed":
            if (self._pending is None or self._unit_index is None
                    or event.get("unit_index") != self._unit_index
                    or event.get("input_id", self._pending) != self._pending):
                raise MAPError("omni_unit_protocol")
            event["input_id"] = self._pending
            self._pending = self._unit_index = self._unit_deadline = None
        elif kind == "response.spoken.delta":
            self._spoken_delta(event)
        elif kind == "response.spoken.end" and event.get("reason") in ("turn_eos", "listen"):
            # Audio can arrive after the text end event and unit commitment.
            self._turn_ended = True
            self._turn_end_unit = event.get("unit_index")
        elif kind == "response.tool_call.done":
            self._tool_call(event)
        return event

    def _spoken_delta(self, event):
        steps = event.get("steps", [])
        if not isinstance(steps, list):
            raise MAPError("omni_protocol")
        parts = []
        for step in steps:
            if not isinstance(step, dict):
                raise MAPError("omni_protocol")
            if step.get("kind") == "text":
                if not isinstance(step.get("text"), str):
                    raise MAPError("omni_protocol")
                parts.append(step["text"])
        event["text"] = "".join(parts)
        unit = event.get("unit_index")
        if self._turn_ended and (event["text"] or (unit is not None and unit != self._turn_end_unit)):
            self._turn_bytes = 0
            self._turn_ended = False
            self._turn_end_unit = None
        audio = event.pop("audio", None)
        event["pcm48"] = b"" if audio is None else _audio_output(
            audio, event.get("sample_rate", _MODEL_OUTPUT_RATE), _MAX_PLAYBACK_BYTES - self._turn_bytes,
        )
        self._turn_bytes += len(event["pcm48"])

    @staticmethod
    def _tool_call(event):
        call = event.get("call")
        if (not isinstance(call, dict) or not isinstance(call.get("name"), str)
                or not call["name"] or not isinstance(event.get("tool_call_id"), str)
                or not 0 < len(event["tool_call_id"]) <= 128):
            raise MAPError("omni_tool_format")
        args = call.get("arguments")
        if isinstance(args, str):
            try:
                args = _json_object(args)
            except (ValueError, RecursionError):
                raise MAPError("omni_tool_format") from None
        if not isinstance(args, dict):
            raise MAPError("omni_tool_format")
        call["arguments"] = args

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                self._writes.run(self._socket.close, time.monotonic() + 1)
            except MAPError:
                # The connection context finishes resource cleanup after shutdown.
                pass


def main(argv=None):
    """Probe the real protocol with a generated image, silence and a test phrase."""
    from native.busy import BUSY_PATH
    from native.camera.jpeg import encode

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--live-map", action="store_true", required=True,
                        help="Submit generated test inputs to ModelBest")
    parser.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    parser.add_argument("--busy-path", type=Path, default=BUSY_PATH)
    args = parser.parse_args(argv)
    try:
        message = "松果语音测试"
        jpeg = encode(bytes(640 * 360 * 3), 640, 360)
        client = OmniSession(args.key_file, busy_path=args.busy_path)
        with client.connect(instructions="请只逐字朗读收到的测试文本。") as session:
            session.send_text(message)
            audio_bytes = 0
            audible = False
            final_text = None
            for _ in range(8):
                session.send_unit(bytes(UNIT_BYTES), jpeg)
                while True:
                    event = session.recv(timeout=.25)
                    if event is None:
                        continue
                    if event["type"] == "response.spoken.delta":
                        pcm = event["pcm48"]
                        audio_bytes += len(pcm)
                        audible = audible or any(pcm)
                    elif event["type"] == "response.spoken.end" and event.get("reason") == "turn_eos":
                        final_text = event.get("full_text") or final_text
                    elif event["type"] == "response.unit.committed":
                        break
                if final_text is not None and audio_bytes:
                    break
            completed = isinstance(final_text, str) and final_text.strip("。！! ") == message and audible
            print(_encode({"model": OMNI_MODEL, "completed": completed, "rate": TTS_RATE, "audio_bytes": audio_bytes}))
            return int(not completed)
    except (MAPError, OSError) as exc:
        print(_encode({"model": OMNI_MODEL, "completed": False,
                       "error": str(exc) if isinstance(exc, MAPError) else "probe_io"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
