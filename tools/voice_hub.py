"""Realtime full-duplex MiniCPM-o voice hub dynamically bound to approved L3/L2 skills."""

from dataclasses import dataclass
from datetime import datetime
import io
import os
from pathlib import Path
from threading import Event, Lock
import time
from uuid import uuid4
import wave

import numpy as np

from core.realtime_session import MAX_DURATION, RealtimeDutySession, SimpleDutyScenario
from native.camera.agent import AgentCamera
from tools.omni import OmniSession
from tools.skill_board import VOICE_BUSY


_HUB_PROMPT = """你是智能家居语音管家「松果」，正在与主人进行实时全双工语音对话。
你可以像小爱同学一样自然聊天、回答各类常识问题，也可以调用已授权工具帮主人控制家里的智能设备或查询实时天气。
交互要求：
1. 回复简短、自然、口语化、有温度，像身边贴心管家，不要长篇大论。
2. 当主人要求控制设备（例如开灯、关灯、上升、下降等）或查天气时，先调用对应的工具，等拿到工具返回结果后再自然告诉主人执行结果；工具返回失败或不支持时如实说明。
3. 绝对不要念出工具名、JSON 字段名或 siid/piid 等技术参数。
4. 闲聊或常识问答直接口头回答，不要无故调用设备控制工具。"""


@dataclass(frozen=True, slots=True)
class _StillFrame:
    seq: int
    at: float
    _jpeg: bytes

    def jpeg(self):
        return self._jpeg


class _AudioOnlyCamera(AgentCamera):
    """Valid 640x360 dark JPEG frame source so voice hub never contends for the hardware camera."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._seq = 0
        self._running = False
        self._jpeg = self._build_jpeg()

    @property
    def error(self):
        return None

    @staticmethod
    def _build_jpeg():
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (640, 360), (20, 24, 28)).save(buf, format="JPEG", quality=70)
        return buf.getvalue()

    def start(self):
        self._running = True
        return self

    def pause(self):
        self._running = False

    def current(self, frame):
        return self._running and isinstance(frame, _StillFrame)

    def latest(self):
        if not self._running:
            return None
        self._seq += 1
        return _StillFrame(self._seq, self._clock(), self._jpeg)


class _HubScenario(SimpleDutyScenario):
    def __init__(self, *, prompt, tools, tool_handlers):
        super().__init__(
            prompt=prompt,
            tools=tools,
            tool_handlers=tool_handlers,
            task_name="voice-hub",
            reconnect=True,
            mute_uplink_during_playback=True,
            max_tool_calls=64,
        )
        self._first_unit = False
        self._greeted = False

    def on_first_unit(self, _session, _at):
        self._first_unit = True

    def on_tick(self, ctx, now):
        if self._first_unit and not self._greeted and ctx.client is not None and not ctx.is_stopped():
            self._greeted = True
            try:
                ctx.client.send_text("语音对话刚刚开启，请用一句简短亲切的话向主人打招呼，然后安静等主人开口。")
            except Exception:
                pass


def build_hub_tools(inbox):
    """Export all currently enabled L3 skills (and live city weather if present) as MiniCPM-o tools."""
    tools = []
    handlers = {}
    for release in inbox.installed():
        if release.bundle.get("level") != 3:
            continue
        if inbox.runtime.current_session(release.name) is None:
            continue
        desc = " ".join(release.bundle["description"].split())[:260]
        tools.append({
            "type": "function",
            "function": {
                "name": release.name,
                "description": f"{desc}。按主人语音要求传入简洁中文指令。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": "简洁中文控制指令，例如 开灯、关灯、上升、下降",
                        },
                    },
                    "required": ["command"],
                    "additionalProperties": False,
                },
            },
        })

        def make_handler(skill_name):
            def run_skill(_ctx, args):
                cmd = str(args.get("command", "")).strip()
                if not cmd:
                    return {"ok": False, "execution_status": "FAILED", "error": "empty_command"}
                session = inbox.runtime.current_session(skill_name)
                if session is None:
                    return {"ok": False, "execution_status": "FAILED", "error": "skill_not_enabled"}
                event_id = f"voice:{uuid4().hex}"
                payload = {"kind": "manual", "command": cmd, **inbox.site.context(inbox.store.clock())}
                try:
                    outcome = inbox.runtime.run(session.session_id, event_id, payload)
                except Exception as exc:
                    print(f"voice_hub tool={skill_name} err={type(exc).__name__}", flush=True)
                    return {
                        "ok": False,
                        "execution_status": "FAILED",
                        "error": type(exc).__name__,
                        "speech": "设备控制失败，请稍后再试。",
                    }
                if outcome.get("status") != "completed":
                    err = outcome.get("reason") or outcome.get("status") or "not_completed"
                    print(f"voice_hub tool={skill_name} cmd={cmd} status={outcome.get('status')} err={err}", flush=True)
                    return {
                        "ok": False,
                        "execution_status": "UNKNOWN" if "timeout" in str(err).lower() else "FAILED",
                        "error": str(err),
                        "speech": "设备控制未完成，请稍后再试。",
                    }
                res = outcome.get("result")
                status = res.get("execution_status") if isinstance(res, dict) else None
                print(
                    f"voice_hub tool={skill_name} cmd={cmd} ok={isinstance(res, dict) and res.get('ok')} status={status}",
                    flush=True,
                )
                return res if isinstance(res, dict) else {"ok": True, "result": res}
            return run_skill

        handlers[release.name] = make_handler(release.name)

    if inbox.site.city is not None:
        city_name = inbox.site.city.city
        tools.append({
            "type": "function",
            "function": {
                "name": "query_city_weather",
                "description": f"查询{city_name}今天的实时天气预报（概况、最低最高温、是否降雨与预计降雨时间）。",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
        })

        def run_weather(_ctx, _args):
            reading = inbox.site.city.read()
            print(f"voice_hub tool=query_city_weather ok={reading.get('ok')}", flush=True)
            return reading

        handlers["query_city_weather"] = run_weather

    return tools, handlers


class _VoiceRecorder:
    """Mixes 48 kHz mono S16LE mic frames with digital MiniCPM-o playback into one crisp WAV."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._ai_buf = bytearray()
        self._wav = wave.open(str(self.path), "wb")
        self._wav.setnchannels(1)
        self._wav.setsampwidth(2)
        self._wav.setframerate(48000)
        self._frames = 0
        self._closed = False

    def offer_ai(self, pcm48):
        if not pcm48:
            return
        with self._lock:
            if not self._closed and len(self._ai_buf) < 48000 * 2 * 60:
                self._ai_buf.extend(pcm48)

    def interrupt_ai(self):
        with self._lock:
            self._ai_buf.clear()

    def on_mic(self, _at, mic_pcm):
        if not mic_pcm or len(mic_pcm) % 2:
            return
        with self._lock:
            if self._closed or self._frames >= 48000 * (MAX_DURATION + 10):
                return
            n = len(mic_pcm)
            if self._ai_buf:
                take = min(n, len(self._ai_buf))
                take -= take % 2
                ai_chunk = bytes(self._ai_buf[:take])
                del self._ai_buf[:take]
                if take < n:
                    ai_chunk += bytes(n - take)
                mic_arr = np.frombuffer(mic_pcm, dtype=np.int16).astype(np.int32)
                ai_arr = np.frombuffer(ai_chunk, dtype=np.int16).astype(np.int32)
                mixed = np.clip(mic_arr + ai_arr, -32768, 32767).astype(np.int16).tobytes()
            else:
                mixed = mic_pcm
            self._wav.writeframes(mixed)
            self._frames += n // 2

    def close(self):
        with self._lock:
            if self._closed:
                return 0.0
            self._closed = True
            self._wav.close()
            secs = self._frames / 48000.0
            print(f"voice_hub saved {self.path} {secs:.1f}s", flush=True)
            return secs


class _RecordingSpeakerProxy:
    def __init__(self, inner, recorder):
        self._inner = inner
        self._recorder = recorder

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, *args):
        return self._inner.__exit__(*args)

    def offer(self, pcm48):
        ok = self._inner.offer(pcm48)
        if ok and self._recorder is not None:
            self._recorder.offer_ai(pcm48)
        return ok

    def interrupt(self):
        if self._recorder is not None:
            self._recorder.interrupt_ai()
        return self._inner.interrupt()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class VoiceHub:
    """Lifecycle wrapper for one live MiniCPM-o voice hub session on the board."""

    def __init__(self, *, hardware=True, key_file=None, busy_path=VOICE_BUSY,
                 realtime_factory=None, speaker_factory=None, record_dir=None):
        self._hardware = hardware
        self._key_file = key_file
        self._busy_path = busy_path
        self._realtime_factory = realtime_factory
        self._speaker_factory = speaker_factory
        self._record_dir = Path(record_dir) if record_dir else Path("/var/lib/pineacam-skills/voice_recordings")
        self._lock = Lock()
        self._session = None
        self._stop = None
        self._recorder = None
        self._tools = ()

    def is_running(self):
        with self._lock:
            if self._session is None:
                return False
            end = self._session.status().get("end")
            if end is not None:
                self._cleanup_locked()
                return False
            return True

    def _cleanup_locked(self):
        session, self._session, self._stop = self._session, None, None
        recorder, self._recorder = self._recorder, None
        self._tools = ()
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        if recorder is not None:
            try:
                return recorder.close()
            except Exception:
                pass
        return 0.0

    def start(self, inbox, *, duration=MAX_DURATION):
        seconds = max(30, min(int(duration), MAX_DURATION))
        with self._lock:
            if self._session is not None and self._session.status().get("end") is None:
                names = "、".join(self._tools) or "无（仅自由聊天）"
                return f"语音对话已在运行中（已挂载工具：{names}）。发「结束语音对话」可停止。"
            self._cleanup_locked()
            tools, handlers = build_hub_tools(inbox)
            scenario = _HubScenario(prompt=_HUB_PROMPT, tools=tools, tool_handlers=handlers)
            factory = self._realtime_factory
            if factory is None:
                key = self._key_file
                if key is None:
                    cred = os.environ.get("CREDENTIALS_DIRECTORY")
                    key = Path(cred) / "map.key" if cred else Path("/root/.config/pineacam-door/modelbest.key")
                omni = OmniSession(key, busy_path=self._busy_path if self._hardware else None, timeout=15)
                factory = omni.connect
            recorder = None
            if self._hardware:
                stamp = datetime.now(inbox.site.zone).strftime("%Y%m%d-%H%M%S")
                try:
                    recorder = _VoiceRecorder(self._record_dir / f"voice-{stamp}.wav")
                except OSError:
                    recorder = None

            base_speaker = self._speaker_factory
            if base_speaker is None:
                from native.audio.realtime import RealtimeSpeaker
                base_speaker = RealtimeSpeaker

            def speaker_factory(**kwargs):
                inner = base_speaker(**kwargs)
                return _RecordingSpeakerProxy(inner, recorder) if recorder is not None else inner

            stop = Event()
            session = RealtimeDutySession(
                _AudioOnlyCamera(),
                rule="与主人进行自然实时语音对话，并按需调用已挂载的智能家居工具。",
                scenario=scenario,
                realtime_factory=factory,
                speaker_factory=speaker_factory,
                hardware=self._hardware,
                busy_path=self._busy_path,
                duration=seconds,
                owner_timezone=inbox.site.zone,
                stop=stop,
                on_audio=recorder.on_mic if recorder is not None else None,
            )
            session.__enter__()
            self._session = session
            self._stop = stop
            self._recorder = recorder
            self._tools = tuple(t["function"]["name"] for t in tools)
        names = "、".join(self._tools) or "无（仅自由聊天）"
        return (f"松果实时语音对话已开启（单次最长 {seconds // 60} 分钟，并同步录制双端清晰音频）。\n"
                f"已动态挂载工具：{names}\n"
                f"现在可以直接对着开发板说话聊天或控制设备。发「结束语音对话」可随时停止。")

    def stop(self):
        with self._lock:
            if self._session is None:
                return "当前没有正在运行的语音对话。"
            if self._stop is not None:
                self._stop.set()
            secs = self._cleanup_locked()
        extra = f"本次双端对话音频已保存（{secs:.1f} 秒）。" if secs > 0.1 else ""
        return f"松果实时语音对话已结束，麦克风与扬声器已释放。{extra}"
