"""MaixCAM2 640x480 anthropomorphic display UI + LAN sync entry point.

The foreground screen requests a preview from the shared camera owner and reads
its local NV21 packets. Headless status polling stays passive. Port 18766 carries
only sanitized expression and status fields. A locally authorized tablet can
pull the existing H.264 camera track over RTSP and render the layout locally.
"""

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import signal
import sys
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ui.board_message import STOPPING, UNAVAILABLE
from ui.board_preview import BoardPreview
from ui.board_mirror import MIRROR_PORT, CameraRelay
from ui.board_renderer import BoardRenderer, HEIGHT, VIDEO, WIDTH
from ui.board_state import BoardUIEngine, DeliveryStatusPoller, PHASES
from ui.board_sync import BoardSyncServer, DEFAULT_SYNC_PORT


_LOCK_PATH = "/tmp/pineacam-door-ui.lock"
_TOUCH_HIDE_SECONDS = 4.0
_TARGET_FPS = 24.0
_SYNC_INTERVAL = 1.0 / 16.0


def _acquire_lock(path: str = _LOCK_PATH):
    import fcntl
    fp = open(path, "a+")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fp.close()
        raise RuntimeError("Another PineaCam board UI instance is already running") from None
    fp.seek(0)
    fp.truncate()
    fp.write(f"{os.getpid()}\n")
    fp.flush()
    return fp


def run_app(
    *,
    status_port: int = 18764,
    sync_port: int = DEFAULT_SYNC_PORT,
    sync_host: str = "0.0.0.0",
    mirror_port: int = 0,
    target_fps: float = _TARGET_FPS,
    demo: str = "live",
    headless: bool = False,
    duration: float | None = None,
) -> int:
    if not headless and demo != "live":
        raise ValueError("physical display follows real device state")
    stop = False

    def _handle_signal(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    lock_fp = _acquire_lock()
    try:
        engine = BoardUIEngine()
        if demo != "live":
            engine.set_demo_mode(demo)

        poller = DeliveryStatusPoller(port=status_port)

        screen = touch = maix_app = maix_image = None
        width, height = WIDTH, HEIGHT
        if not headless:
            from maix import app as maix_app, display, image as maix_image, touchscreen

            screen = display.Display()
            touch = touchscreen.TouchScreen()
            width, height = screen.width(), screen.height()

        renderer = BoardRenderer(width=width, height=height)
        frame_period = 1.0 / max(5.0, float(target_fps))
        controls_until = 0.0
        was_pressed = False
        started = time.monotonic()
        next_sync = started

        with ExitStack() as stack:
            if screen is not None:
                stack.callback(screen.close)
            preview = BoardPreview(output_size=VIDEO[2:]) if screen is not None else None
            camera_view = preview is not None
            preview_open = False
            showing_camera = False
            if preview is not None:
                stack.callback(preview.close)
            poller.start()
            stack.callback(poller.stop)
            sync_server = None
            if sync_port > 0:
                try:
                    sync_server = stack.enter_context(
                        BoardSyncServer(
                            host=sync_host,
                            port=sync_port,
                            on_demo_mode=engine.set_demo_mode if headless else None,
                        )
                    )
                except OSError as exc:
                    print(f"board-ui sync server unavailable: {exc}", file=sys.stderr, flush=True)
            mirror = None
            if screen is not None and mirror_port and sync_server is not None:
                try:
                    mirror = stack.enter_context(CameraRelay(sync_host, mirror_port, status_port=status_port))
                    sync_server.enable_tablet(mirror.authorized)
                except OSError as exc:
                    print(f"board-ui RTSP unavailable: {exc}", file=sys.stderr, flush=True)

            print(
                f"PineaCam Board UI ready ({width}x{height}, headless={headless}, "
                f"sync_port={sync_server.port if sync_server else 0}, demo={engine.demo_mode})",
                flush=True,
            )

            while not stop:
                if maix_app is not None and maix_app.need_exit():
                    break
                loop_start = time.monotonic()
                if duration is not None and loop_start - started >= duration:
                    break

                pin, paired = mirror.panel() if mirror else (None, False)
                if touch is not None:
                    tx, ty, pressed = touch.read()
                    if pressed and not was_pressed:
                        if pin is not None:
                            mirror.toggle()
                            controls_until = 0.0
                        elif loop_start < controls_until:
                            action = renderer.hit_test(tx, ty, mirror=mirror is not None)
                            if action == "exit":
                                break
                            if action == "camera":
                                camera_view = not camera_view
                                if not camera_view and mirror:
                                    mirror.revoke()
                            if action == "mirror":
                                camera_view = True
                                mirror.toggle()
                            controls_until = 0.0
                        else:
                            controls_until = loop_start + _TOUCH_HIDE_SECONDS
                    was_pressed = bool(pressed)
                    if mirror:
                        pin, paired = mirror.panel()

                payload, _ = poller.latest()
                state = engine.step(payload, now=loop_start)

                if sync_server is not None and loop_start >= next_sync:
                    panel = None
                    if paired:
                        # Send only fixed visual symbols. Never send arbitrary text or PINs.
                        panel = {
                            "cue": "stopping" if state.message == STOPPING else
                                   "unavailable" if state.message == UNAVAILABLE else state.phase,
                            "link": "unknown" if state.wifi is None else "wifi" if state.wifi else "offline",
                            "sound": "speaker" if state.phase == "speaking" else
                                     "mic" if state.microphone else "muted",
                            "controls": loop_start < controls_until,
                        }
                    sync_server.publish(state.to_sync_dict(), panel=panel)
                    # Preserve the 16 Hz deadline across 24 Hz display ticks. Skip missed slots.
                    next_sync += (1 + int((loop_start - next_sync) / _SYNC_INTERVAL)) * _SYNC_INTERVAL

                if screen is not None and maix_image is not None:
                    use_camera = camera_view
                    if use_camera != preview_open:
                        if use_camera:
                            preview.open()
                        else:
                            preview.close()
                        preview_open = use_camera
                    poller.set_preview(use_camera)
                    camera = preview.latest() if use_camera else None
                    pil_img = renderer.render(
                        state, show_controls=loop_start < controls_until,
                        camera_view=use_camera, camera_frame=camera,
                        paused=bool(payload and payload.get("camera") in ("paused", "stopping")),
                        failed=bool(payload and payload.get("camera") == "error"),
                        mirror_enabled=mirror is not None, mirror_pin=pin, paired=paired,
                    )
                    rgb = pil_img.tobytes()
                    m_img = maix_image.from_bytes(
                        pil_img.width, pil_img.height, maix_image.Format.FMT_RGB888, rgb,
                    )
                    screen.show(m_img)
                    if showing_camera != (camera is not None):
                        showing_camera = camera is not None
                        print("Board camera frame displayed" if showing_camera else
                              "Board camera preview cleared", flush=True)

                elapsed = time.monotonic() - loop_start
                remaining = frame_period - elapsed
                if remaining > 0.002:
                    time.sleep(remaining)
        return 0
    finally:
        lock_fp.close()  # Releases the Linux flock even on exceptions.


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="PineaCam 640x480 board UI and LAN sync server")
    parser.add_argument("--status-port", type=int, default=18764, help="Loopback live_delivery status port")
    parser.add_argument("--sync-port", type=int, default=DEFAULT_SYNC_PORT, help="LAN UI sync HTTP/SSE port (0 disables)")
    parser.add_argument("--sync-host", default="0.0.0.0", help="Bind host for LAN UI sync server")
    parser.add_argument("--mirror-port", type=int, default=MIRROR_PORT, help="Camera RTSP (0 disables)")
    parser.add_argument("--fps", type=float, default=_TARGET_FPS, help="Target screen render FPS")
    parser.add_argument("--demo", default="live", choices=("live", "cycle", *PHASES), help="Simulated phases require --headless")
    parser.add_argument("--headless", action="store_true", help="Run without Maix display (for testing/sync-only)")
    parser.add_argument("--duration", type=float, default=None, help="Optional max runtime in seconds")
    # Maix launcher passes an empty third line as one blank argument.
    if argv is None:
        argv = sys.argv[1:]
    if len(argv) == 1 and not argv[0].strip():
        argv = []
    args = parser.parse_args(argv)
    if not args.headless and args.demo != "live":
        parser.error("--demo requires --headless on a physical device")
    return run_app(
        status_port=args.status_port,
        sync_port=args.sync_port,
        sync_host=args.sync_host,
        mirror_port=args.mirror_port if args.sync_port > 0 else 0,
        target_fps=args.fps,
        demo=args.demo,
        headless=args.headless,
        duration=args.duration,
    )


if __name__ == "__main__":
    raise SystemExit(main())
