"""Generate the notification app's isolated BotMux 3.85.0 configuration."""

import json
import os
from pathlib import Path, PurePosixPath
import re
import stat


_ID = re.compile(r"[A-Za-z0-9_-]{1,160}")
_OWNER_TOKEN_FILE = "/run/pineacam-delivery/owner.token"
_PLUGIN = "delivery-guard"


def _has_id(value, prefix):
    return isinstance(value, str) and value.startswith(prefix) and _ID.fullmatch(value[len(prefix):]) is not None


def _validate_pairing(app, binding):
    if (
        not isinstance(app, dict) or app.keys() != {"app_id", "app_secret"}
        or not isinstance(binding, dict) or binding.keys() != {"app_id", "open_id", "chat_id"}
        or not _has_id(app["app_id"], "cli_") or app["app_id"] != binding["app_id"]
        or not _has_id(binding["open_id"], "ou_") or not _has_id(binding["chat_id"], "oc_")
    ):
        raise ValueError("The notification app and paired Feishu owner must match.")
    secret = app["app_secret"]
    if (
        not isinstance(secret, str) or not 0 < len(secret) <= 512
        or not secret.isascii() or not secret.isprintable() or any(char.isspace() for char in secret)
    ):
        raise ValueError("The notification app requires a valid secret.")


def _runner_executable(runner_path):
    value = os.fspath(runner_path)
    if (
        not isinstance(value, str) or not value.isprintable() or "\\" in value
        or not value.startswith("/") or value.startswith("//")
    ):
        raise ValueError("The delivery runner must be an absolute POSIX executable path.")
    path = PurePosixPath(value)
    if not path.name or str(path) != value or ".." in path.parts:
        raise ValueError("The delivery runner must be an absolute POSIX executable path.")
    # The configured path names a deployment-host file. Do not run or resolve it.
    return str(path)


def _runtime_directory(root):
    path = Path(root)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("The isolated runtime root must be an absolute, real directory.")
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("The isolated runtime root must be a directory.")
    if hasattr(os, "geteuid") and (info.st_uid != os.geteuid() or info.st_mode & 0o022):
        raise ValueError("The runtime root must be owned by the caller and protected from other writers.")
    if any(path.iterdir()):
        raise ValueError("The isolated runtime root must be empty.")
    return path.resolve(strict=True)


def _write_private(path, contents):
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o600)
            json.dump(contents, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def generate_config(root, app, binding, runner_path):
    """Write new bots.json and config.json under an empty owned directory.

    Return their paths in that order. The caller starts the isolated daemon only
    after creation succeeds and pins both config paths in its environment.
    """
    _validate_pairing(app, binding)
    runner = _runner_executable(runner_path)
    directory = _runtime_directory(root)
    workspace = directory / "workspace"
    bot = {
        "larkAppId": app["app_id"],
        "larkAppSecret": app["app_secret"],
        "ownerOpenId": binding["open_id"],
        "allowedUsers": [binding["open_id"]],
        "allowedChatGroups": [],
        "p2pOpen": False,
        "p2pMode": "chat",
        "cliId": "remote-runner",
        "backendType": "remote-runner",
        "cliPathOverride": runner,
        "remoteRunner": {
            "requiredCapabilities": ["start", "turn", "status"],
            "expectedProvider": "pineacam-delivery",
        },
        "env": {"DELIVERY_BOTMUX_TOKEN_FILE": _OWNER_TOKEN_FILE, "DELIVERY_BOTMUX_PORT": "18768"},
        "defaultWorkingDir": str(workspace),
        "plugins": [_PLUGIN],
        "lang": "zh",
        "maxLiveWorkers": 1,
        "idleSuspendMinutes": 1,
        "executionConcurrency": {"enabled": True, "totalPerBot": 1},
        "disableStreamingCard": True,
        "silentTurnReactions": True,
        "suppressResumeSuccessNotice": True,
        "hideClosedCardResumeCommand": True,
        "cotEnabled": False,
        "skillInjection": "off",
        "vcMeetingAgent": {"enabled": False},
        "trustSameOwnerBots": False,
        "acceptSlashFromBots": False,
        "autoGrantRequestCards": False,
        "autoInviteOwnerOnGroupAdd": False,
        "autoStartOnGroupJoin": False,
        "autoStartOnNewTopic": False,
        "soloGroupMentionBypass": False,
    }
    settings = {
        "remoteAccess": False,
        "oauthRedirectBase": None,
        "plugins": [],
        "dashboard": {
            "publicReadOnly": False,
            "trustLocalPeer": False,
            "enableLocalCliOpen": False,
            "chatBotDiscovery": False,
            "tmuxOrphanSessionSweep": False,
        },
        "maintenance": {
            "autoUpdate": {"enabled": False},
            "autoRestart": {"enabled": False},
            "notifyOnRestart": False,
            "notifyOnNewVersion": False,
            "builtinCodexUpdateSource": "none",
        },
        "skills": {"trustProjectSkills": "off", "builtinInjection": "off"},
        "workflow": {"enabled": False},
        "multiTopic": {"enabled": False},
    }
    bots_path, config_path = directory / "bots.json", directory / "config.json"
    workspace.mkdir(mode=0o700)
    created = []
    try:
        for path, data in ((config_path, settings), (bots_path, [bot])):
            _write_private(path, data)
            created.append(path)
    except BaseException:
        for path in created:
            path.unlink()
        workspace.rmdir()
        raise
    return bots_path, config_path
