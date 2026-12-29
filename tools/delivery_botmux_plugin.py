"""Build the delivery card plugin for standalone BotMux 3.85.0."""

import json
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory


PLUGIN_ID = "delivery-guard"
CARD_ENDPOINT = "/botmux/card-actions/v1"
CARD_ACTIONS = ("delivery.start", "delivery.standby", "delivery.stop")


def _absolute_host_path(value):
    path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts or "\x00" in str(path):
        raise ValueError("expected an absolute path on the BotMux host")
    return str(path)


def make_plugin(directory, python_path, relay_path, port):
    """Publish the plugin in a new or empty directory and return its path.

    BotMux starts the existing relay script directly using the fixed Python
    executable. The relay owns authentication, loopback binding and callbacks.
    """
    python = _absolute_host_path(python_path)
    relay = _absolute_host_path(relay_path)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("expected a fixed TCP port from 1 to 65535")

    package = {
        "name": "botmux-plugin-delivery-guard",
        "version": "0.1.0",
        "type": "module",
        "keywords": ["botmux-plugin"],
        "botmux": {"id": PLUGIN_ID, "service": {"mode": "manual"}},
    }
    card_actions = {"schemaVersion": 1, "endpoint": CARD_ENDPOINT, "actions": CARD_ACTIONS}
    service = {
        "mode": "manual",
        "port": port,
        "pm2": {
            "script": python,
            "args": ["-E", "-s", "-B", relay],
            "envInheritance": "system",
            "autorestart": False,
        },
    }

    destination = Path(directory).absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temporary:
        staging = Path(temporary) / "plugin"
        for name, declaration, prefix in (
            ("package.json", package, ""),
            ("dist/card-actions/index.json", card_actions, ""),
            ("dist/service/index.js", service, "export default "),
        ):
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((prefix + json.dumps(declaration, indent=2) + "\n").encode("utf-8"))

        if destination.is_symlink() or destination.exists():
            if destination.is_symlink() or not destination.is_dir() or any(destination.iterdir()):
                raise FileExistsError(f"plugin destination is not an empty directory: {destination}")
            destination.rmdir()
        staging.rename(destination)
    return destination
