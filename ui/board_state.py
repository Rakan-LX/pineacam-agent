"""Board UI state machine, passive status poller, and smooth animation engine.

No Maix hardware imports so the engine can be tested offline and shared cleanly
with both the 640x480 board renderer and the LAN sync server.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import http.client
import json
import math
from pathlib import Path
import random
from threading import Event, Lock, Thread
import time

from ui.board_message import CUES, STANDBY, STOPPING, UNAVAILABLE, PublicHint, ScreenMessage


BEIJING = timezone(timedelta(hours=8))
WAVE_BARS = 17
PHASES = ("standby", "connecting", "listening", "thinking", "speaking", "done")
DEMO_SEQUENCE = ("standby", "connecting", "listening", "thinking", "speaking", "done")
PHASE_LABELS = {
    "standby": "待机",
    "connecting": "工作中",
    "listening": "工作中",
    "thinking": "工作中",
    "speaking": "工作中",
    "done": "工作中",
}

_SPEAK_HOLD_SECONDS = 0.6
_PROGRESS_SECONDS = 2.0
_DONE_HOLD_SECONDS = 3.0
_DEMO_STEP_SECONDS = 3.5
_MAX_STATUS_BYTES = 128 * 1024


@dataclass(frozen=True)
class EyePose:
    open_l: float
    open_r: float
    width_scale: float
    height_scale: float
    look_x: float
    look_y: float
    smile: float
    happy_arc: float
    squint: float
    glow: float
    accent: str


@dataclass(frozen=True)
class UIFrameState:
    mode: str  # "standby" | "working"
    mode_label: str  # "待机" | "工作中"
    phase: str  # one of PHASES
    eyes: EyePose
    wave: tuple[float, ...]
    wave_energy: float
    clock_hm: str
    clock_hms: str
    date_str: str
    camera_fps: float | None
    ui_fps: float
    demo_mode: str  # "live" | "cycle" | specific phase
    connected: bool
    ts: float
    message: ScreenMessage = STANDBY
    microphone: bool = False
    wifi: bool | None = None

    def to_sync_dict(self) -> dict:
        """Return a sanitized, privacy-safe payload for LAN sync clients."""
        return {
            "schema": 1,
            "mode": self.mode,
            "mode_label": self.mode_label,
            "phase": self.phase,
            "eyes": {
                "open_l": round(self.eyes.open_l, 3),
                "open_r": round(self.eyes.open_r, 3),
                "width_scale": round(self.eyes.width_scale, 3),
                "height_scale": round(self.eyes.height_scale, 3),
                "look_x": round(self.eyes.look_x, 3),
                "look_y": round(self.eyes.look_y, 3),
                "smile": round(self.eyes.smile, 3),
                "happy_arc": round(self.eyes.happy_arc, 3),
                "squint": round(self.eyes.squint, 3),
                "glow": round(self.eyes.glow, 3),
                "accent": self.eyes.accent,
            },
            "wave": [round(v, 3) for v in self.wave],
            "wave_energy": round(self.wave_energy, 3),
            "clock_hm": self.clock_hm,
            "clock_hms": self.clock_hms,
            "date": self.date_str,
            "camera_fps": None if self.camera_fps is None else round(self.camera_fps, 1),
            "ui_fps": round(self.ui_fps, 1),
            "demo_mode": self.demo_mode,
            "connected": self.connected,
            "ts": round(self.ts, 3),
        }


def _lerp(current: float, target: float, factor: float) -> float:
    return current + (target - current) * factor


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _accent_for(phase: str) -> str:
    if phase == "standby":
        return "calm"
    if phase == "thinking":
        return "amber"
    if phase == "done":
        return "joy"
    return "mint"


def _number(value):
    return type(value) in (float, int) and 0 <= value < 1e15


def _local_status(raw, wifi):
    """Keep only what the panel can use. Never retain rules, transcripts or diagnostics."""
    if not isinstance(raw, dict) or not isinstance(raw.get("delivery"), dict):
        return None
    source = raw["delivery"]
    if source.get("state") not in ("idle", "running", "stopping"):
        return None
    d = {"state": source["state"]}
    for key in ("active", "model_connected", "microphone"):
        d[key] = source.get(key) is True
    for key in ("rule_revision", "visits", "playback_frames", "progress_age_ms"):
        if type(source.get(key)) is int and _number(source[key]):
            d[key] = source[key]
    for key, choices in (("end", ("completed",)),
                         ("placement", ("confirmed", "taken")),
                         ("progress", ("moving", "elsewhere", "unclear", "at_target"))):
        if source.get(key) in choices:
            d[key] = source[key]
    camera = raw.get("camera")
    fps = raw.get("capture_fps")
    return {"camera": camera if camera in ("paused", "error", "live", "starting", "stopping") else None,
            "capture_fps": fps if _number(fps) else None, "delivery": d, "wifi": wifi}


def _wifi_link(root=Path("/sys/class/net")):
    """Local link only. Do not query SSIDs, DNS or external endpoints."""
    try:
        links = [(path / "operstate").read_text().strip() for path in root.glob("wl*")]
        return "up" in links if links else None
    except OSError:
        return None


class DeliveryStatusMapper:
    """Map real media events to phases. Never infer a visit from an upload."""

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._reset()

    def _reset(self):
        self._last_playback = None
        self._speaking_until = self._done_until = self._progress_until = 0.0
        self._progress = None
        self._working = False
        self._revision = self._visits = None
        self.microphone = self.stopping = False

    def update(self, payload: dict | None, *, now: float | None = None) -> tuple[str, float | None, bool]:
        t = self._clock() if now is None else now
        d = payload.get("delivery") if isinstance(payload, dict) else None
        if not isinstance(d, dict) or d.get("state") not in ("idle", "running", "stopping"):
            self._reset()
            return "standby", None, False

        fps = payload.get("capture_fps")
        fps = float(fps) if _number(fps) and fps > 0 else None
        working = d["state"] != "idle"
        revision, visits = d.get("rule_revision"), d.get("visits")
        if (self._revision != revision or (working and not self._working)
                or (self._visits is not None and visits is not None and visits != self._visits)):
            self._reset()
        self._revision, self._visits = revision, visits
        was_working, self._working = self._working, working
        self.stopping = d["state"] == "stopping"
        self.microphone = working and d.get("microphone") is True

        if not working:
            completed = (d.get("end") == "completed" and d.get("placement") in ("confirmed", "taken"))
            if not completed:
                self._done_until = 0.0
            elif was_working:
                self._done_until = t + _DONE_HOLD_SECONDS
            return ("done" if t < self._done_until else "standby"), fps, True

        playback = d.get("playback_frames")
        if type(playback) is not int or playback < 0:
            playback = None
        # Counters are cumulative. The first sample is a baseline, never proof of playback.
        if playback is None or self._last_playback is None or playback < self._last_playback:
            self._speaking_until = 0.0
        elif playback > self._last_playback:
            self._speaking_until = t + _SPEAK_HOLD_SECONDS
        self._last_playback = playback

        if self.stopping:
            return "thinking", fps, True
        if d.get("model_connected") is not True or d.get("active") is not True:
            self._speaking_until = 0.0
            return "connecting", fps, True
        if t < self._speaking_until:
            return "speaking", fps, True
        if not self.microphone:
            return "connecting", fps, True

        progress = d.get("progress")
        if progress != self._progress:
            self._progress = progress
            self._progress_until = t + _PROGRESS_SECONDS
        age = d.get("progress_age_ms")
        if age is None:
            recent = t < self._progress_until
        else:
            recent = _number(age) and age < _PROGRESS_SECONDS * 1000
        if recent and progress in ("moving", "elsewhere", "unclear", "at_target"):
            return "thinking", fps, True
        return "listening", fps, True


class DeliveryStatusPoller:
    """Background daemon polling loopback /api/status?passive=1 without blocking UI."""

    def __init__(self, host: str = "127.0.0.1", port: int = 18764, *, interval: float = 0.25, timeout: float = 0.8):
        self._host = host
        self._port = int(port)
        self._interval = max(0.1, float(interval))
        self._timeout = max(0.2, float(timeout))
        self._lock = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._latest: dict | None = None
        self._sampled_at = 0.0
        self._wifi = None
        self._wifi_at = 0.0
        self._preview = Event()
        self._preview_until = 0.0
        self._claimed = False
        self._renew_at = 0.0

    def set_preview(self, enabled):
        if enabled:
            self._preview_until = time.monotonic() + 2.0
            self._preview.set()
        else:
            self._preview.clear()

    def _panel_request(self, action):
        conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        try:
            conn.request("POST", f"/api/panel_{action}", b"{}", {
                "Content-Type": "application/json", "X-Yingmen": "1",
                "Origin": f"http://{self._host}:{self._port}",
            })
            response = conn.getresponse()
            response.read(1024)
            return response.status
        except (OSError, http.client.HTTPException):
            return None
        finally:
            conn.close()

    def _update_preview(self):
        if not self._preview.is_set() or time.monotonic() >= self._preview_until:
            if self._claimed:
                self._panel_request("close")
            self._claimed = False
            self._renew_at = 0.0
            return
        now = time.monotonic()
        if now < self._renew_at:
            return
        status = self._panel_request("tick" if self._claimed else "open")
        # If a user paused the shared camera, a renewal must not open it again.
        # A lost response to a renewal must not turn it into a new open request.
        self._claimed = self._claimed or status in (202, 409)
        self._renew_at = now + 1.0

    def start(self):
        if self._thread is not None:
            return self
        self._stop.clear()
        self._thread = Thread(target=self._run, name="board-ui-poller", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def latest(self) -> tuple[dict | None, bool]:
        with self._lock:
            if time.monotonic() - self._sampled_at > max(1.5, self._interval * 3):
                return None, False
            return self._latest, self._latest is not None

    def _fetch_once(self) -> dict | None:
        conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        try:
            conn.request(
                "GET",
                "/api/status?passive=1",
                headers={"Host": f"{self._host}:{self._port}", "Accept": "application/json"},
            )
            resp = conn.getresponse()
            if resp.status != 200:
                return None
            raw = resp.read(_MAX_STATUS_BYTES + 1)
            if len(raw) > _MAX_STATUS_BYTES:
                return None
            parsed = json.loads(raw.decode("utf-8"))
            now = time.monotonic()
            if now >= self._wifi_at:
                self._wifi = _wifi_link()
                self._wifi_at = now + 3.0
            return _local_status(parsed, self._wifi)
        except (OSError, http.client.HTTPException, ValueError):
            return None
        finally:
            conn.close()

    def _run(self):
        try:
            while not self._stop.is_set():
                self._update_preview()
                payload = self._fetch_once()
                with self._lock:
                    self._latest = payload
                    self._sampled_at = time.monotonic()
                self._stop.wait(self._interval)
        finally:
            if self._claimed:
                self._panel_request("close")


class BoardUIEngine:
    """Compute smooth 60/30fps animated EyePose and audio wave values from live or demo phase."""

    def __init__(self, *, clock=time.monotonic, wall_clock=time.time, seed: int | None = None):
        self._clock = clock
        self._wall_clock = wall_clock
        self._rng = random.Random(seed)
        self._mapper = DeliveryStatusMapper(clock=clock)
        self._lock = Lock()

        t = self._clock()
        self._last_step = t
        self._demo_mode = "live"
        self._demo_started_at = t

        # Smooth eye kinematics
        self._open_l = 1.0
        self._open_r = 1.0
        self._width_scale = 1.0
        self._height_scale = 1.0
        self._look_x = 0.0
        self._look_y = 0.0
        self._smile = 0.0
        self._happy_arc = 0.0
        self._squint = 0.0
        self._glow = 0.35

        # Natural blink & idle glance schedulers
        self._next_blink = t + self._rng.uniform(2.8, 5.2)
        self._blink_start: float | None = None
        self._blink_duration = 0.19
        self._next_glance = t + self._rng.uniform(3.5, 7.0)
        self._glance_until = 0.0
        self._glance_x = 0.0
        self._glance_y = 0.0

        self._wave = [0.04] * WAVE_BARS
        self._wave_energy = 0.0
        self._ui_fps = 0.0
        self._frame_times: list[float] = []
        self._last_state: UIFrameState | None = None

    @property
    def demo_mode(self) -> str:
        with self._lock:
            return self._demo_mode

    def set_demo_mode(self, mode: str) -> str:
        if mode not in ("live", "cycle", *PHASES):
            raise ValueError(f"unsupported demo mode: {mode}")
        with self._lock:
            self._demo_mode = mode
            self._demo_started_at = self._clock()
            return self._demo_mode

    def toggle_demo(self) -> str:
        with self._lock:
            self._demo_mode = "live" if self._demo_mode != "live" else "cycle"
            self._demo_started_at = self._clock()
            return self._demo_mode

    def latest_state(self) -> UIFrameState | None:
        with self._lock:
            return self._last_state

    def _blink_factor(self, now: float, phase: str) -> float:
        if phase == "done":
            self._blink_start = None
            return 1.0
        if self._blink_start is not None:
            elapsed = now - self._blink_start
            if elapsed >= self._blink_duration:
                self._blink_start = None
                self._next_blink = now + self._rng.uniform(3.0, 5.8)
                return 1.0
            progress = elapsed / self._blink_duration
            # Smooth symmetric close-open curve.
            return max(0.06, abs(math.cos(progress * math.pi)))
        if now >= self._next_blink:
            self._blink_start = now
            self._blink_duration = self._rng.uniform(0.16, 0.22)
        return 1.0

    def _idle_glance(self, now: float) -> tuple[float, float]:
        if now < self._glance_until:
            return self._glance_x, self._glance_y
        if now >= self._next_glance:
            self._glance_x = self._rng.choice((-0.45, -0.32, 0.32, 0.45))
            self._glance_y = self._rng.uniform(-0.14, 0.10)
            self._glance_until = now + self._rng.uniform(0.9, 1.6)
            self._next_glance = self._glance_until + self._rng.uniform(3.5, 7.5)
            return self._glance_x, self._glance_y
        return 0.0, 0.0

    def step(self, payload: dict | None = None, *, now: float | None = None,
             wall: float | None = None, foreground=None, hint: PublicHint | None = None) -> UIFrameState:
        t = self._clock() if now is None else now
        w = self._wall_clock() if wall is None else wall
        with self._lock:
            dt = _clamp(t - self._last_step, 1.0 / 120.0, 0.25)
            self._last_step = t

            live_phase, camera_fps, connected = self._mapper.update(payload, now=t)
            demo = self._demo_mode
            if demo == "live":
                phase = live_phase
            elif demo == "cycle":
                idx = int((t - self._demo_started_at) / _DEMO_STEP_SECONDS) % len(DEMO_SEQUENCE)
                phase = DEMO_SEQUENCE[idx]
            else:
                phase = demo

            mode = "standby" if phase == "standby" else "working"
            mode_label = PHASE_LABELS[phase]
            message = CUES[phase]
            microphone = phase == "listening"
            if demo == "live":
                microphone = self._mapper.microphone
                if not connected:
                    message = UNAVAILABLE
                elif self._mapper.stopping:
                    message = STOPPING
                elif phase == "standby" and foreground is not None and hint is not None:
                    # Only a platform-selected prompt can borrow the idle information area.
                    message = hint.current(foreground, t) or message
            wifi = payload.get("wifi") if connected else None

            # Target eye kinematics per phase
            breath = math.sin(t * 1.7) * 0.05
            blink = self._blink_factor(t, phase)

            if phase == "standby":
                gx, gy = self._idle_glance(t)
                target_open = 0.86 * blink
                target_w = 0.96
                target_h = 0.94 + breath * 0.35
                target_lx = gx
                target_ly = gy + breath * 0.45
                target_smile = 0.0
                target_arc = 0.0
                target_squint = 0.08
                target_glow = 0.30 + 0.08 * (0.5 + 0.5 * math.sin(t * 1.4))
            elif phase == "connecting":
                pulse = 0.5 + 0.5 * math.sin(t * 4.2)
                target_open = (0.94 + 0.06 * pulse) * blink
                target_w = 1.00
                target_h = 1.00 + 0.05 * pulse
                target_lx = math.sin(t * 1.8) * 0.12
                target_ly = -0.06
                target_smile = 0.05
                target_arc = 0.0
                target_squint = 0.0
                target_glow = 0.55 + 0.30 * pulse
            elif phase == "listening":
                target_open = 1.06 * blink
                target_w = 1.04
                target_h = 1.08 + math.sin(t * 3.1) * 0.03
                target_lx = math.sin(t * 1.2) * 0.10
                target_ly = -0.10 + math.sin(t * 2.2) * 0.04
                target_smile = 0.10
                target_arc = 0.0
                target_squint = 0.0
                target_glow = 0.78 + 0.14 * math.sin(t * 3.0)
            elif phase == "thinking":
                target_open = 0.80 * blink
                target_w = 1.02
                target_h = 0.86
                target_lx = 0.36 + 0.12 * math.sin(t * 1.9)
                target_ly = -0.26 + 0.05 * math.cos(t * 2.3)
                target_smile = 0.0
                target_arc = 0.0
                target_squint = 0.24
                target_glow = 0.65 + 0.20 * math.sin(t * 4.5)
            elif phase == "speaking":
                cadence = 0.5 + 0.5 * math.sin(t * 9.5) * math.cos(t * 3.7)
                target_open = (0.96 + 0.06 * cadence) * blink
                target_w = 1.05
                target_h = 1.02 + 0.06 * cadence
                target_lx = math.sin(t * 1.5) * 0.08
                target_ly = -0.04 + math.sin(t * 5.0) * 0.03
                target_smile = 0.52 + 0.14 * cadence
                target_arc = 0.0
                target_squint = 0.06
                target_glow = 0.85 + 0.12 * cadence
            else:  # done
                target_open = 0.95
                target_w = 1.08
                target_h = 0.96
                target_lx = 0.0
                target_ly = -0.05
                target_smile = 0.85
                target_arc = 1.0
                target_squint = 0.0
                target_glow = 0.95

            smooth = 1.0 - math.exp(-dt * 11.0)
            fast = 1.0 - math.exp(-dt * 24.0)
            self._open_l = _lerp(self._open_l, target_open, fast)
            self._open_r = _lerp(self._open_r, target_open, fast)
            self._width_scale = _lerp(self._width_scale, target_w, smooth)
            self._height_scale = _lerp(self._height_scale, target_h, smooth)
            self._look_x = _lerp(self._look_x, target_lx, smooth)
            self._look_y = _lerp(self._look_y, target_ly, smooth)
            self._smile = _lerp(self._smile, target_smile, smooth)
            self._happy_arc = _lerp(self._happy_arc, target_arc, smooth)
            self._squint = _lerp(self._squint, target_squint, smooth)
            self._glow = _lerp(self._glow, target_glow, smooth)

            # Animated 17-bar soundwave
            center = (WAVE_BARS - 1) / 2.0
            wave_smooth = 1.0 - math.exp(-dt * 16.0)
            energy_target = 0.0
            for i in range(WAVE_BARS):
                dist = abs(i - center) / center
                envelope = max(0.18, math.cos(dist * math.pi * 0.48) ** 1.4)
                if phase == "standby":
                    target_bar = 0.04 + 0.02 * (0.5 + 0.5 * math.sin(t * 1.5 - dist * 2.0))
                elif phase == "connecting":
                    travel = 0.5 + 0.5 * math.sin(t * 5.0 - i * 0.45)
                    target_bar = 0.08 + 0.34 * envelope * travel
                    energy_target = 0.35
                elif phase == "listening":
                    ripple = 0.5 + 0.5 * math.sin(t * 5.2 - dist * 4.2) * math.cos(t * 2.1 + i * 0.25)
                    target_bar = 0.10 + 0.46 * envelope * ripple
                    energy_target = 0.55
                elif phase == "thinking":
                    cursor = ((t * 1.15) % 1.0) * (WAVE_BARS - 1)
                    spot = math.exp(-((i - cursor) ** 2) / 5.5)
                    target_bar = 0.08 + 0.58 * spot
                    energy_target = 0.50
                elif phase == "speaking":
                    syllable = abs(math.sin(t * 8.4 + i * 0.58)) * 0.65 + abs(math.cos(t * 13.2 - i * 0.37)) * 0.35
                    target_bar = 0.14 + 0.86 * envelope * syllable
                    energy_target = 0.92
                else:  # done
                    ripple = 0.5 + 0.5 * math.sin(t * 4.0 - dist * 3.0)
                    target_bar = 0.10 + 0.30 * envelope * ripple
                    energy_target = 0.40
                self._wave[i] = _lerp(self._wave[i], _clamp(target_bar, 0.03, 1.0), wave_smooth)

            self._wave_energy = _lerp(self._wave_energy, energy_target, smooth)

            # Track UI render FPS over trailing 1.5s window
            self._frame_times.append(t)
            cutoff = t - 1.5
            while self._frame_times and self._frame_times[0] < cutoff:
                self._frame_times.pop(0)
            if len(self._frame_times) > 1:
                span = self._frame_times[-1] - self._frame_times[0]
                if span > 0:
                    self._ui_fps = (len(self._frame_times) - 1) / span

            dt_bj = datetime.fromtimestamp(w, BEIJING)
            pose = EyePose(
                open_l=self._open_l,
                open_r=self._open_r,
                width_scale=self._width_scale,
                height_scale=self._height_scale,
                look_x=self._look_x,
                look_y=self._look_y,
                smile=self._smile,
                happy_arc=self._happy_arc,
                squint=self._squint,
                glow=self._glow,
                accent=_accent_for(phase),
            )
            state = UIFrameState(
                mode=mode,
                mode_label=mode_label,
                phase=phase,
                eyes=pose,
                wave=tuple(self._wave),
                wave_energy=self._wave_energy,
                clock_hm=dt_bj.strftime("%H:%M"),
                clock_hms=dt_bj.strftime("%H:%M:%S"),
                date_str=dt_bj.strftime("%Y-%m-%d"),
                camera_fps=camera_fps,
                ui_fps=self._ui_fps,
                demo_mode=demo,
                connected=connected,
                ts=w,
                message=message,
                microphone=microphone,
                wifi=wifi if type(wifi) is bool else None,
            )
            self._last_state = state
            return state
