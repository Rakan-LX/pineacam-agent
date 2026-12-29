"""Board-side resource adapters for the trusted Skill host. No agent-supplied commands."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import select
import subprocess
from time import monotonic

from core.scheduler import ActionResult, request_reason
from core.storage import session_row
from native.audio.speaker import Speaker
from native.busy import BUSY_PATH, BusyLease
from tools.skill_author import AuthorFailure, FAILURES, WORKER_TIMEOUT
from tools.skill_site import speech_text
from tools.speech import SpeechClient, _decode_wav


PROJECT = Path(__file__).resolve().parents[1]
PYTHON = "/usr/local/bin/python3"
MAP_FILE = "/root/.config/pineacam-door/modelbest.key"
MI_SDK = "/opt/pineacam-door/labs/mijia-20261227"
AUTHOR_BUSY = Path("/run/pineacam-skills/author.busy")
VOICE_BUSY = Path("/run/pineacam-skills/voice.busy")
_ALSA_PLAYBACK_STATUS = Path("/proc/asound/card0/pcm1p/sub0/status")


def _speaker_in_use():
    try:
        return _ALSA_PLAYBACK_STATUS.read_text(encoding="ascii").strip() != "closed"
    except OSError:
        return False


def _worker(user, limit, seconds, *options):
    return ["systemd-run", "--quiet", "--wait", "--collect", "--pipe",
            "-p", "DynamicUser=yes", "-p", "User=" + user, "-p", "UMask=0077",
            "-p", "NoNewPrivileges=yes", "-p", "PrivateTmp=yes", "-p", "ProtectHome=yes",
            "-p", "PrivateDevices=yes", "-p", "ProtectSystem=strict", "-p", "Nice=-5",
            "-p", "MemoryMax=" + limit, "-p", f"RuntimeMaxSec={seconds}",
            "-p", "PartOf=pineacam-skills.service", "-p", f"WorkingDirectory={PROJECT}",
            *options, PYTHON, "-B", "-u", "-s", "-m"]


def author(packet):
    argv = _worker("camwriter", "196M", WORKER_TIMEOUT, "-p", "LoadCredential=map.key:" + MAP_FILE)
    started = monotonic()
    with BusyLease(AUTHOR_BUSY):
        try:
            result = subprocess.run([*argv, "tools.skill_author"],
                                    input=json.dumps(packet, ensure_ascii=False).encode(),
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=WORKER_TIMEOUT + 15)
        except subprocess.TimeoutExpired:
            raise AuthorFailure("timeout") from None
    elapsed = monotonic() - started
    print(f"skill author elapsed={elapsed:.1f}s exit={result.returncode}", flush=True)
    if result.returncode:
        reason = FAILURES.get(result.returncode, "timeout" if elapsed >= WORKER_TIMEOUT else "worker")
        raise AuthorFailure(reason)
    return result.stdout.decode("utf-8").strip()


class EntryReader:
    """A private pipe to the MIoT account. No credential or device ID reaches the agent."""

    def __init__(self, window):
        self.window = window
        self.child = None

    def _ensure(self):
        if self.child is None:
            argv = _worker("cammiot", "110M", 3700, "-p", "StateDirectory=pineacam-mijia",
                           "-p", "StateDirectoryMode=0700",
                           "--setenv=PYTHONPATH=/var/lib/pineacam-mijia/deps:" + MI_SDK)
            self.child = subprocess.Popen(
                [*argv, "tools.entry_source", self.window.start, self.window.end, self.window.timezone],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def ping(self):
        """Keep the worker imported and warm without querying MiJia cloud."""
        self._ensure()
        self.child.stdin.write(b"p\n")
        self.child.stdin.flush()
        if not select.select([self.child.stdout], [], [], 30)[0]:
            raise TimeoutError
        if self.child.stdout.readline(16) != b"ok\n":
            raise ValueError("contact worker unavailable")

    def read(self):
        self._ensure()
        self.child.stdin.write(b"?\n")
        self.child.stdin.flush()
        if not select.select([self.child.stdout], [], [], 30)[0]:
            raise TimeoutError
        raw = self.child.stdout.readline(16)
        if raw not in (b"open\n", b"closed\n"):
            raise ValueError("no verified contact sample")
        return raw.strip().decode("ascii")

    def close(self):
        if self.child is None:
            return
        proc, self.child = self.child, None
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        proc.stdout.close()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)


class _Cancelled:
    def __init__(self, store, request, stopping):
        self.store = store
        self.request = request
        self.stopping = stopping

    def is_set(self):
        if self.stopping.is_set():
            return True
        with self.store.transaction() as db:
            row = session_row(db, self.request.session_id)
            return request_reason(row, self.request, self.store.clock()) is not None


class BoardVoice:
    def __init__(self, store, directory, stopping):
        self.store = store
        self.directory = Path(directory)
        self.stopping = stopping
        self.status = None

    def __call__(self, request):
        stop = _Cancelled(self.store, request, self.stopping)
        try:
            text = speech_text(request.payload)
            if stop.is_set() or _speaker_in_use():
                raise PermissionError
            cached = self.directory / (sha256(text.encode()).hexdigest() + ".wav")
            if cached.is_file():
                rate, pcm = 48000, _decode_wav(cached.read_bytes(), 48000, 30)
            else:
                key = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "map.key"
                cloud = SpeechClient(key, busy_path=VOICE_BUSY, timeout=26)
                rate, pcm = cloud.synthesize(text, stop=stop)
            if stop.is_set() or _speaker_in_use():
                raise RuntimeError("speaker busy")
            pad = max(0, rate * 2 * 30 - len(pcm))
            lead = bytes(min(int(rate * 0.35) * 2, pad))
            tail = bytes(min(int(rate * 0.15) * 2, pad - len(lead)))
            with closing(Speaker(hardware=True, busy_path=VOICE_BUSY)) as output:
                if not output.play(rate, lead + pcm + tail, volume=60, stop=stop):
                    raise RuntimeError("playback interrupted")
        except Exception as error:
            self.status = "语音未完整播放"
            print("voice unavailable", type(error).__name__, flush=True)
            return ActionResult("failed", reason="playback_unavailable")
        self.status = "语音已提交播放"
        return ActionResult("completed", {"accepted": True})


class BoardMiotBackend:
    """Isolated cammiot worker runner for whitelisted non-security MIoT devices."""

    def _invoke(self, payload):
        argv = _worker("cammiot", "110M", 20, "-p", "StateDirectory=pineacam-mijia",
                       "-p", "StateDirectoryMode=0700",
                       "--setenv=PYTHONPATH=/var/lib/pineacam-mijia/deps:" + MI_SDK)
        try:
            result = subprocess.run(
                [*argv, "tools.miot_device_worker"],
                input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "TimeoutError"}
        parsed = None
        if result.stdout:
            try:
                parsed = json.loads(result.stdout.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None
        if isinstance(parsed, dict):
            if result.returncode != 0 and parsed.get("ok") is True:
                return {"ok": False, "error": f"worker_exit_{result.returncode}"}
            return parsed
        if result.returncode == 124:
            return {"ok": False, "error": "TimeoutError"}
        return {"ok": False, "error": f"worker_exit_{result.returncode}" if result.returncode else "empty_worker_reply"}

    def read_prop(self, alias, siid, piid):
        return self._invoke({"op": "read_prop", "device": alias, "siid": siid, "piid": piid})

    def set_prop(self, alias, siid, piid, value):
        return self._invoke({"op": "set_prop", "device": alias, "siid": siid, "piid": piid, "value": value})

    def call_action(self, alias, siid, aiid, in_args):
        return self._invoke({"op": "call_action", "device": alias, "siid": siid, "aiid": aiid, "in_args": in_args})

    def search_devices(self, keyword):
        return self._invoke({"op": "search_devices", "keyword": keyword})

    def authorize_device(self, token, alias):
        return self._invoke({"op": "authorize_device", "token": token, "alias": alias})
