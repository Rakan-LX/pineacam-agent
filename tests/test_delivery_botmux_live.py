"""Independent offline checks for the BotMux delivery console mode."""

from contextlib import ExitStack, redirect_stderr
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from core.permissions import OwnerBinding, Task
from native.video.maix_avc import AccessUnit
from tests import live_delivery
from tests.live_console import HEARTBEAT_SECONDS, IDLE_SECONDS, Rejected
from tests.test_delivery_live import AVC
from tools import delivery_botmux_config
from tools.delivery_cards import DeliveryCards


RULE = "今天有快递送来，请让快递员放在门口的置物凳上，放置后核实位置。"
UPDATED_RULE = "今天请让快递员把快递放在门口的桌子上，放好后核实位置。"
APP = "cli_notification_fixture"
CHAT = "oc_fixture_private"
OWNER = "ou_fixture_owner"


class OfflineTest(unittest.TestCase):
    def setUp(self):
        for operation in (
            "socket.socket.connect",
            "socket.socket.bind",
            "socket.create_connection",
            "socket.getaddrinfo",
            "subprocess.Popen",
            "os.system",
        ):
            blocked = self.enterContext(patch(operation, side_effect=AssertionError(operation)))
            self.addCleanup(blocked.assert_not_called)


class EntryPointTest(OfflineTest):
    def setUp(self):
        super().setUp()
        self.base = ["--hardware", "--live-map", "--port", str(live_delivery.PORT)]

    def test_botmux_inbox_is_exclusive_with_old_inbox_and_manual_rule(self):
        for other in (["--feishu-inbox"], ["--rule", RULE]):
            with self.subTest(other=other), redirect_stderr(StringIO()) as errors:
                with self.assertRaises(SystemExit) as rejected:
                    live_delivery.main([*self.base, "--botmux-inbox", *other])
                self.assertEqual(rejected.exception.code, 2)
                self.assertIn("--botmux-inbox", errors.getvalue())

    def test_botmux_entry_wires_keepalive_mode_and_keeps_push_enabled(self):
        with (
            patch("tests.live_delivery.sys.platform", "linux"),
            patch.dict("sys.modules", {"resource": SimpleNamespace(RLIMIT_CORE=1, setrlimit=Mock())}),
            patch("tests.live_delivery.os", SimpleNamespace(environ={}, umask=Mock())),
            patch("tests.live_delivery.signal", Mock(SIGTERM=15, SIGINT=2)),
            patch("tests.live_delivery.BotmuxInbox") as inbox,
            patch("tests.live_delivery.DeliveryConsole") as console,
            patch("tests.live_delivery.Server") as server,
        ):
            console.return_value.maintain.return_value = True
            self.assertEqual(live_delivery.main([*self.base, "--botmux-inbox", "--push-video"]), 0)
        options = console.call_args.kwargs
        self.assertIs(options["keep_inbox_open"], True)
        self.assertIs(options["push_video"], True)
        self.assertIs(options["rule_source"], inbox.return_value)
        self.assertIs(options["pickup_warmup"], live_delivery._warm_pickup_dependencies)
        inbox.return_value.open.assert_called_once()
        self.assertIsInstance(inbox.return_value.open.call_args.args[0], ExitStack)
        self.assertIs(inbox.return_value.open.call_args.args[1], console.return_value)
        server.assert_called_once_with(live_delivery.PORT, console.return_value)

    def test_botmux_inbox_open_wires_paired_binding_store_and_distinct_tokens(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        binding_path = folder / "pair.json"
        binding_path.write_text(
            f'{{"open_id":"{OWNER}","chat_id":"{CHAT}","app_id":"{APP}"}}',
            encoding="utf-8",
        )
        owner_path = folder / "owner.token"
        callback_path = folder / "callback.token"
        store_path = folder / "private" / "delivery.sqlite"
        console = Mock()
        inbox = live_delivery.BotmuxInbox()
        binding = OwnerBinding(OWNER, CHAT)
        token_source = {owner_path: "fixture-runner-token", callback_path: "fixture-card-token"}
        with (
            patch.multiple(
                live_delivery, CARD_BINDING=binding_path, CARD_STORE=store_path,
                OWNER_TOKEN=owner_path, CALLBACK_TOKEN=callback_path,
            ),
            patch("tools.delivery_runner._read_token", side_effect=token_source.__getitem__) as read,
            patch("tools.delivery_card_transport.FeishuCardTransport") as transport,
            patch("tools.delivery_card_server.DeliveryCardServer") as server,
            patch.object(DeliveryCards, "set_card_updater", autospec=True) as updater,
            ExitStack() as stack,
        ):
            inbox.open(stack, console)
            self.assertEqual(inbox.snapshot()["status"], "waiting")
            self.assertTrue(store_path.is_file())
            transport.assert_called_once_with(binding, APP)
            server.assert_called_once_with(
                inbox._cards, transport.return_value, token_source[owner_path],
                token_source[callback_path], port=live_delivery.CARD_PORT,
            )
            updater.assert_called_once_with(
                inbox._cards, transport.return_value.update_card,
                notify=transport.return_value.send_duty_end, interval=.5, timeout=45.0, settle_delay=3.0,
            )
            self.assertEqual(read.call_args_list, [call(owner_path), call(callback_path)])


class SyntheticSession:
    def __init__(self, *, microphone, release_gate=None):
        self.microphone = microphone
        self.release_gate = release_gate
        self.active = False
        self.closing = Event()
        self.closed = Event()

    def __enter__(self):
        self.active = True
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.closing.set()
        if self.release_gate is not None:
            self.release_gate.wait(2)
        self.active = False
        self.closed.set()

    def status(self):
        return {"active": self.active, "microphone": self.microphone}


class BotmuxConsoleTest(OfflineTest):
    def setUp(self):
        super().setUp()
        self.task = Task("delivery", 1, "delivery", RULE, frozenset(), 1, CHAT)
        self.sessions = []
        self.streams = []
        self.microphone = True
        self.release_gate = None
        self.inbox = live_delivery.BotmuxInbox()
        self.rule = {"rule": RULE, "revision": self.task.version, "status": "ready"}
        self.inbox._cards = SimpleNamespace(snapshot=lambda: dict(self.rule))
        self.console = self.console_fixture(keep_inbox_open=True, source=self.inbox)
        self.inbox._console = self.console

    def console_fixture(self, *, keep_inbox_open, source=None):
        realtime = Mock(side_effect=AssertionError("no model calls in offline preview"))
        self.addCleanup(realtime.assert_not_called)
        console = live_delivery.DeliveryConsole(
            realtime_factory=realtime, stream=self.synthetic_preview, hardware=False,
            session_factory=self.session, rule_source=source, keep_inbox_open=keep_inbox_open,
        )
        self.addCleanup(lambda: self.until(lambda: console.maintain(shutdown=True)))
        return console

    def synthetic_preview(self, stop, publish, *, agent_camera, **_options):
        self.streams.append(agent_camera)
        count = 0
        while not stop.is_set():
            count += 1
            now = monotonic()
            publish(AccessUnit(now, AVC, True, count, count, .001, now, 30, 30))
            stop.wait(.01)

    def session(self, camera, *, hardware, rule, **_options):
        session = SyntheticSession(microphone=self.microphone, release_gate=self.release_gate)
        self.sessions.append((camera, hardware, rule, session))
        return session

    def until(self, check):
        limit = monotonic() + 2
        while monotonic() < limit:
            if check():
                return
            sleep(.01)
        self.fail("The synthetic console did not reach the expected state.")

    def start_preview(self):
        self.console.act("start")
        self.until(lambda: self.console.snapshot()["camera"] == "live")

    def test_no_browser_preview_means_card_cannot_start_media(self):
        self.assertEqual(self.console.snapshot()["delivery"]["rule"], RULE)
        with self.assertRaises(RuntimeError):
            self.inbox.set_state(self.task, True)
        self.assertFalse(self.inbox.read_state(self.task))
        self.assertEqual(self.streams, [])
        self.assertEqual(self.sessions, [])

    def test_versioned_duty_start_stop_keeps_same_avc_stream_and_heartbeat(self):
        self.start_preview()
        heartbeat = self.console.last_heartbeat
        self.assertIs(self.inbox.set_state(self.task, True), True)
        self.assertIs(self.inbox.read_state(self.task), True)
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.sessions[0][:3], (self.streams[0], False, RULE))
        self.assertEqual(self.console.last_heartbeat, heartbeat)

        stale = replace(self.task, version=0)
        altered = replace(self.task, text=UPDATED_RULE)
        for wrong in (stale, altered):
            with self.subTest(task=wrong):
                with self.assertRaises(RuntimeError):
                    self.inbox.set_state(wrong, False)
                self.assertIsNone(self.inbox.read_state(wrong))
                self.assertIs(self.inbox.read_state(self.task), True)
        with self.assertRaises(Rejected):
            self.console.act("pause", task=self.task)

        self.assertIs(self.inbox.set_state(self.task, False), False)
        self.assertIs(self.inbox.read_state(self.task), False)
        ended_at = self.console.snapshot()["frame_id"]
        self.until(lambda: self.console.snapshot()["frame_id"] > ended_at)
        self.assertTrue(self.sessions[0][-1].closed.is_set())
        self.assertEqual(len(self.streams), 1)
        self.assertEqual(self.console.last_heartbeat, heartbeat)

    def test_heartbeat_and_idle_stop_media_but_console_keeps_accepting_task_updates(self):
        self.start_preview()
        self.inbox.set_state(self.task, True)
        with self.console.lock:
            self.console.last_heartbeat = monotonic() - HEARTBEAT_SECONDS - 1
        self.assertFalse(self.console.maintain())
        self.until(lambda: self.console.snapshot()["camera"] == "paused")
        self.until(lambda: self.inbox.read_state(self.task) is False)
        self.assertEqual(self.console.snapshot()["delivery"]["end"], "heartbeat_lost")

        with self.console.lock:
            self.console.last_heartbeat = monotonic() - IDLE_SECONDS - 1
        self.rule.update(rule=UPDATED_RULE, revision=self.task.version + 1)
        self.assertFalse(self.console.maintain())
        state = self.console.snapshot()
        self.assertFalse(state["closing"])
        self.assertEqual(state["delivery"]["rule"], UPDATED_RULE)
        self.assertEqual(state["delivery"]["rule_revision"], self.task.version + 1)
        self.assertIsNone(self.inbox.read_state(self.task))
        self.start_preview()
        self.assertEqual(len(self.streams), 2)

    def test_slow_microphone_start_is_pending_then_runs_without_cancelling_session(self):
        self.microphone = False
        self.start_preview()
        with patch("tests.live_delivery.CARD_DUTY_TIMEOUT", .10):
            self.assertEqual(self.inbox.set_state(self.task, True), "starting")
        self.assertIsNone(self.inbox.read_state(self.task))
        self.assertEqual(len(self.sessions), 1)
        session = self.sessions[0][-1]
        self.assertFalse(session.closing.is_set())
        self.assertFalse(session.closed.is_set())
        session.microphone = True
        self.until(lambda: self.inbox.read_state(self.task) is True)
        frame = self.console.snapshot()["frame_id"]
        self.until(lambda: self.console.snapshot()["frame_id"] > frame)
        self.assertEqual(self.console.snapshot()["camera"], "live")
        self.assertEqual(len(self.streams), 1)

    def test_pending_start_can_be_stopped_without_waiting_for_microphone(self):
        self.microphone = False
        self.start_preview()
        with patch("tests.live_delivery.CARD_DUTY_TIMEOUT", .10):
            self.assertEqual(self.inbox.set_state(self.task, True), "starting")
            self.assertIn(self.inbox.set_state(self.task, False), (False, "stopping"))
        self.until(lambda: self.inbox.read_state(self.task) is False)
        self.assertTrue(self.sessions[0][-1].closed.is_set())
        frame = self.console.snapshot()["frame_id"]
        self.until(lambda: self.console.snapshot()["frame_id"] > frame)
        self.assertEqual(len(self.streams), 1)

    def test_replacing_an_unconfirmed_task_releases_only_its_session(self):
        self.microphone = False
        self.start_preview()
        with patch("tests.live_delivery.CARD_DUTY_TIMEOUT", .10):
            self.assertEqual(self.inbox.set_state(self.task, True), "starting")
        old = self.sessions[0][-1]
        next_task = replace(self.task, text=UPDATED_RULE, version=self.task.version + 1)
        self.rule.update(rule=next_task.text, revision=next_task.version)
        self.assertEqual(self.console.snapshot()["delivery"]["rule"], UPDATED_RULE)
        self.until(old.closed.is_set)
        self.assertIsNone(self.inbox.read_state(self.task))
        with self.assertRaises(RuntimeError):
            self.inbox.set_state(self.task, False)
        self.assertIs(self.inbox.read_state(next_task), False)
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(len(self.streams), 1)
        self.assertEqual(self.console.snapshot()["camera"], "live")

    def test_stop_does_not_confirm_until_session_cleanup_finishes(self):
        self.release_gate = Event()
        self.addCleanup(self.release_gate.set)
        self.start_preview()
        self.inbox.set_state(self.task, True)
        with patch("tests.live_delivery.CARD_DUTY_TIMEOUT", .10):
            self.assertEqual(self.inbox.set_state(self.task, False), "stopping")
        session = self.sessions[0][-1]
        self.assertTrue(session.closing.is_set())
        self.assertIsNone(self.inbox.read_state(self.task))
        self.release_gate.set()
        self.until(lambda: self.inbox.read_state(self.task) is False)
        self.assertTrue(session.closed.is_set())

    def test_web_quit_pauses_botmux_preview_and_still_closes_legacy_console(self):
        self.start_preview()
        self.assertFalse(self.console.act("quit")["closing"])
        self.until(lambda: self.console.snapshot()["camera"] == "paused")
        self.assertFalse(self.console.maintain())
        self.start_preview()
        self.assertEqual(len(self.streams), 2)

        legacy = self.console_fixture(keep_inbox_open=False)
        self.assertTrue(legacy.act("quit")["closing"])
        self.assertTrue(legacy.maintain())


class BotmuxConfigurationTest(OfflineTest):
    def setUp(self):
        super().setUp()
        self.generate = delivery_botmux_config.generate_config
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = {"app_id": APP, "app_secret": "fixture-only-app-secret"}
        self.binding = {"app_id": APP, "open_id": OWNER, "chat_id": CHAT}
        self.runner = "/opt/pineacam delivery/tools/delivery_runner.py"

    def test_config_produces_one_paired_notification_runner_and_private_files(self):
        bots_path, config_path = self.generate(self.root, self.app, self.binding, self.runner)
        self.assertEqual((bots_path, config_path), (self.root / "bots.json", self.root / "config.json"))
        [bot] = json.loads(bots_path.read_text(encoding="utf-8"))
        settings = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(bot["larkAppId"], APP)
        self.assertEqual(bot["larkAppSecret"], self.app["app_secret"])
        self.assertEqual(bot["ownerOpenId"], OWNER)
        self.assertEqual(bot["allowedUsers"], [OWNER])
        self.assertEqual(bot["allowedChatGroups"], [])
        self.assertIs(bot["p2pOpen"], False)
        self.assertEqual(bot["p2pMode"], "chat")
        self.assertEqual(bot["plugins"], ["delivery-guard"])
        self.assertEqual((bot["cliId"], bot["backendType"]), ("remote-runner", "remote-runner"))
        self.assertEqual(bot["cliPathOverride"], self.runner)
        self.assertEqual(bot["remoteRunner"]["expectedProvider"], "pineacam-delivery")
        self.assertEqual(set(bot["remoteRunner"]["requiredCapabilities"]), {"start", "turn", "status"})
        self.assertEqual(bot["env"]["DELIVERY_BOTMUX_PORT"], str(live_delivery.CARD_PORT))
        self.assertTrue(bot["env"]["DELIVERY_BOTMUX_TOKEN_FILE"].startswith("/"))
        self.assertNotIn(self.app["app_secret"], json.dumps(bot["env"]))
        self.assertNotIn(self.app["app_secret"], config_path.read_text(encoding="utf-8"))
        self.assertEqual(Path(bot["defaultWorkingDir"]), self.root / "workspace")
        self.assertTrue((self.root / "workspace").is_dir())
        self.assertIs(settings["remoteAccess"], False)
        self.assertIsNone(settings["oauthRedirectBase"])
        self.assertEqual(settings["plugins"], [])
        for setting in ("publicReadOnly", "trustLocalPeer", "enableLocalCliOpen", "chatBotDiscovery"):
            self.assertIs(settings["dashboard"][setting], False)
        self.assertEqual(settings["skills"], {"trustProjectSkills": "off", "builtinInjection": "off"})
        self.assertIs(settings["maintenance"]["autoUpdate"]["enabled"], False)
        self.assertIs(settings["maintenance"]["autoRestart"]["enabled"], False)
        self.assertIs(settings["maintenance"]["notifyOnRestart"], False)
        self.assertIs(settings["maintenance"]["notifyOnNewVersion"], False)
        self.assertIs(settings["workflow"]["enabled"], False)
        self.assertIs(settings["multiTopic"]["enabled"], False)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(bots_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o600)

    def test_rejects_mismatched_app_and_untrusted_runner_path_before_writing(self):
        for app, binding, runner in (
            (self.app, {**self.binding, "app_id": "cli_other"}, self.runner),
            (self.app, {**self.binding, "chat_id": "ou_wrong_type"}, self.runner),
            (self.app, self.binding, "relative/runner.py"),
            (self.app, self.binding, "/opt/../runner.py"),
            (self.app, self.binding, "//example.invalid/opt/runner.py"),
            ({**self.app, "app_secret": ""}, self.binding, self.runner),
        ):
            with self.subTest(case=runner, chat=binding["chat_id"]):
                with self.assertRaises(ValueError):
                    self.generate(self.root, app, binding, runner)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_refuses_to_overwrite_nonempty_configuration_directory(self):
        sentinel = self.root / "prior-config.json"
        sentinel.write_text("synthetic prior configuration", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.generate(self.root, self.app, self.binding, self.runner)
        self.assertEqual(list(self.root.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "synthetic prior configuration")

    def test_partial_write_leaves_no_active_configuration_or_workspace(self):
        original = delivery_botmux_config._write_private

        def write(path, data):
            if path.name == "bots.json":
                raise OSError("simulated second write failure")
            original(path, data)

        with patch("tools.delivery_botmux_config._write_private", side_effect=write):
            with self.assertRaises(OSError):
                self.generate(self.root, self.app, self.binding, self.runner)
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
