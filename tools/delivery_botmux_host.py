"""Start only the notification app in its own systemd runtime directory."""
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
from threading import Thread
import subprocess
import sys
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.delivery_botmux_config import generate_config
from tools.delivery_botmux_plugin import make_plugin
from tools.delivery_card_relay import RelayServer, _raise_timeout

BASE = Path(__file__).resolve().parent
ROOT = Path('/run/pineacam-delivery')
BIN = '/usr/local/bin/botmux'


def prepare_tokens():
    """Run as ExecStartPre after systemd allocates the isolated service UID."""
    info = ROOT.lstat()
    if not ROOT.is_dir() or ROOT.is_symlink() or not info.st_gid or info.st_mode & 0o077:
        raise PermissionError("Not a private runtime directory")
    for name in ('owner.token', 'callback.token'):
        with (ROOT / name).open('xb') as f:
            os.fchown(f.fileno(), 0, info.st_gid)
            os.fchmod(f.fileno(), 0o640)
            f.write(secrets.token_urlsafe(32).encode('ascii'))


def environment():
    return dict(
        HOME=str(ROOT), SESSION_DATA_DIR=str(ROOT / 'data'), TMPDIR=str(ROOT / 'tmp'),
        BOTMUX_GLOBAL_CONFIG_FILE=str(ROOT / 'config/config.json'),
        BOTS_CONFIG=str(ROOT / 'config/bots.json'), LANG='C.UTF-8', LC_ALL='C.UTF-8',
        BOTMUX_NO_CLAIM='1', BOTMUX_BOT_INDEX='0', BUN_JSC_useJIT='false',
        BUN_JSC_useConcurrentGC='false', PATH='/usr/local/bin:/usr/bin:/bin',
        BOTMUX_DAEMON_IPC_BASE_PORT='19620', BOTMUX_WEB_PROXY_BASE_PORT='19720',
        WEB_HOST='127.0.0.1', BOTMUX_WORKER_HTTP_HOST='127.0.0.1',
        BOTMUX_DASHBOARD_HOST='127.0.0.1', PYTHONDONTWRITEBYTECODE='1',
    )


def ready(port):
    con = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        con.request('GET', '/health')
        resp = con.getresponse()
        raw = resp.read(8193)
        if resp.status != 200 or len(raw) > 8192:
            return False
        body = json.loads(raw)
        return isinstance(body, dict) and body.get('ok') is True
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return False
    finally:
        con.close()


def launch(check):
    if os.geteuid() == 0 or ROOT.lstat().st_uid != os.geteuid():
        raise PermissionError("Expected the notification service user")
    os.chdir(ROOT)
    env = environment()
    for name in ('tmp', 'data', 'config'):
        (ROOT / name).mkdir(mode=0o700)
    if check:
        app = {'app_id': 'cli_test_notification', 'app_secret': 'offline-test'}
        binding = {'app_id': app['app_id'], 'open_id': 'ou_test', 'chat_id': 'oc_test'}
    else:
        cred = Path(os.environ['CREDENTIALS_DIRECTORY'])
        app, binding = (json.loads((cred / f).read_bytes()) for f in ('app.json', 'binding.json'))
    generate_config(ROOT / 'config', app, binding, BASE / 'delivery_runner.py')
    make_plugin(ROOT / 'plugin', '/usr/bin/python3', BASE / 'delivery_card_relay.py', 18769)
    result = subprocess.run([BIN, 'plugin', 'install', './plugin', '--link'], env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=20)
    if result.returncode:
        raise RuntimeError(f"Plugin installation failed ({result.returncode})")
    print('notification plugin installed', flush=True)
    run_gateway(env, check)


def run_gateway(env, check):
    # The device kernel lacks /proc/self/ns/pid. Run the authenticated relay
    # in systemd's foreground process and register its actual listening socket.
    directory = ROOT / '.botmux/plugins/delivery-guard'
    if directory.is_symlink() or not directory.is_dir():
        raise RuntimeError("Plugin is not installed here")
    private = directory / 'private'
    private.mkdir(mode=0o700, exist_ok=True)
    if private.is_symlink() or private.stat().st_mode & 0o077:
        raise PermissionError("Expected a private plugin directory")
    token = secrets.token_urlsafe(32)
    signal.signal(signal.SIGALRM, _raise_timeout)
    state = directory / 'service.json'
    with RelayServer(18769, token) as relay:
        relay.timeout = .5
        passed = []
        thread = Thread(target=lambda: passed.append(ready(18769)), daemon=True)
        thread.start()
        relay.handle_request()
        thread.join(1.5)
        if passed != [True]:
            raise RuntimeError('No local plugin health response')
        with (private / 'card-actions.token').open('x') as f:
            f.write(token)
        with state.open('x') as f:
            json.dump({'pluginId': 'delivery-guard', 'status': 'online',
                       'port': 18769, 'pid': os.getpid(), 'version': '0.1.0',
                       'supervisor': 'systemd'}, f)
        try:
            print('notification relay ready', flush=True)
            if check:
                return
            with subprocess.Popen([BIN, '__daemon'], env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as bot:
                while bot.poll() is None:
                    relay.handle_request()
                raise RuntimeError(f"Notification daemon exited ({bot.returncode})")
        finally:
            state.unlink(missing_ok=True)


if __name__ == '__main__':
    os.umask(0o077)
    if sys.argv[1:] == ['--tokens'] and os.geteuid() == 0:
        prepare_tokens()
    elif sys.argv[1:] in (['--run'], ['--check']):
        launch(sys.argv[1] == '--check')
    else:
        raise SystemExit('Expected --tokens, --check or --run')
