"""Independent notification-host tests using fake processes and loopback HTTP."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import stat
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Event, current_thread, main_thread
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from tools import delivery_botmux_host as host


PLUGIN_ID = "delivery-guard"
RELAY_PORT = 18769
SERVICE_UID = 54001
SERVICE_GID = 54002


class HostTestSupport(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(host, "ROOT", self.root))
        for operation in (
            "socket.socket.bind", "socket.socket.connect", "socket.create_connection",
            "socket.getaddrinfo", "os.execve", "os.system",
        ):
            mock = self.enterContext(patch(operation, side_effect=AssertionError(operation)))
            self.addCleanup(mock.assert_not_called)
        self.spawn = self.enterContext(patch(
            "subprocess.Popen", side_effect=AssertionError("No subprocesses in offline tests."),
        ))
        self.install = self.enterContext(patch(
            "subprocess.run", side_effect=AssertionError("No command execution in offline tests."),
        ))
        self.enterContext(patch("os.chdir"))

    def fake_root_stat(self, *, uid=SERVICE_UID, gid=SERVICE_GID, mode=0o700):
        real_lstat = Path.lstat

        def lstat(path):
            if path == self.root:
                return SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=stat.S_IFDIR | mode)
            return real_lstat(path)

        self.enterContext(patch.object(Path, "lstat", lstat))


class HostTest(HostTestSupport):
    def test_environment_pins_isolated_config_paths_without_inheriting_credentials(self):
        with patch.object(host.os, "environ", {
            "HOME": "unrelated-home",
            "CREDENTIALS_DIRECTORY": "unrelated-source",
            "BOTMUX_PLUGIN_CARD_ACTION_TOKEN": "fixture-external-token",
        }):
            env = host.environment()
        self.assertEqual(env["HOME"], str(self.root))
        self.assertEqual(env["SESSION_DATA_DIR"], str(self.root / "data"))
        self.assertEqual(env["BOTS_CONFIG"], str(self.root / "config" / "bots.json"))
        self.assertEqual(env["BOTMUX_GLOBAL_CONFIG_FILE"], str(self.root / "config" / "config.json"))
        self.assertEqual(env["BOTMUX_BOT_INDEX"], "0")
        self.assertEqual(env["BOTMUX_NO_CLAIM"], "1")
        for key in ("WEB_HOST", "BOTMUX_WORKER_HTTP_HOST", "BOTMUX_DASHBOARD_HOST"):
            self.assertEqual(env[key], "127.0.0.1")
        self.assertNotIn("CREDENTIALS_DIRECTORY", env)
        self.assertNotIn("BOTMUX_PLUGIN_CARD_ACTION_TOKEN", env)

    def test_root_token_setup_creates_separate_private_files_under_runtime_directory(self):
        self.fake_root_stat()
        self.enterContext(patch("os.geteuid", return_value=0, create=True))
        assign_owner = self.enterContext(patch("os.fchown", create=True))
        assign_mode = self.enterContext(patch("os.fchmod", create=True))
        fixture_tokens = ("O" * 43, "C" * 43)
        self.enterContext(patch.object(host.secrets, "token_urlsafe", side_effect=fixture_tokens))
        host.prepare_tokens()
        self.assertEqual((self.root / "owner.token").read_text(encoding="ascii"), fixture_tokens[0])
        self.assertEqual((self.root / "callback.token").read_text(encoding="ascii"), fixture_tokens[1])
        self.assertEqual(len(assign_owner.call_args_list), 2)
        self.assertTrue(all(args[1:] == (0, SERVICE_GID) for args, _ in assign_owner.call_args_list))
        self.assertEqual([args[1] for args, _ in assign_mode.call_args_list], [0o640, 0o640])

    def test_token_setup_rejects_nonprivate_runtime_before_writing(self):
        self.fake_root_stat(mode=0o755)
        self.enterContext(patch("os.geteuid", return_value=0, create=True))
        with self.assertRaises(PermissionError):
            host.prepare_tokens()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_root_cannot_launch_even_in_check_mode(self):
        self.enterContext(patch("os.geteuid", return_value=0, create=True))
        with self.assertRaises(PermissionError):
            host.launch(check=True)
        self.install.assert_not_called()
        self.spawn.assert_not_called()

    def test_different_service_uid_cannot_launch(self):
        self.fake_root_stat(uid=SERVICE_UID + 1)
        self.enterContext(patch("os.geteuid", return_value=SERVICE_UID, create=True))
        with self.assertRaises(PermissionError):
            host.launch(check=True)
        self.install.assert_not_called()
        self.spawn.assert_not_called()

    def test_health_checks_only_local_endpoint_and_valid_health_payload(self):
        with patch.object(host.http.client, "HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"ok":true}'
            self.assertTrue(host.ready(RELAY_PORT))
            connect.assert_called_once_with("127.0.0.1", RELAY_PORT, timeout=1)
            connect.return_value.request.assert_called_once_with("GET", "/health")
            connect.return_value.close.assert_called_once()
            for code, body in (
                (200, b'{"ok":false}'),
                (200, b"not JSON"),
                (200, b" " * 8193),
                (503, b'{"ok":true}'),
            ):
                with self.subTest(status=code, body_size=len(body)):
                    response.status = code
                    response.read.return_value = body
                    self.assertFalse(host.ready(RELAY_PORT))


class HostLifecycleTest(HostTestSupport):
    def isolate_lifecycle(self, *, health_ok=True):
        self.fake_root_stat()
        self.enterContext(patch("os.geteuid", return_value=SERVICE_UID, create=True))
        self.enterContext(patch.object(host.signal, "SIGALRM", 14, create=True))
        self.enterContext(patch.object(host.signal, "signal"))
        self.config = self.enterContext(patch.object(host, "generate_config"))
        self.plugin = self.enterContext(patch.object(host, "make_plugin"))
        self.enterContext(patch.object(host.secrets, "token_urlsafe", return_value="F" * 43))
        self.plugin_dir = self.root / ".botmux" / "plugins" / PLUGIN_ID
        self.token_path = self.plugin_dir / "private" / "card-actions.token"
        self.state_path = self.plugin_dir / "service.json"
        real_stat = Path.stat

        def stat_path(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if path == self.token_path.parent:
                return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700)
            return result

        self.enterContext(patch.object(Path, "stat", stat_path))

        def install_plugin(argv, **kwargs):
            self.assertEqual(argv, [host.BIN, "plugin", "install", "./plugin", "--link"])
            self.assertEqual(kwargs["env"], host.environment())
            self.assertFalse(kwargs.get("shell", False))
            self.plugin_dir.mkdir(parents=True)
            return CompletedProcess(argv, 0)

        self.install.side_effect = install_plugin
        self.relay_constructor = self.enterContext(patch.object(host, "RelayServer"))
        self.relay = self.relay_constructor.return_value.__enter__.return_value
        request_seen = Event()
        self.health_observations = []
        self.relay_observations = []

        def handle_request():
            self.relay_observations.append((current_thread(), self.state_path.exists()))
            request_seen.set()

        def check_health(port):
            reached = request_seen.wait(1)
            self.health_observations.append((port, reached, current_thread(), self.state_path.exists()))
            return reached and health_ok

        self.relay.handle_request.side_effect = handle_request
        self.enterContext(patch.object(host, "ready", side_effect=check_health))

    def assert_relay_healthy_before_registration(self):
        self.relay_constructor.assert_called_once_with(RELAY_PORT, "F" * 43)
        [observation] = self.health_observations
        port, reached, health_thread, already_registered = observation
        self.assertEqual(port, RELAY_PORT)
        self.assertTrue(reached)
        self.assertIsNot(health_thread, main_thread())
        self.assertFalse(already_registered)
        self.assertEqual(self.relay_observations[0], (main_thread(), False))

    def test_check_mode_installs_and_checks_relay_without_starting_daemon(self):
        self.isolate_lifecycle()
        with redirect_stdout(StringIO()):
            host.launch(check=True)
        self.install.assert_called_once()
        self.assert_relay_healthy_before_registration()
        self.assertFalse(self.state_path.exists())
        self.spawn.assert_not_called()
        self.assertEqual(self.config.call_args.args[1]["app_id"], "cli_test_notification")
        self.plugin.assert_called_once_with(
            self.root / "plugin", "/usr/bin/python3", host.BASE / "delivery_card_relay.py", RELAY_PORT,
        )

    def test_failed_health_does_not_register_plugin_or_launch_daemon(self):
        self.isolate_lifecycle(health_ok=False)
        with redirect_stdout(StringIO()), self.assertRaisesRegex(RuntimeError, "health"):
            host.launch(check=True)
        self.install.assert_called_once()
        self.assert_relay_healthy_before_registration()
        self.assertFalse(self.state_path.exists())
        self.assertFalse(self.token_path.exists())
        self.spawn.assert_not_called()

    def test_failed_official_install_does_not_open_relay_or_echo_command_output(self):
        self.isolate_lifecycle()
        self.install.side_effect = None
        self.install.return_value = CompletedProcess([], 8, stdout=b"synthetic private output")
        with redirect_stdout(StringIO()) as output, self.assertRaisesRegex(RuntimeError, "installation failed"):
            host.launch(check=True)
        self.install.assert_called_once()
        self.relay_constructor.assert_not_called()
        self.spawn.assert_not_called()
        self.assertFalse(self.state_path.exists())
        self.assertNotIn("synthetic private output", output.getvalue())

    def test_registration_exists_when_daemon_starts_and_is_removed_on_exit(self):
        self.isolate_lifecycle()
        credentials = self.root / "fixture-inputs"
        credentials.mkdir()
        app = {"app_id": "cli_offline_fixture", "app_secret": "fixture-only-secret"}
        pairing = {"app_id": app["app_id"], "open_id": "ou_fixture", "chat_id": "oc_fixture"}
        for name, data in (("app.json", app), ("binding.json", pairing)):
            (credentials / name).write_text(json.dumps(data), encoding="utf-8")
        child = MagicMock()
        child.__enter__.return_value = child
        child.poll.side_effect = [None, 7]
        child.returncode = 7

        def start_daemon(argv, **kwargs):
            self.assertEqual(argv, [host.BIN, "__daemon"])
            self.assertEqual(kwargs["env"], host.environment())
            self.assertFalse(kwargs.get("shell", False))
            self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8")), {
                "pluginId": PLUGIN_ID, "status": "online", "port": RELAY_PORT,
                "pid": host.os.getpid(), "version": "0.1.0", "supervisor": "systemd",
            })
            self.assertEqual(self.token_path.read_text(encoding="ascii"), "F" * 43)
            return child

        self.spawn.side_effect = start_daemon
        with (
            patch.object(host.os, "environ", {"CREDENTIALS_DIRECTORY": str(credentials)}),
            redirect_stdout(StringIO()) as output,
            self.assertRaisesRegex(RuntimeError, r"daemon exited \(7\)"),
        ):
            host.launch(check=False)
        self.assert_relay_healthy_before_registration()
        self.assertEqual(self.relay_observations, [(main_thread(), False), (main_thread(), True)])
        self.spawn.assert_called_once()
        self.config.assert_called_once_with(self.root / "config", app, pairing, host.BASE / "delivery_runner.py")
        self.assertFalse(self.state_path.exists())
        self.assertNotIn(app["app_secret"], output.getvalue())

    def test_daemon_spawn_failure_removes_active_service_registration(self):
        self.isolate_lifecycle()

        def fail_to_spawn(*_args, **_options):
            self.assertTrue(self.state_path.is_file())
            raise OSError("synthetic process failure")

        self.plugin_dir.mkdir(parents=True)
        self.spawn.side_effect = fail_to_spawn
        with redirect_stdout(StringIO()), self.assertRaisesRegex(OSError, "synthetic process failure"):
            host.run_gateway(host.environment(), check=False)
        self.assert_relay_healthy_before_registration()
        self.spawn.assert_called_once()
        self.assertFalse(self.state_path.exists())


if __name__ == "__main__":
    unittest.main()
