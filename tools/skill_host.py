"""Board platform for approved L2 packages, separate from delivery and the BotMux account."""

import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import struct
import sys
from threading import Event, Thread

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.permissions import OwnerBinding
from core.storage import Store
from evolution.skill_inbox import SkillInbox
from tools.skill_board import BoardMiotBackend, BoardVoice, EntryReader, author
from tools.skill_botmux import ROOT
from tools.skill_feishu import OwnerLookup
from tools.skill_runner import SOCKET
from tools.voice_hub import VoiceHub


STATE = Path("/var/lib/pineacam-skills")


class Station:
    def __init__(self, store, credentials, stop):
        self.store = store
        self.stop = stop
        self.app = json.loads((credentials / "agent.json").read_bytes())
        self.profile = json.loads((credentials / "site.json").read_bytes())
        self.lookup = OwnerLookup(self.app)
        self.inbox = None
        self.voice = BoardVoice(store, STATE / "preview", stop)
        self.voice_hub = VoiceHub(hardware=True)
        with store.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS agent_pair(app TEXT PRIMARY KEY, chat TEXT NOT NULL)")
            bound = db.execute("SELECT app,chat FROM agent_pair").fetchone()
        if bound:
            if bound["app"] != self.app["app_id"]:
                raise PermissionError("app binding changed")
            self._open(bound["chat"])

    def _open(self, chat):
        owner = OwnerBinding(self.app["owner"], chat)
        miot = BoardMiotBackend() if (self.profile.get("miot_discovery") or "miot_devices" in self.profile) else None
        self.inbox = SkillInbox(self.store, owner, STATE, self.profile,
                                author=author, speak=self.voice, miot_backend=miot,
                                voice_hub=self.voice_hub)
        with self.store.transaction() as db:
            db.execute("INSERT OR IGNORE INTO agent_pair VALUES (?,?)", (self.app["app_id"], chat))

    def receive(self, reference, *, progress=None):
        try:
            message = self.lookup.lookup(reference)
            if self.inbox is None:
                self._open(message.chat_id)
            return self.inbox.handle(message, progress=progress)
        except PermissionError:
            return "只接受配对主人近期发送的未编辑纯文字私聊。没有变更。"
        except Exception as error:
            print("inbound verification failed", type(error).__name__, flush=True)
            return "暂时无法核对飞书原始文本，请单独发送一条新的纯文字私聊。"


def active_tasks(inbox):
    now = inbox.store.clock()
    if inbox.site.window.deadline(now) is None:
        return []
    active = []
    for session in inbox.scheduler.active_sessions():
        if session != inbox.runtime.current_session(session.task_id):
            continue
        release = inbox.engine.load(session.skill)
        if inbox.site.due(release.bundle["workflow"], now):
            active.append(session)
    return active


def monitor(station, *, reader_class=EntryReader):
    """Only ask for a sample while a live subscription and both time windows apply."""
    stop, reader = station.stop, None
    last_sessions = set()
    last_ping = 0.0
    while not stop.is_set():
        delay = 1
        try:
            inbox = station.inbox
            tasks = active_tasks(inbox) if inbox else []
            if not tasks:
                last_sessions.clear()
                if inbox:
                    inbox.site.contact.disconnect()
                    inbox.sensor_status = "未监听"
                    if inbox.site.window.deadline(inbox.store.clock()) is not None:
                        if reader is None and hasattr(reader_class, "ping"):
                            reader = reader_class(inbox.site.window)
                            reader.ping()
                            last_ping = inbox.store.clock()
                        elif reader is not None and hasattr(reader, "ping"):
                            if inbox.store.clock() - last_ping >= 15:
                                reader.ping()
                                last_ping = inbox.store.clock()
                    elif reader is not None:
                        reader.close()
                        reader = None
                elif reader is not None:
                    reader.close()
                    reader = None
            else:
                if reader is None:
                    reader = reader_class(inbox.site.window)
                expected = {t.session_id for t in tasks}
                state = reader.read()
                at = inbox.store.clock()
                current = active_tasks(inbox)
                actual = {t.session_id for t in current}
                if stop.is_set() or not actual:
                    continue
                # An initial snapshot, reconnect or changed subscription must not invent an opening.
                baseline = last_sessions != actual or expected != actual
                last_sessions = actual
                inbox.sensor_status = "已闭合，等待开门" if state == "closed" else "已打开"
                count = inbox.site.contact.observe(state, observed_at=at, snapshot=baseline)
                if count:
                    for task in current:
                        if task != inbox.runtime.current_session(task.task_id):
                            continue
                        station.voice.status = None
                        outcome = inbox.runtime.dispatch_next(task.task_id, context=inbox.site.context(at))
                        if outcome["status"] != "idle":
                            inbox.last_event = (inbox._date(at) + " " + task.skill + " · "
                                                + (station.voice.status or outcome["status"]))
        except Exception as error:
            print("entry unavailable", type(error).__name__, flush=True)
            last_sessions.clear()
            if inbox:
                inbox.sensor_status = "门磁暂不可用，稍后重连"
                inbox.site.contact.disconnect()
            if reader:
                reader.close()
                reader = None
            delay = 15
        stop.wait(delay)
    if reader:
        reader.close()


class Handler(socketserver.StreamRequestHandler):
    def _write(self, data):
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode() + b"\n")
        self.wfile.flush()

    def _progress(self, stage, elapsed):
        if self.server.station.stop.is_set():
            return False
        self._write({"stage": stage, "elapsed": elapsed})
        return True

    def handle(self):
        self.request.settimeout(5)
        try:
            reference = json.loads(self.rfile.readline(1600))
            reply = self.server.station.receive(reference, progress=self._progress)
            self._write(reply)
        except (OSError, ValueError, RecursionError):
            pass


class OwnerServer(getattr(socketserver, "UnixStreamServer", object)):
    def allow_bot_group(self):
        # The receiving app and the service can restart independently. Rebind the
        # socket to the current runtime group without granting other UIDs access.
        try:
            directory = ROOT.lstat()
        except FileNotFoundError:
            return
        if directory.st_uid and directory.st_gid and ROOT.is_dir() and not ROOT.is_symlink():
            if os.stat(SOCKET).st_gid != directory.st_gid:
                os.chown(SOCKET, 0, directory.st_gid)
                os.chmod(SOCKET, 0o660)

    def verify_request(self, request, client_address):
        # RuntimeDirectory is created by PID 1, not by the bot or author.
        try:
            peer = request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _, uid, _ = struct.unpack("3i", peer)
            return uid != 0 and ROOT.stat().st_uid == uid and not ROOT.is_symlink()
        except OSError:
            return False

    def handle_error(self, request, client_address):
        print("agent transport error", flush=True)


def main():
    if not hasattr(socket, "SO_PEERCRED") or not hasattr(socketserver, "UnixStreamServer"):
        raise SystemExit("the board host requires Linux peer credentials")
    stop = Event()

    def shutdown(*args):
        stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    os.umask(0o077)
    with Store(STATE / "agent.sqlite") as store:
        station = Station(store, Path(os.environ["CREDENTIALS_DIRECTORY"]), stop)
        with OwnerServer(SOCKET, Handler) as server:
            server.timeout = .5
            server.station = station
            os.chmod(SOCKET, 0o600)
            thread = Thread(target=monitor, args=(station,), name="contact", daemon=True)
            thread.start()
            print("AGENT skill service ready", flush=True)
            try:
                while not stop.is_set() and thread.is_alive():
                    server.allow_bot_group()
                    server.handle_request()
                if not thread.is_alive() and not stop.is_set():
                    raise RuntimeError("contact loop unavailable")
            finally:
                stop.set()
                station.voice_hub.stop()
                thread.join(40)
                if station.inbox and station.inbox.writer:
                    station.inbox.writer.join(3)


if __name__ == "__main__":
    main()
