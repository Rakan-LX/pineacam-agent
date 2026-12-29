#!/usr/local/bin/python3 -I
"""Board-only launcher for a single isolated L2 trial. Defaults to offline replay."""

import argparse
from contextlib import closing
import fcntl
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import wave


SRC = Path(__file__).resolve().parents[1]
LAB = SRC.parent
STATE = "pineacam-mijia"
SDK = LAB.parent / "mijia-20261227"


def play_preview(key):
    # The unprivileged trial can select only an existing, host-provided preview.
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise SystemExit("提醒结果无效，未播报。")
    clip = LAB / "preview" / (key + ".wav")
    if not clip.is_file():
        raise SystemExit("当前提醒没有匹配的本地语音，请查看终端文字。")
    with wave.open(str(clip), "rb") as stream:
        if (stream.getnchannels() != 1 or stream.getsampwidth() != 2
                or stream.getframerate() != 48000 or not 0 < stream.getnframes() <= 48000 * 30):
            raise SystemExit("本地语音格式不正确。")
        pcm = stream.readframes(stream.getnframes())
    sys.path.insert(0, str(SRC))
    from native.audio.speaker import Speaker
    from native.busy import DeviceBusy

    try:
        with closing(Speaker(hardware=True)) as speaker:
            if not speaker.play(48000, pcm):
                raise SystemExit("未能完整播放提醒。")
    except DeviceBusy:
        raise SystemExit("设备正在使用中，未播报。") from None
    print("本地语音已播放，本次测试结束。")


def run(skill, live):
    unit = f"pineacam-skill-trial-{os.getpid()}.service"
    options = ["systemd-run", "--quiet", "--collect", "--wait", "--pipe", "--unit=" + unit,
               "-p", f"WorkingDirectory={SRC}", "-p", "UMask=0077", "-p", "ProtectSystem=strict",
               "-p", "ProtectHome=yes", "-p", "PrivateTmp=yes", "-p", "PrivateDevices=yes",
               "-p", "NoNewPrivileges=yes", "-p", "MemoryMax=110M"]
    python = ["/usr/local/bin/python3", "-s", "-B", "-u", "-m"]
    if live:
        options += ["-p", "DynamicUser=yes", "-p", "User=cammiot", "-p", f"StateDirectory={STATE}",
                    "-p", "StateDirectoryMode=0700", "-p", "RuntimeMaxSec=165",
                    f"--setenv=PYTHONPATH=/var/lib/{STATE}/deps:{SDK}"]
        python += ["tests.live_skill_contact", str(skill), "--live-entry"]
    else:
        options += ["-p", "User=nobody", "-p", "Group=nogroup", "-p", "PrivateNetwork=yes",
                    "-p", "RuntimeMaxSec=30"]
        python += ["tests.demo_skill", str(skill)]
    try:
        result = subprocess.run(options + python, stdout=subprocess.PIPE if live else None)
    except KeyboardInterrupt:
        subprocess.run(["systemctl", "--quiet", "stop", unit], stderr=subprocess.DEVNULL)
        raise
    if result.returncode:
        raise SystemExit(result.returncode)
    if live:
        play_preview(result.stdout.decode("ascii").strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("replay", "door"), nargs="?", default="replay")
    live = parser.parse_args().mode == "door"
    skills = list((LAB / "fixture").glob("*/workflow.json"))
    if len(skills) != 1:
        raise SystemExit("需要一个独立的模型生成 Skill 目录。")
    if live and Path("/maixapp/modelbest/run/busy").exists():
        raise SystemExit("设备正在使用中。请先结束值守，退出预览后再试。")
    with Path(__file__).open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("已有测试在运行。") from None
        run(skills[0].parent, live)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
