"""Start only the AGENT Feishu app with an isolated BotMux profile and no chat shell."""

import json
import os
from pathlib import Path
import stat
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.delivery_botmux_config import _has_id, _runner_executable, _write_private
from tools.skill_runner import SkillRunner


ROOT = Path("/run/pineacam-agent")
PROJECT = Path(__file__).resolve().parents[1]


def _startup_library():
    """Only an administrator-installed library from the protected release may be loaded."""
    library = PROJECT / "native" / "libdoor_botmux.so"
    if library.resolve() != library or any(c.isspace() or c == ":" for c in str(library)):
        raise PermissionError("invalid BotMux startup library path")
    for path in (PROJECT, library.parent, library):
        entry = path.lstat()
        if entry.st_uid != 0 or entry.st_mode & 0o022:
            raise PermissionError("unprotected BotMux startup library")
    if not stat.S_ISREG(entry.st_mode):
        raise PermissionError("invalid BotMux startup library")
    return str(library)


def bot_config(app):
    if (not _has_id(app["app_id"], "cli_") or not _has_id(app["owner"], "ou_")
            or not app["app_secret"]):
        raise ValueError("paired app required")
    return {
        "name": "松果CAM-Agent", "larkAppId": app["app_id"], "larkAppSecret": app["app_secret"],
        "ownerOpenId": app["owner"], "allowedUsers": [app["owner"]],
        "allowedChatGroups": [], "p2pOpen": False, "p2pMode": "chat",
        "cliId": "remote-runner", "backendType": "remote-runner",
        "cliPathOverride": _runner_executable(PROJECT / "tools/skill_runner.py"),
        "remoteRunner": {"requiredCapabilities": ["start", "turn", "status"],
                         "expectedProvider": SkillRunner.provider},
        "defaultWorkingDir": str(PROJECT), "plugins": [], "lang": "zh",
        "maxLiveWorkers": 1, "idleSuspendMinutes": 15,
        "executionConcurrency": {"enabled": True, "totalPerBot": 1},
        "disableStreamingCard": False, "silentTurnReactions": True,
        "suppressResumeSuccessNotice": True, "hideClosedCardResumeCommand": True,
        "cotEnabled": False, "skillInjection": "off", "vcMeetingAgent": {"enabled": False},
        "trustSameOwnerBots": False, "acceptSlashFromBots": False, "autoGrantRequestCards": False,
        "autoInviteOwnerOnGroupAdd": False, "autoStartOnGroupJoin": False,
        "autoStartOnNewTopic": False, "soloGroupMentionBypass": False,
    }


def launch():
    if not os.geteuid() or ROOT.stat().st_uid != os.geteuid() or ROOT.stat().st_mode & 0o077:
        raise PermissionError("invalid bot account or runtime directory")
    os.umask(0o077)
    app = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "agent.json").read_bytes())
    settings = {
        "remoteAccess": False, "oauthRedirectBase": None, "plugins": [],
        "dashboard": {"publicReadOnly": False, "trustLocalPeer": False,
                      "enableLocalCliOpen": False, "chatBotDiscovery": False,
                      "tmuxOrphanSessionSweep": False},
        "maintenance": {"autoUpdate": {"enabled": False}, "autoRestart": {"enabled": False},
                        "notifyOnRestart": False, "notifyOnNewVersion": False,
                        "builtinCodexUpdateSource": "none"},
        "skills": {"trustProjectSkills": "off", "builtinInjection": "off"},
        "workflow": {"enabled": False}, "multiTopic": {"enabled": False},
    }
    for folder in ("data", "tmp"):
        (ROOT / folder).mkdir(mode=0o700)
    _write_private(ROOT / "config.json", settings)
    _write_private(ROOT / "bots.json", [bot_config(app)])
    env = dict(
        HOME=str(ROOT), SESSION_DATA_DIR=str(ROOT / "data"), TMPDIR=str(ROOT / "tmp"),
        BOTS_CONFIG=str(ROOT / "bots.json"), BOTMUX_GLOBAL_CONFIG_FILE=str(ROOT / "config.json"),
        LD_PRELOAD=_startup_library(),
        BOTMUX_NO_CLAIM="1", BOTMUX_BOT_INDEX="0", BUN_JSC_useJIT="false",
        BUN_JSC_useConcurrentGC="false", PATH="/usr/local/bin:/usr/bin:/bin",
        BOTMUX_DAEMON_IPC_BASE_PORT="19820", BOTMUX_WEB_PROXY_BASE_PORT="19920",
        WEB_HOST="127.0.0.1", BOTMUX_WORKER_HTTP_HOST="127.0.0.1",
        BOTMUX_DASHBOARD_HOST="127.0.0.1", PYTHONDONTWRITEBYTECODE="1",
        LANG="C.UTF-8", LC_ALL="C.UTF-8",
    )
    os.chdir(PROJECT)
    os.execve("/usr/local/bin/botmux", ["botmux", "__daemon"], env)


if __name__ == "__main__":
    launch()
