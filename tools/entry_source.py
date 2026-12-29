"""Single property worker. Only closed/open leaves the isolated MIoT service account."""

import asyncio
import json
import logging
import os
from pathlib import Path
import select
import sys
from tempfile import TemporaryDirectory
import time

from core.windows import DailyWindow
from tools.miot_contact import MiotContact


_STATE = Path("/var/lib/pineacam-mijia")


def load_entry(window):
    config = json.loads((_STATE / "contact_entry.json").read_text(encoding="utf-8"))
    policy = json.loads((_STATE / "contact_entry_window.json").read_text(encoding="utf-8"))
    if (config["alias"] != "entry" or config["source"] != "hub"
            or policy["event"] != "contact_entry_opened"
            or DailyWindow(**policy["event_window"]) != window):
        raise ValueError("unexpected entry binding or window")
    return config["property_binding"]


async def access_token(lifetime):
    """Use the existing personal grant, preserving refreshed credentials privately."""
    from miot.cloud import MIoTOAuth2Client
    from miot.const import OAUTH2_REDIRECT_URI_LIST

    path = _STATE / "personal.json"
    auth = json.loads(path.read_text(encoding="utf-8"))
    if auth["expires_ts"] < time.time() + lifetime + 60:
        oauth = MIoTOAuth2Client(OAUTH2_REDIRECT_URI_LIST[1], "cn", auth["uuid"])
        try:
            refreshed = await oauth.refresh_access_token_async(auth["refresh_token"])
            auth.update(refreshed.model_dump(exclude={"user_info"}))
            with TemporaryDirectory(dir=_STATE) as folder:
                new = Path(folder) / path.name
                with new.open("x", encoding="utf-8") as out:
                    json.dump(auth, out)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(new, path)
        finally:
            await oauth.deinit_async()
    return auth["access_token"]


async def read_one(client, param):
    """The cloud request contains exactly one DID, service and property."""
    rows = await client.get_props_async(params=[param])
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("expected one contact report")
    row, = rows
    if (row.get("code") != 0 or row.get("did") != param.did
            or row.get("siid") != param.siid or row.get("piid") != param.piid):
        raise ValueError("wrong contact or unsuccessful read")
    return row["value"]


async def stream(window):
    from miot.cloud import MIoTGetPropertyParam, MIoTHttpClient

    binding = load_entry(window)
    source = MiotContact(None, **binding)
    param = MIoTGetPropertyParam(**{k: binding[k] for k in ("did", "siid", "piid")})
    end = window.deadline(time.time())
    if end is None:
        return
    # No periodic reads inside this process. The host must request every sample.
    client = None
    try:
        while time.time() < end and select.select([sys.stdin], [], [], 45)[0]:
            cmd = sys.stdin.buffer.readline(3)
            if cmd == b"p\n":
                print("ok", flush=True)
                continue
            if cmd != b"?\n" or time.time() >= end:
                break
            if client is None:
                client = MIoTHttpClient("cn", await access_token(end - time.time()))
            if time.time() >= end:
                break
            value = await asyncio.wait_for(read_one(client, param), timeout=8)
            state = source.state_of(value)
            if state is None:
                raise ValueError("unknown contact value")
            print(state, flush=True)
    finally:
        if client is not None:
            await client.deinit_async()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        if os.geteuid() == 0:
            raise PermissionError
        asyncio.run(stream(DailyWindow(*sys.argv[1:])))
    except Exception as error:
        raise SystemExit("contact: " + type(error).__name__) from None
