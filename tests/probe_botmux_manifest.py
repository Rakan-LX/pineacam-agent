"""Prepare and verify an isolated BotMux 3.85.0 card manifest fixture.

On offline Linux as a non-root user, run with --offline prepare. The resulting
JSON describes two commands for an external harness. Run them with cwd and the
replacement env from the JSON, under enforced network isolation. Confirm the
version command prints 3.85.0 before running the local link install. Then run
--offline verify ROOT --version-output 3.85.0. This helper never executes either
command or starts a service.
"""

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


BOTMUX = "/usr/local/bin/botmux"
HOST_VERSION = "3.85.0"
PLUGIN_ID = "delivery-offline-probe"
PACKAGE_NAME = "botmux-delivery-offline-probe"
PACKAGE_VERSION = "0.0.1"
ROOT_PREFIX = "botmux-manifest-"
PROBE_MARKER = ".delivery-manifest-fixture"
ACTIONS = ["delivery.standby", "delivery.start", "delivery.stop"]
CARD_ACTIONS = {
    "schemaVersion": 1, "endpoint": "/botmux/card-actions/v1", "actions": ACTIONS,
}
MANIFEST = {"schemaVersion": 1, "id": PLUGIN_ID, "service": {"mode": "manual"}}
SERVICE_ENTRY = "service/index.js"


def _write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")


def _prepare():
    # Fixed parent rather than ambient TMPDIR, which may name active bot state.
    root = Path(tempfile.mkdtemp(prefix=ROOT_PREFIX, dir=Path("/tmp").resolve()))
    home, data, temp = (root / name for name in ("home", "data", "tmp"))
    for directory in (home, data, temp):
        directory.mkdir(mode=0o700)
    plugin = root / "probe"
    service = plugin / "dist" / SERVICE_ENTRY
    card_actions = plugin / "dist" / "card-actions" / "index.json"
    for directory in (service.parent, card_actions.parent):
        directory.mkdir(parents=True)
    # The installer only checks that the entry exists. A throwing fixture
    # deliberately cannot launch or serve a callback if imported by mistake.
    service.write_text('throw new Error("offline manifest fixture has no service");\n', encoding="utf-8")
    _write_json(plugin / "package.json", {
        "name": PACKAGE_NAME, "version": PACKAGE_VERSION, "type": "module",
        "keywords": ["botmux-plugin"], "botmux": MANIFEST,
    })
    _write_json(card_actions, CARD_ACTIONS)
    _write_json(root / "config.json", {})
    _write_json(root / "bots.json", [])
    _write_json(root / PROBE_MARKER, {"fixture": PLUGIN_ID, "version": HOST_VERSION})
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
        "HOME": str(home),
        "SESSION_DATA_DIR": str(data),
        "TMPDIR": str(temp),
        "BOTMUX_GLOBAL_CONFIG_FILE": str(root / "config.json"),
        "BOTS_CONFIG": str(root / "bots.json"),
        "BOTMUX_NO_CLAIM": "1",
    }
    return {
        "root": str(root), "cwd": str(root), "env": env,
        "versionArgv": [BOTMUX, "--version"],
        "installArgv": [BOTMUX, "plugin", "install", "./probe", "--link"],
        "networkIsolationRequired": True,
    }


def _owned_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError("Expected a real fixture directory owned by the current user.")
    return info


def _read_json(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > 256 * 1024:
            raise ValueError("Expected a small regular fixture file owned by the current user.")
        return json.load(stream)


def _verify(root, version_output):
    if version_output.strip() != HOST_VERSION:
        raise ValueError(f"Expected BotMux {HOST_VERSION} from the version command.")
    if root.parent != Path("/tmp").resolve() or not root.name.startswith(ROOT_PREFIX):
        raise ValueError("Use the absolute fixture path from --offline prepare.")
    if stat.S_IMODE(_owned_directory(root).st_mode) != 0o700:
        raise ValueError("The fixture directory must have mode 0700.")
    if _read_json(root / PROBE_MARKER) != {"fixture": PLUGIN_ID, "version": HOST_VERSION}:
        raise ValueError("The root does not contain this manifest fixture.")
    home = root / "home"
    config = home / ".botmux"
    plugins = config / "plugins"
    plugin = plugins / PLUGIN_ID
    for directory in (home, config, plugins, plugin, root / "probe", root / "probe" / "dist"):
        _owned_directory(directory)
    registry = _read_json(config / "plugins-registry.json")
    records = registry["plugins"]
    if registry["schemaVersion"] != 1 or set(records) != {PLUGIN_ID}:
        raise ValueError("Expected one isolated registry record.")
    record = records[PLUGIN_ID]
    if (
        record["id"] != PLUGIN_ID or record["packageName"] != PACKAGE_NAME
        or record["version"] != PACKAGE_VERSION or record["manifest"]["service"] != {"mode": "manual"}
        or record["source"] != {"type": "local", "spec": str(root / "probe"), "link": True}
        or record["contributions"] != {
            "service": {"entry": SERVICE_ENTRY, "mode": "manual"}, "cardActions": CARD_ACTIONS,
        }
    ):
        raise ValueError("The probe manifest or exact card-action registration differs.")
    link = plugin / "dist"
    if not link.is_symlink() or link.resolve(strict=True) != root / "probe" / "dist":
        raise ValueError("The installed runtime does not link to the isolated probe.")
    if (
        _read_json(root / "config.json") != {} or _read_json(root / "bots.json") != []
        or os.path.lexists(plugin / "service.json") or os.path.lexists(plugin / "private" / "card-actions.token")
    ):
        raise ValueError("The fixture must leave bots disabled and the service unstarted.")
    return {"verified": True, "version": HOST_VERSION, "pluginId": PLUGIN_ID, "actions": ACTIONS}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare", help="generate a fresh fixture and print the external command plan")
    verify = commands.add_parser("verify", help="read only the isolated registration from that fixture")
    verify.add_argument("root", type=Path)
    verify.add_argument("--version-output", required=True)
    args = parser.parse_args()
    if sys.platform != "linux" or os.getuid() == 0 or os.geteuid() == 0:
        parser.error("This fixture is restricted to Linux non-root users.")
    try:
        result = _prepare() if args.command == "prepare" else _verify(args.root, args.version_output)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Fixture failed: {error}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
