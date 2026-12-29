"""Inspect state, replay offline events or run the headless door station."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from core.agent import DoorRuntime
from core.loader import DELIVERY
from core.permissions import OwnerBinding, OwnerMessage
from core.scheduler import ActionResult
from core.storage import Store, timestamp


_OFFLINE = OwnerBinding("offline-owner", "offline-private-chat")


def _counts(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    result = {}
    if "skills" in tables:
        result["skills"] = [
            {"name": row[0], "version": row[1]}
            for row in db.execute("SELECT name, version FROM skills ORDER BY name")
        ]
    for table in ("tasks", "agent_visits", "agent_actions"):
        if table in tables:
            result[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    if "outbox" in tables:
        result["outbox"] = dict(db.execute("SELECT status, COUNT(*) FROM outbox GROUP BY status"))
    return result


def _inspect(path):
    if not path.exists():
        return {"exists": False, "factory_skill": DELIVERY.name, "factory_version": DELIVERY.version}
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0)) as db:
        return {"exists": True, **_counts(db)}


def _read_scenario(path):
    with path.open(encoding="utf-8-sig") as source:
        scenario = json.load(source)
    if not isinstance(scenario, dict) or not isinstance(scenario.get("events"), list):
        raise ValueError("scenario must contain an events array")
    return scenario


def _replay(path, scenario):
    now = timestamp(scenario["now"])
    decisions = scenario.get("decisions", {})
    outcomes = scenario.get("tool_results", {})
    visits = {"monitor": None}
    accepted = 0

    def decide(request):
        return decisions[request["event"]["event_id"]]

    def run_tool(request):
        answer = outcomes.get(request.action_id)
        if answer is None:
            return ActionResult("failed", reason="offline_tool_result_missing")
        return ActionResult(answer["status"], answer.get("value"))

    with Store(path, clock=lambda: now) as store:
        runtime = DoorRuntime(
            store, _OFFLINE, decide=decide,
            handlers={kind: run_tool for kind in ("observe", "listen", "speak", "mark_media")},
        )
        for event in scenario["events"]:
            kind = event["kind"]
            if "now" in event:
                next_time = timestamp(event["now"])
                if next_time < now:
                    raise ValueError("the offline clock cannot go backward")
                now = next_time
            if kind in {"authorize", "revoke"}:
                owner = OwnerMessage(event["message_id"], _OFFLINE.sender_id, _OFFLINE.chat_id,
                                     "p2p", event["text"])
                if kind == "authorize":
                    accepted += runtime.authorize(
                        owner, event["task_id"], capabilities=event["capabilities"],
                        expires_at=event["expires_at"],
                    ) is not None
                else:
                    accepted += runtime.revoke(owner, event["task_id"])
            elif kind == "open_session":
                alias = event["alias"]
                if not isinstance(alias, str) or not alias or alias in visits:
                    raise ValueError("session aliases must be new nonempty strings")
                visits[alias] = runtime.open_session(event["task_id"]).session_id
                accepted += 1
            elif kind == "observation":
                data = dict(event)
                if "session" in data:
                    data["session_id"] = visits[data.pop("session")]
                data.setdefault("at", now)
                accepted += runtime.publish_observation(event["task_id"], data)
            elif kind == "quiet_window":
                runtime.add_quiet_window(event["start"], event["end"])
                accepted += 1
            elif kind == "pump":
                for _ in range(event.get("turns", 1)):
                    runtime.process_events()
                    runtime.process_actions()
                    runtime.drain_outbox()
            else:
                raise ValueError(f"unsupported offline event kind {kind!r}")
        with store.transaction() as db:
            return {"accepted": accepted, "sessions": visits, **_counts(db)}


def _station(args):
    if args.simulate:
        from tests.station_replay import simulate

        if any((args.map_key, args.task, args.owner_id, args.chat_id, args.enable_voice,
                args.enable_feishu, args.feishu_app_id, args.reference_voice)):
            raise ValueError("synthetic mode accepts only local state and media options")
        return simulate(args.state, ffmpeg=args.ffmpeg, media_root=args.media_root)

    from threading import Event
    import signal
    from core.models import MAPClient
    from core.station import Station

    if not all((args.map_key, args.owner_id, args.chat_id, args.task, args.state.is_file())):
        raise ValueError("hardware needs existing authorized state, task IDs, owner pairing and a MAP key")
    if args.enable_feishu and not (args.feishu_app_id and args.feishu_profile_home):
        raise ValueError("Feishu needs an app ID and its dedicated profile home")
    if args.reference_voice and not args.enable_voice:
        raise ValueError("a reference voice requires explicit voice enablement")

    binding = OwnerBinding(args.owner_id, args.chat_id)
    model = MAPClient(args.map_key)
    speech_factory = None
    if args.enable_voice:
        from native.busy import BUSY_PATH
        from core.voice import VoiceIO
        from tools.speech import SpeechClient

        speech = SpeechClient(args.map_key, reference_path=args.reference_voice, busy_path=BUSY_PATH)

        def speech_factory(microphone, speaker):
            return VoiceIO(microphone, speaker, speech)

    sender_factory = None
    if args.enable_feishu:
        from tools.feishu import FeishuSender

        def sender_factory(outbox, resolve_media):
            return FeishuSender(
                outbox, binding, enabled=True, resolve_media=resolve_media,
                app_id=args.feishu_app_id, profile_home=args.feishu_profile_home, cli=args.feishu_cli,
            )

    stopping = Event()

    def stop(*_):
        stopping.set()

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        with Store(args.state) as store:
            with Station(
                store, binding, model_client=model, speech_factory=speech_factory, hardware=True,
                sender_factory=sender_factory, media_root=args.media_root, ffmpeg=args.ffmpeg,
            ) as station:
                for task_id in args.task:
                    task = station.runtime.permissions.get(task_id)
                    if task is None or "observe" not in task.capabilities:
                        raise PermissionError("each watched task needs existing observation authorization")
                    station.watch(task_id)
                stopping.wait()
                station.pause()
                return station.status()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _station_parser(commands):
    parser = commands.add_parser("station", help="run the headless device or synthetic exercise")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--simulate", action="store_true", help="use local synthetic media and fake adapters")
    mode.add_argument("--hardware", action="store_true", help="explicitly enable capture and the MAP vision service")
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--media-root", type=Path, help="explicitly enable bounded recording in this private directory")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--task", action="append", help="watch this existing authorized task, repeatable")
    parser.add_argument("--map-key", type=Path)
    parser.add_argument("--owner-id")
    parser.add_argument("--chat-id")
    parser.add_argument("--enable-voice", action="store_true")
    parser.add_argument("--reference-voice", type=Path)
    parser.add_argument("--enable-feishu", action="store_true")
    parser.add_argument("--feishu-app-id")
    parser.add_argument("--feishu-profile-home", type=Path)
    parser.add_argument("--feishu-cli", default="/usr/local/bin/lark-cli")

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect", help="read aggregate state from an existing database")
    inspect.add_argument("--state", required=True, type=Path)
    replay = commands.add_parser("replay", help="apply a local offline event scenario")
    replay.add_argument("--state", required=True, type=Path)
    replay.add_argument("--events", required=True, type=Path)
    _station_parser(commands)
    args = parser.parse_args(argv)
    try:
        if args.command == "inspect":
            result = _inspect(args.state)
        elif args.command == "replay":
            result = _replay(args.state, _read_scenario(args.events))
        else:
            result = _station(args)
    except (ImportError, KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError, sqlite3.Error) as error:
        print(f"{args.command}: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
