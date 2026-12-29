"""One foreground L2 field trial. A real entry contact and simulated place/forecast.

Run only from the trusted board launcher. The MIoT SDK and the private binding
live outside Git. No home discovery, wildcard subscriptions or device writes.
"""

import argparse
import asyncio
from datetime import datetime
from hashlib import sha256
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from zoneinfo import ZoneInfo

from core.storage import Store
from core.windows import DailyWindow
from tests.demo_skill import dispatch, prepare
from tools.entry_source import access_token, load_entry, read_one
from tools.miot_contact import MiotContact


_WINDOW = DailyWindow("09:30", "10:30", "Asia/Shanghai")
_WAIT = 120


def report(message):
    print(message, file=sys.stderr, flush=True)


async def trial(path, binding, read, store):
    now = store.clock()
    end = _WINDOW.deadline(now)
    if end is None:
        raise TimeoutError
    zone = ZoneInfo(_WINDOW.timezone)
    end = min(end, now + _WAIT)
    with TemporaryDirectory() as folder:
        sensor, runtime, prompts = prepare(
            path, Path(folder).resolve(), store, day=datetime.fromtimestamp(now, zone),
            event_window=_WINDOW, expires_at=end,
        )
        source = MiotContact(sensor, **binding)
        previous = None
        while store.clock() < end:
            value = await asyncio.wait_for(read(), timeout=8)
            at = store.clock()
            if at >= end:
                break
            state, count = source.observe_value(value, at, snapshot=previous is None)
            if state is None:
                raise ValueError("unknown contact value")
            if count and state == "open":
                report("收到指定门磁从闭合到打开的变化。")
                return dispatch(runtime, prompts, datetime.fromtimestamp(at, zone))
            if previous != state:
                report("门磁已闭合，请开门并保持约 6 秒。" if state == "closed"
                       else "门磁当前打开，请先关门，等显示闭合后再开。")
                previous = state
            await asyncio.sleep(min(2, max(0, end - store.clock())))
    raise TimeoutError


async def listen(path):
    from miot.cloud import MIoTGetPropertyParam, MIoTHttpClient

    binding = load_entry(_WINDOW)
    param = MIoTGetPropertyParam(**{k: binding[k] for k in ("did", "siid", "piid")})
    if _WINDOW.deadline(time.time()) is None:
        raise TimeoutError
    client = MIoTHttpClient("cn", await access_token(_WAIT))
    try:
        with Store(":memory:") as store:
            return await trial(path, binding, lambda: read_one(client, param), store)
    finally:
        await client.deinit_async()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--live-entry", action="store_true", required=True)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    if _WINDOW.deadline(time.time()) is None:
        report("现场测试限北京时间 09:30 至 10:30 前。未连接米家。")
        return 2
    report("仅查询已绑定门磁的开合状态，最长等待两分钟。地点与下午四点的雨均为模拟。")
    try:
        text = asyncio.run(listen(args.directory))
    except KeyboardInterrupt:
        return 130
    except TimeoutError:
        report("测试超时或时段已结束，未播报。")
        return 3
    except Exception as error:
        report(f"本次测试未完成（{type(error).__name__}）。没有切换设备或模拟开门。")
        return 4
    report("松果 CAM  ·  " + text)
    # The launcher may play only a local preview that matches this exact text.
    print(sha256(text.encode("utf-8")).hexdigest())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
