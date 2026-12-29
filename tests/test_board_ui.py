"""Offline unit tests for the 640x480 board UI state engine, renderer, and LAN sync server."""

import http.client
import json
from threading import Thread
import sys
from unittest.mock import patch
import time
import unittest

from ui.board_message import (
    CONNECTING, DISPLAY_SCHEMA, DONE, LISTENING, SPEAKING, STANDBY, STOPPING, THINKING, UNAVAILABLE,
    PublicHint, ScreenMessage,
)
from ui.board_renderer import BoardRenderer, VIDEO
from ui.board_state import (
    BoardUIEngine, DeliveryStatusMapper, DeliveryStatusPoller, PHASES, WAVE_BARS, _local_status, _wifi_link,
)
from ui.board_sync import BoardSyncServer


class FakeClock:
    def __init__(self, start=100.0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def advance(self, seconds: float):
        self.t += seconds


class TestBoardUIStateAndMapping(unittest.TestCase):
    def test_status_mapper_covers_full_delivery_lifecycle(self):
        clock = FakeClock(10.0)
        mapper = DeliveryStatusMapper(clock=clock)

        # Idle -> standby
        phase, fps, connected = mapper.update({"capture_fps": None, "delivery": {"state": "idle"}})
        self.assertEqual((phase, fps, connected), ("standby", None, True))

        # Running before model connects -> connecting
        clock.advance(0.5)
        phase, fps, _ = mapper.update({
            "capture_fps": 30.0,
            "delivery": {"state": "running", "rule_revision": 7, "model_connected": False, "playback_frames": 0},
        })
        self.assertEqual((phase, fps), ("connecting", 30.0))

        # Connected & listening
        clock.advance(0.5)
        phase, _, _ = mapper.update({
            "capture_fps": 30.0,
            "delivery": {"state": "running", "rule_revision": 7, "active": True, "microphone": True,
                         "model_connected": True, "playback_frames": 0},
        })
        self.assertEqual(phase, "listening")

        # Playback increments -> speaking
        clock.advance(0.4)
        phase, _, _ = mapper.update({
            "capture_fps": 30.0,
            "delivery": {"state": "running", "rule_revision": 7, "active": True, "microphone": True,
                         "model_connected": True, "playback_frames": 12},
        })
        self.assertEqual(phase, "speaking")

        # Playback stops and verifying placement -> thinking
        clock.advance(1.5)
        phase, _, _ = mapper.update({
            "capture_fps": 29.9,
            "delivery": {
                "state": "running",
                "rule_revision": 7,
                "active": True,
                "microphone": True,
                "model_connected": True,
                "playback_frames": 12,
                "progress": "at_target",
            },
        })
        self.assertEqual(phase, "thinking")

        # Completed -> brief done celebration, then standby
        clock.advance(0.5)
        phase, _, _ = mapper.update({
            "capture_fps": None,
            "delivery": {
                "state": "idle",
                "end": "completed",
                "placement": "confirmed",
                "rule_revision": 7,
                "playback_frames": 12,
            },
        })
        self.assertEqual(phase, "done")

        clock.advance(3.5)
        phase, _, _ = mapper.update({
            "capture_fps": None,
            "delivery": {
                "state": "idle",
                "end": "completed",
                "placement": "confirmed",
                "rule_revision": 7,
                "playback_frames": 12,
            },
        })
        self.assertEqual(phase, "standby")

    def test_sync_dict_only_exposes_standby_or_working_and_never_leaks_rule(self):
        clock = FakeClock(50.0)
        engine = BoardUIEngine(clock=clock, wall_clock=lambda: 1798268000.0, seed=42)
        secret_rule = "手机号尾号1234 取件码5678 请放在门口黑色置物凳"
        state = engine.step({
            "capture_fps": 30.0,
            "delivery": {
                "state": "running",
                "model_connected": True,
                "active": True,
                "microphone": True,
                "rule": secret_rule,
                "playback_frames": 3,
            },
        })
        self.assertEqual(state.mode, "working")
        self.assertEqual(state.mode_label, "工作中")
        self.assertEqual(state.phase, "listening")  # An initial playback total is not a new sound.
        self.assertEqual(len(state.wave), WAVE_BARS)

        exported = state.to_sync_dict()
        dumped = json.dumps(exported, ensure_ascii=False)
        self.assertNotIn("1234", dumped)
        self.assertNotIn("5678", dumped)
        self.assertNotIn("置物凳", dumped)
        self.assertNotIn("rule", exported)
        self.assertEqual(exported["mode_label"], "工作中")

    def test_renewal_timeout_and_pause_never_turn_into_another_open(self):
        clock = FakeClock()
        poller = DeliveryStatusPoller()
        with patch("ui.board_state.time.monotonic", clock), patch.object(
            poller, "_panel_request", side_effect=[202, None, 409, 409, 202, 202],
        ) as send:
            poller._update_preview()
            send.assert_not_called()
            for _ in range(4):
                poller.set_preview(True)
                poller._update_preview()
                clock.advance(1.1)
            # Without another render, release even if the poller is still healthy.
            clock.advance(2)
            poller._update_preview()
            poller.set_preview(True)
            poller._update_preview()
            self.assertEqual([item.args[0] for item in send.call_args_list],
                             ["open", "tick", "tick", "tick", "close", "open"])

    def test_demo_cycle_advances_through_all_phases(self):
        clock = FakeClock(0.0)
        engine = BoardUIEngine(clock=clock, wall_clock=lambda: 1798268000.0, seed=7)
        engine.set_demo_mode("cycle")
        seen = []
        for step in range(len(PHASES)):
            state = engine.step(None, now=step * 3.6 + 0.1)
            seen.append(state.phase)
        self.assertEqual(seen, list(PHASES))

    def test_listen_only_with_ready_audio_and_drop_stale_states(self):
        engine = BoardUIEngine(seed=7)
        ready = dict(state="running", active=True, microphone=True, model_connected=True)
        for flag in ("active", "model_connected", "microphone"):
            for invalid in (False, None, 1, "yes"):
                frame = engine.step({"delivery": {**ready, flag: invalid}})
                self.assertEqual(frame.message, CONNECTING)
                self.assertNotEqual(frame.phase, "listening")
        self.assertEqual(engine.step({"delivery": ready}).message, LISTENING)
        self.assertEqual(engine.step({"delivery": {**ready, "state": "stopping"}}).message, STOPPING)
        for payload in (None, {}, {"delivery": None}, {"delivery": {"state": "unknown"}}):
            frame = engine.step(payload)
            self.assertFalse(frame.microphone)
            self.assertFalse(frame.connected)
            self.assertEqual(frame.message, UNAVAILABLE)
        poller = DeliveryStatusPoller()
        poller._latest = {"delivery": ready}
        poller._sampled_at = 10
        with patch("ui.board_state.time.monotonic", return_value=12):
            self.assertEqual(poller.latest(), (None, False))

    def test_speaking_progress_and_visitor_transitions_do_not_stick(self):
        clock = FakeClock()
        engine = BoardUIEngine(clock=clock)
        live = dict(state="running", active=True, microphone=True, model_connected=True,
                    rule_revision=4, visits=1, playback_frames=0)

        def step(**fields):
            clock.advance(.25)
            return engine.step({"delivery": {**live, **fields}}).message

        self.assertEqual(step(push_busy=True), LISTENING)
        self.assertEqual(step(playback_frames=5), SPEAKING)
        self.assertEqual(step(playback_frames=5), SPEAKING)
        self.assertEqual(step(playback_frames=5, visits=2), LISTENING)
        self.assertEqual(step(playback_frames=0, progress="moving"), THINKING)
        clock.advance(2)
        self.assertEqual(step(progress="moving"), LISTENING)
        self.assertEqual(step(progress="moving", progress_age_ms=30), THINKING)
        self.assertEqual(step(progress="moving", progress_age_ms=3000), LISTENING)
        self.assertEqual(step(playback_frames=8), SPEAKING)
        self.assertEqual(step(playback_frames=1), LISTENING)
        self.assertEqual(step(playback_frames=2), SPEAKING)
        self.assertEqual(step(playback_frames=2, rule_revision=5), LISTENING)
        self.assertEqual(step(state="idle", push_busy=True), STANDBY)

    def test_done_requires_fresh_confirmed_result_for_same_task(self):
        engine = BoardUIEngine()
        for placement in ("confirmed", "taken"):
            done = {"state": "idle", "push_busy": True, "rule_revision": 2,
                    "end": "completed", "placement": placement}
            running = {"state": "running", "rule_revision": 2}
            self.assertEqual(engine.step({"delivery": done}).message, STANDBY)
            for rejected in ({"end": "stopped"}, {"placement": None}, {"rule_revision": 3}):
                engine.step({"delivery": running})
                self.assertEqual(engine.step({"delivery": {**done, **rejected}}).message, STANDBY)
            engine.step({"delivery": running})
            self.assertEqual(engine.step({"delivery": done}).message, DONE)
            self.assertEqual(engine.step({"delivery": running}).message, CONNECTING)
            self.assertEqual(engine.step(None).message, UNAVAILABLE)
            self.assertEqual(engine.step({"delivery": done}).message, STANDBY)

    def test_panel_projection_and_sync_exclude_nonpublic_fields(self):
        secret = "private-sentinel"
        raw = {"camera": "live", "capture_fps": 30, "diagnostics": secret,
               "delivery": {"state": "idle", "model": secret, "title": secret, "detail": secret,
                            "rule": secret, "progress": secret, "end": secret, "playback_frames": secret,
                            "rule_revision": 8, "push_busy": True, "microphone": "yes"}}
        panel = _local_status(raw, True)
        self.assertNotIn(secret, json.dumps(panel))
        self.assertFalse(panel["delivery"]["microphone"])
        self.assertTrue(panel["wifi"])
        self.assertEqual(panel["camera"], "live")
        frame = BoardUIEngine().step(panel)
        self.assertEqual(frame.message, STANDBY)
        self.assertEqual(BoardUIEngine().step(raw).message, STANDBY)
        exported = frame.to_sync_dict()
        for field in ("message", "title", "detail", "wifi", "microphone", "rule_revision", "delivery"):
            self.assertNotIn(field, exported)
        self.assertIsNone(_local_status({"delivery": {}}, True))
        self.assertIsNone(_local_status([1], None))
        invalid = _local_status({"delivery": {"state": "idle"}, "capture_fps": float("inf")}, None)
        self.assertIsNone(invalid["capture_fps"])

    def test_wifi_is_a_local_link_not_an_internet_probe(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as path:
            root = Path(path)
            self.assertIsNone(_wifi_link(root))
            link = root / "wlan0" / "operstate"
            link.parent.mkdir()
            link.write_text("down\n")
            self.assertFalse(_wifi_link(root))
            link.write_text("up\n")
            self.assertTrue(_wifi_link(root))


class TestPublicScreenMessage(unittest.TestCase):
    def test_only_short_plain_text_and_no_control_fields(self):
        self.assertEqual(set(DISPLAY_SCHEMA["properties"]), {"title", "detail"})
        self.assertEqual(ScreenMessage.parse({"title": "请稍候"}), ScreenMessage("请稍候"))
        self.assertEqual(ScreenMessage.parse({"title": "字"*10, "detail": "字"*18}),
                         ScreenMessage("字"*10, "字"*18))
        for bad in (None, [], {}, {"title": ""}, {"title": True}, {"title": " a"},
                    {"title": "字"*11}, {"title": "ok", "detail": "字"*19},
                    {"title": "hello\nworld"}, {"title": "a\u202eb"}, {"title": "a\u2028b"},
                    {"title": "a\x00b"}, {"title": "ok", "detail": 3}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ScreenMessage.parse(bad)
        for key in ("priority", "session", "visibility", "until", "speaker", "action", "phase", "microphone"):
            with self.assertRaises(ValueError):
                ScreenMessage.parse({"title": "ok", key: True})

    def test_host_controls_foreground_visibility_expiry_and_revocation(self):
        clock = FakeClock()
        engine = BoardUIEngine(clock=clock)
        approved = ScreenMessage("请稍候", "正在确认")
        request = {"title": approved.title, "detail": approved.detail}
        session = object()
        options = {"session": session, "allowed": (approved,), "until": 102, "now": clock()}
        for invalid in ({"session": None}, {"allowed": ()}, {"until": 100}, {"until": float("inf")}):
            with self.assertRaises(ValueError):
                PublicHint.authorize(request, **{**options, **invalid})
        with self.assertRaises(ValueError):
            PublicHint.authorize({"title": "私密内容"}, **options)
        hint = PublicHint.authorize(request, **options)
        idle = {"delivery": {"state": "idle"}}
        host = {"hint": hint, "foreground": session}
        frame = engine.step(idle, **host)
        self.assertEqual(frame.message, approved)
        self.assertNotIn(approved.detail, json.dumps(frame.to_sync_dict(), ensure_ascii=False))
        self.assertEqual(engine.step(idle, hint=hint, foreground=object()).message, STANDBY)
        self.assertEqual(engine.step(idle, foreground=session).message, STANDBY)
        self.assertEqual(engine.step(None, **host).message, UNAVAILABLE)
        self.assertEqual(engine.step({"delivery": {"state": "running"}}, **host).message, CONNECTING)
        clock.advance(2)
        self.assertEqual(engine.step(idle, **host).message, STANDBY)


class TestBoardRendererAndSync(unittest.TestCase):
    def test_launcher_accepts_blank_argument_and_explicit_demo(self):
        from ui import board_app
        with patch.object(board_app, "run_app", return_value=0) as start:
            for argv, mode in (([""], "live"), ([" "], "live"), (["--headless", "--demo=cycle"], "cycle")):
                self.assertEqual(board_app.main(argv), 0)
                self.assertEqual(start.call_args.kwargs["demo"], mode)
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            board_app.main(["--demo=cycle"])

    def test_physical_loop_toggles_only_camera_and_closes_on_desktop(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from PIL import Image
        from ui import board_app

        display, touch, maix_app, lock = (Mock() for _ in range(4))
        display.width.return_value, display.height.return_value = 640, 480
        # The first tap reveals controls. A held tap must not trigger a second action.
        touch.read.side_effect = [
            (0, 0, False), (120, 270, True), (120, 270, True), (120, 270, False),
            (120, 270, True), (120, 270, False), (100, 100, True), (0, 0, False),
            (120, 270, True), (0, 0, False), (350, 270, True), (350, 270, False),
            (350, 270, True),
        ]
        maix_app.need_exit.side_effect = [False] * 13 + [True]
        maix = SimpleNamespace(
            app=maix_app, display=SimpleNamespace(Display=lambda: display),
            touchscreen=SimpleNamespace(TouchScreen=lambda: touch),
            image=SimpleNamespace(Format=SimpleNamespace(FMT_RGB888=1),
                                  from_bytes=lambda w, h, fmt, data: Image.frombytes("RGB", (w, h), data)),
        )
        with (patch.dict(sys.modules, {"maix": maix}), patch.object(board_app, "_acquire_lock", return_value=lock),
              patch.object(board_app, "BoardPreview") as source, patch.object(board_app, "BoardSyncServer") as sync,
              patch.object(board_app, "DeliveryStatusPoller") as status,
              patch.object(board_app.signal, "signal"), patch.object(board_app.time, "sleep"),
              patch("builtins.print")):
            camera, poller = source.return_value, status.return_value
            poller.latest.return_value = ({"camera": "live", "delivery": {"state": "idle"}}, True)
            camera.latest.return_value = Image.new("RGB", (640, 360), "red")
            self.assertEqual(board_app.run_app(), 0)
            source.assert_called_once_with(output_size=(528, 297))
            self.assertIsNone(sync.call_args.kwargs["on_demo_mode"])
            self.assertEqual(camera.open.call_count, 2)
            self.assertEqual(camera.close.call_count, 2)
            self.assertEqual([call.args[0] for call in poller.set_preview.call_args_list],
                             [True] * 4 + [False] * 4 + [True] * 4)
            self.assertEqual(display.show.call_count, 12)
            samples = [display.show.call_args_list[i].args[0].getpixel((90, 100)) for i in (2, 6, 10)]
            self.assertEqual(samples[0], (255, 0, 0))
            self.assertNotEqual(samples[1], samples[0])
            self.assertEqual(samples[2], samples[0])
            poller.stop.assert_called_once()
            display.close.assert_called_once()
            lock.close.assert_called_once()

    def test_generated_icon_is_legible_at_launcher_sizes(self):
        from ui.board_icon import launcher_icon
        for n in (48, 76, 128, 144, 256):
            icon = launcher_icon(n)
            self.assertEqual(icon.size, (n, n))
            self.assertEqual(icon.mode, "RGBA")
            self.assertEqual(icon.getpixel((0, 0))[3], 0)
            self.assertGreater(icon.getpixel((n//2, n//2))[3], 240)
            for x in (.40, .60):
                self.assertGreater(icon.getpixel((int(n*x), int(n*.45)))[1], 180)
            self.assertGreater(icon.getpixel((int(n*.78), int(n*.63)))[0], 180)
        for invalid in (0, -2, 1024):
            with self.assertRaises(ValueError):
                launcher_icon(invalid)

    def test_production_sync_rejects_demo_even_on_loopback(self):
        with BoardSyncServer(host="127.0.0.1", port=0) as server:
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
            try:
                conn.request("POST", "/ui/demo", b'{"mode":"cycle"}')
                self.assertEqual(conn.getresponse().status, 405)
            finally:
                conn.close()

    def test_renderer_produces_640x480_rgb_frames_for_all_phases(self):
        clock = FakeClock(20.0)
        engine = BoardUIEngine(clock=clock, wall_clock=lambda: 1798268000.0, seed=1)
        renderer = BoardRenderer(640, 480)
        for phase in PHASES:
            engine.set_demo_mode(phase)
            # Step a few frames so interpolation settles into the target pose.
            for _ in range(8):
                clock.advance(0.05)
                state = engine.step(None)
            img = renderer.render(state, show_controls=(phase == "listening"))
            self.assertEqual(img.size, (640, 480))
            self.assertEqual(img.mode, "RGB")

        # Hit testing for touch controls
        btns = renderer.touch_buttons()
        self.assertEqual(set(btns), {"camera", "exit"})
        for name, (x1, y1, x2, y2) in btns.items():
            self.assertEqual(renderer.hit_test((x1 + x2) // 2, (y1 + y2) // 2), name)
        self.assertIsNone(renderer.hit_test(320, 200))

    def test_panel_pixels_match_opencv_at_source_and_display_size(self):
        from importlib.util import find_spec
        import random
        from native.camera import panel

        if not panel.AVAILABLE or not find_spec("cv2") or not find_spec("numpy"):
            self.skipTest("requires the compiled panel converter and its OpenCV reference")
        import cv2
        import numpy as np

        pixels = bytearray(random.Random(853).randbytes(panel.NV21_BYTES))
        source = np.frombuffer(pixels, np.uint8).reshape(540, 640)
        original = cv2.cvtColor(source, cv2.COLOR_YUV2RGB_NV21)
        for size in (panel.SIZE, VIDEO[2:]):
            expected = cv2.resize(original, size, interpolation=cv2.INTER_LINEAR)
            frame = panel.converter(pixels, size)()
            self.assertEqual(frame.size, size)
            self.assertEqual(frame.tobytes(), expected.tobytes())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux peer credentials and seqpacket")
    def test_local_panel_discards_stale_or_partial_packets_and_reconnects(self):
        from importlib.util import find_spec
        from pathlib import Path
        import socket
        import struct
        import tempfile
        from native.camera import panel
        from ui.board_preview import BoardPreview

        if not panel.AVAILABLE and not (find_spec("cv2") and find_spec("numpy")):
            self.skipTest("panel conversion requires the native library or Python OpenCV")
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / "lcd.sock"
        preview = BoardPreview(path)
        self.addCleanup(preview.close)
        preview.open()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIsNone(preview.latest())

        def producer():
            sock = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
            if sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) < 345700:
                self.skipTest("kernel socket buffer too small for one NV21 packet")
            sock.settimeout(2)
            sock.connect(str(path))
            return sock

        # A saturated red 640x360 NV21 frame, entirely synthetic.
        pixels = bytes([82]) * (640 * 360) + bytes([240, 90]) * (320 * 180)
        now = FakeClock()
        with patch("ui.board_preview.time.monotonic", now):
            first = producer()
            first.sendall(struct.pack("=d", now()) + pixels)
            frame = preview.latest()
            self.assertEqual(frame.size, (640, 360))
            r, g, b = frame.getpixel((320, 180))
            self.assertTrue(r > 240 and max(g, b) < 10)
            self.assertIs(preview.latest(), frame)
            black = bytes([16]) * (640 * 360) + bytes([128, 128]) * (320 * 180)
            first.sendall(struct.pack("=d", now()) + black)
            self.assertEqual(preview.latest().getpixel((320, 180)), (0, 0, 0))
            self.assertEqual(frame.getpixel((320, 180)), (r, g, b))
            now.advance(.51)
            self.assertIsNone(preview.latest())
            first.sendall(struct.pack("=d", now() - 1) + pixels)
            self.assertIsNone(preview.latest())
            first.sendall(b"truncated")
            self.assertIsNone(preview.latest())
            second = producer()
            second.sendall(struct.pack("=d", now()) + pixels)
            self.assertIsNotNone(preview.latest())
            second.close()
            self.assertIsNone(preview.latest())
        preview.close()
        self.assertFalse(path.exists())

        preview = BoardPreview(path, output_size=VIDEO[2:])
        self.addCleanup(preview.close)
        preview.open()
        third = producer()
        third.sendall(struct.pack("=d", time.monotonic()) + pixels)
        small = preview.latest()
        self.assertEqual(small.size, VIDEO[2:])
        self.assertGreater(small.getpixel((250, 125))[0], 240)
        self.assertIs(preview.latest(), small)
        third.sendall(struct.pack("=d", time.monotonic()) + pixels + b"\0")
        self.assertIsNone(preview.latest())

    def test_camera_view_uses_full_frame_and_clears_it_on_hide(self):
        from PIL import Image
        renderer = BoardRenderer()
        frame = Image.new("RGB", (640, 360), (201, 13, 37))
        state = BoardUIEngine(seed=42).step(None)
        from PIL import ImageDraw
        for left, top, color in ((0, 0, "yellow"), (610, 0, "blue"), (0, 330, "lime"), (610, 330, "white")):
            ImageDraw.Draw(frame).rectangle((left, top, left + 29, top + 29), fill=color)
        picture = renderer.render(state, camera_view=True, camera_frame=frame)
        x, y, w, h = VIDEO
        self.assertEqual(w * 9, h * 16)
        self.assertEqual((x, y, w, h), (15, 16, 528, 297))
        for right in (False, True):
            for bottom in (False, True):
                self.assertEqual(picture.getpixel((x + (w - 12 if right else 12), y + (h - 12 if bottom else 12))),
                                 frame.getpixel((626 if right else 14, 346 if bottom else 14)))
        scaled = renderer.render(state, camera_view=True, camera_frame=frame.resize((w, h)))
        self.assertEqual(scaled.getpixel((x + 150, y + 80)), (201, 13, 37))
        for corner in ((x, y), (x+w-1, y), (x, y+h-1), (x+w-1, y+h-1)):
            self.assertEqual(picture.getpixel(corner), picture.getpixel((0, 0)))
        self.assertEqual(picture.getpixel((279, 167)), (201, 13, 37))
        self.assertIsNone(renderer.hit_test(80, 448))
        controls = renderer.render(state, camera_view=True, camera_frame=frame, show_controls=True)
        self.assertEqual(picture.crop((0, 313, 640, 480)).tobytes(), controls.crop((0, 313, 640, 480)).tobytes())
        for hidden in (renderer.render(state, camera_frame=frame), renderer.render(state, camera_view=True),
                       renderer.render(state, camera_view=True, camera_frame=frame, failed=True),
                       renderer.render(state, camera_view=True, camera_frame=frame, paused=True)):
            self.assertNotEqual(hidden.getpixel((132, 88)), frame.getpixel((20, 80)))

    def test_sync_server_serves_state_demo_post_and_sse(self):
        engine = BoardUIEngine(seed=3)
        with BoardSyncServer(host="127.0.0.1", port=0, on_demo_mode=engine.set_demo_mode) as server:
            state = engine.step(None)
            server.publish(state.to_sync_dict())

            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
            conn.request("GET", "/ui/state")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(body["mode"], "standby")
            self.assertEqual(body["mode_label"], "待机")
            conn.close()

            # LAN mirroring must not allow a browser to spoof the on-device state.
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
            conn.request("POST", "/ui/demo", b'{"mode":"cycle"}', {"Origin": "https://example.org"})
            self.assertEqual(conn.getresponse().status, 403)
            self.assertEqual(engine.demo_mode, "live")
            conn.close()

            # Switch to speaking via POST /ui/demo
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
            payload = json.dumps({"mode": "speaking"}).encode("utf-8")
            conn.request("POST", "/ui/demo", payload, {"Content-Type": "application/json"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read().decode("utf-8"))["demo_mode"], "speaking")
            conn.close()

            # Verify SSE stream delivers initial and pushed frames
            received = []

            def _read_sse():
                c = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
                try:
                    c.request("GET", "/ui/stream")
                    r = c.getresponse()
                    while len(received) < 2:
                        line = r.readline().decode("utf-8")
                        if line.startswith("data: "):
                            received.append(json.loads(line[6:]))
                finally:
                    c.close()

            t = Thread(target=_read_sse, daemon=True)
            t.start()
            time.sleep(0.1)
            server.publish(engine.step(None).to_sync_dict())
            t.join(timeout=3)
            self.assertGreaterEqual(len(received), 2)
            self.assertEqual(received[-1]["phase"], "speaking")
            self.assertEqual(received[-1]["mode_label"], "工作中")


if __name__ == "__main__":
    unittest.main()
