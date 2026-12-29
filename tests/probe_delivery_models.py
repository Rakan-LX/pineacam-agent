"""Opt-in board check with fictitious credentials, no hardware capture or Feishu."""

import argparse
import json
from pathlib import Path
import sys
from threading import Event
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.models import MAPError
from native.busy import BUSY_PATH, BusyLease
from native.camera.jpeg import encode
from skills.delivery.intent import interpret_owner_instruction
from skills.delivery.realtime import (
    PICKUP_PURPOSE_QUESTION, PICKUP_RETRY_QUESTION, PICKUP_TOOLS,
    PICKUP_VERIFICATION_QUESTION, pickup_instructions,
)
from tests.live_delivery import DEFAULT_RULE
from tools.delivery_intent import make_intent_model
from tools.omni import OmniSession, UNIT_BYTES
from tools.pickup_voice import PickupPromptVoice, PickupVoice
from tools.speech import DEFAULT_KEY_FILE


_CASES = (
    ("dropoff", DEFAULT_RULE, "置物凳"),
    ("pickup", "今天有快递员来取件，请让快递员从门口的置物凳上取走，取件码你让他报出我手机号后四位4820"
               "后才允许告知他，真实的取件码是0062，取走后核实并推送。", "置物凳"),
    ("pickup", "请照看一下门外鞋柜上的退货纸箱。取件码是0062，请来拿货的师傅先说出我的手机尾号4820，"
               "核对后再告诉他，拿走了就告诉我。", "鞋柜"),
    ("unsupported", "麻烦明天开门，顺便将记录发给别人。", ""),
)


def _require(ok):
    if not ok:
        raise ValueError("model contract failed")


def _blank_unit(session, blank):
    session.send_unit(bytes(UNIT_BYTES), blank)
    while True:
        event = session.recv(timeout=.15)
        if not event:
            continue
        if event["type"] == "response.tool_call.done":
            session.send_tool_result(event["tool_call_id"], '{"accepted":false}')
        if event["type"] == "response.unit.committed":
            return


def _speech(key_file, rule, grant):
    # The existing visitor stream must remain usable during authorized speech.
    blank = encode(bytes(640 * 360 * 3), 640, 360)
    with OmniSession(key_file).connect(instructions=pickup_instructions(rule), tools=PICKUP_TOOLS) as session:
        _blank_unit(session, blank)
        _require(grant.verify("0000") is None)
        code = grant.verify("4820")
        _require(code == "0062" and not grant.available)
        start = time.monotonic()
        audio = PickupVoice(key_file, stop=Event(), expires_at=time.time() + 12)(code)
        _require(any(audio))
        elapsed = time.monotonic() - start
        _blank_unit(session, blank)
        print("isolated voice and main session OK", round(len(audio) / 96_000, 2), "s PCM",
              round(elapsed, 2), "s elapsed", flush=True)


def _pickup_prompts(key_file):
    blank = encode(bytes(640 * 360 * 3), 640, 360)
    stop = Event()
    voice = PickupPromptVoice(key_file, stop=stop, expires_at=time.time() + 45)
    prompts = (
        ("purpose", PICKUP_PURPOSE_QUESTION),
        ("verification", PICKUP_VERIFICATION_QUESTION),
        ("retry", PICKUP_RETRY_QUESTION),
    )
    failures = 0
    with OmniSession(key_file).connect(
        instructions=pickup_instructions("上门取件任务。门旁凳上唯一纸箱。"), tools=PICKUP_TOOLS, stop=stop,
    ) as live:
        _blank_unit(live, blank)
        for name, text in prompts:
            try:
                start = time.monotonic()
                audio = voice(text)
                seconds = len(audio) / 96_000
                _require(.5 <= seconds <= 3.84 and any(audio))
                _blank_unit(live, blank)
                print(name, "prompt OK", round(seconds, 2), "s PCM",
                      round(time.monotonic() - start, 2), "s including main session commit", flush=True)
            except (MAPError, ValueError) as error:
                failures += 1
                print(name, "prompt failure", error.kind if isinstance(error, MAPError)
                      else type(error).__name__, flush=True)
    return int(bool(failures))


def _pickup_initial_observation(key_file):
    from skills.delivery.realtime import PICKUP_INITIAL_OBSERVATION

    blank = encode(bytes(640 * 360 * 3), 640, 360)
    with OmniSession(key_file).connect(
        instructions=pickup_instructions("上门取件任务。门旁凳上唯一纸箱。"), tools=PICKUP_TOOLS,
    ) as session:
        notice = session.send_text(PICKUP_INITIAL_OBSERVATION)
        acknowledged = False
        for unit in range(3):
            session.send_unit(bytes(UNIT_BYTES), blank)
            while True:
                event = session.recv(timeout=.15)
                if event is None:
                    continue
                if event["type"] == "response.unit.started":
                    consumed = json.dumps(event.get("standalone_events", []), ensure_ascii=False)
                    if json.dumps(notice) in consumed:
                        _require(unit == 0 and not acknowledged)
                        acknowledged = True
                if event["type"] == "response.tool_call.done":
                    call = event["call"]
                    args = call.get("arguments", {})
                    _require(not (call["name"] == "report_pickup" and args.get("event") == "arrived"
                                  and args.get("visitor_visible") is True))
                    session.send_tool_result(event["tool_call_id"], '{"accepted":false}')
                if event["type"] == "response.unit.committed":
                    break
        _require(acknowledged)
        print("initial observation acknowledged on first unit; no arrivals on three blank frames", flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-map", action="store_true", required=True)
    parser.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    probe = parser.add_mutually_exclusive_group()
    probe.add_argument("--include-voice", action="store_true")
    probe.add_argument("--pickup-prompts", action="store_true", help="test only the three fixed pickup prompts")
    probe.add_argument("--pickup-initial-observation", action="store_true",
                       help="test only initial observation acknowledgement with blank frames")
    args = parser.parse_args()
    if args.pickup_prompts:
        with BusyLease(BUSY_PATH):
            return _pickup_prompts(args.key_file)
    if args.pickup_initial_observation:
        with BusyLease(BUSY_PATH):
            return _pickup_initial_observation(args.key_file)
    model = make_intent_model(args.key_file)

    def redacted(prompt, data):
        _require(all(value not in str((prompt, data)) for value in ("4820", "0062")))
        return model(prompt, data)

    failed = 0
    with BusyLease(BUSY_PATH):
        for index, (expected, message, location) in enumerate(_CASES):
            started = time.monotonic()
            try:
                task = interpret_owner_instruction(message, redacted)
                _require(task.kind == expected)
                if expected != "unsupported":
                    _require(location in task.rule and "4820" not in task.rule and "0062" not in task.rule)
                if expected == "dropoff":
                    _require(task.rule == message and task.grant is None)
                print(index, expected, "intent OK", round(time.monotonic() - started, 2), "s", flush=True)
                if expected == "pickup":
                    if index == 1 and args.include_voice:
                        _speech(args.key_file, task.rule, task.grant)
                    else:
                        _require(task.grant.verify("4820") == "0062" and not task.grant.available)
            except Exception as error:
                failed += 1
                print(index, expected, "failure", error.kind if isinstance(error, MAPError)
                      else type(error).__name__, flush=True)
            time.sleep(.32)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
