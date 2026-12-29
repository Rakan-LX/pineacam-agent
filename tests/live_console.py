"""Temporary loopback console for supervised board checks."""

import argparse
import base64
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
from select import select
import signal
import socket
import sys
from threading import Condition, Event, Lock, Thread
import time


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from native.busy import BusyLease, DeviceBusy
from native.video.maix_avc import AVCWorkerError, valid_vin_size
from tests.live_audio import EXPECTED_REPLY, PROMPT, SPEAKER_TEXT, run_hardware, run_simulated
from tests.live_avc import CONTENT_TYPE, MAX_UNIT_BYTES, PACKET_HEADER, Reader, avc_codec


HEARTBEAT_SECONDS = 15
IDLE_SECONDS = 15 * 60
FRAME_WAIT_SECONDS = .6
AVC_BITRATE = 4_000_000
AVC_FPS = 30
METRICS_SECONDS = 2
_ISP_LOCK_FAILURE_STAGES = frozenset({
    "locking camera frame rate", "reading initial ISP AE parameters",
    "applying fixed ISP timing", "reading back ISP AE parameters",
    "checking configured camera frame rate",
})
AUDIO_ACTIONS = ("speaker", "mic", "dialog")
ACTIONS = (*AUDIO_ACTIONS, "start", "pause", "stop", "quit")
_SIM_FRAME = base64.b64decode(
"/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA0JCgwKCA0MCwwPDg0QFCIWFBISFCkdHxgiMSszMjArLy42PE1C"
    "NjlJOi4vQ1xESVBSV1dXNEFfZl5UZU1VV1P/2wBDAQ4PDxQSFCcWFidTNy83U1NTU1NTU1NTU1NTU1NTU1NT"
    "U1NTU1NTU1NTU1NTU1NTU1NTU1NTU1NTU1NTU1NTU1P/wAARCAB4AKADASIAAhEBAxEB/8QAGgABAQADAQEA"
    "AAAAAAAAAAAAAAUDBAYCB//EAEEQAAECAwIICwUFCQAAAAAAAAABAgMEEQUTEjVScnOBscEGFCExNEFDcZGT"
    "4SIyUWGCIzNEYrIVFkJTVKPC0eL/xAAZAQEBAQEBAQAAAAAAAAAAAAAAAQIDBAX/xAAeEQEBAAICAwEBAAAA"
    "AAAAAAAAAQIRA0ESITEEIv/aAAwDAQACEQMRAD8A40AHdwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAGSXRFmYSK"
    "iKivSqL3lmK2Ug0vIcNK83sehGlelQc9NpStXste4qX693khkw/L9BeSGTD8v0JgJs0p3khkw/L9BeSGTD8v"
    "0JgGzSneSGTD8v0PcaDAWUiPZCh+4qoqNT4Ekruxauh3FlSoQAI0AAAAAAAAAAAAAMkr0qDnptKVq9lr3E2V"
    "6VBz02lK1ey17h0naeACKAAAV3YtXQ7iQV3YtXQ7ixKhAAKAAAAAAAAAAAAAMkr0qDnptKVq9lr3E2V6VBz0"
    "2lK1ey17h0naeACKGeUlI87GSFLQ1iPpWiclE7zAUbHtaJZUZ7msSJDelHsVaVpzLXq5zOdymN8frWOrf6+N"
    "B7XMerXtVrmrRUVKKilV2LV0O4nzk1EnZqJMRlTDetVolETqRCg7Fq6Hcax3r2xlrfpCABVAAAAAAAAAAAAA"
    "GSV6VBz02lK1ey17ibK9Kg56bSlavZa9w6TtPABFAAAK7sWrodxIK7sWrodxYlQgAFdHK8FeMSkGNxzBvGNf"
    "g3VaVSvxMicEaqqce5lp91/0X7LxVJ6Bn6UNhvvP79yHzMv0ckt9voY8PHZ8cLbVj/sm5+3vb3C/gwaUp81+"
    "JLOo4a/gvr/xOXPdw5XLCWvHy4zHOyAAOrmA9Xb8h3gLt+Q7wA8g9Xb8h3gLt+Q7wA9SvSoOem0pWr2WvcT5"
    "ZjkmoVWu99Or5lC1ey17h0naeACKAAAV3YtXQ7iQV15bNWn8rcWJWvwcnIEjPxIkzEwGLCVqLRV5ap8O47GT"
    "nIE9CWJLRMNiOwVWipy6+8+d3b8h3gdfwRRW2XFqip9svPmtOec7K24tuWdBivhxJij2OVrkwHcipqPP7wWZ"
    "/U/23f6OQtNjltSbo133z+r8ymtdvyHeBfCGney1sSE1HbBgR8OI6tEwHJXkr1oZJ20JWQwONRbvDrg+yq1p"
    "z8yfM5Dg4xyW5LKrVRPa6vyqU+GLVdxOiKvv8yZpnxm9CNbcxCmrWjxoDsOG7BotFSvsonWaJ6u35DvAXb8h"
    "3gdFbwACAAAAAAAAAAAAAAdNwaxfE0q7EOZBLNjPP4wmdK7apgAKN+w8bwPq/Spv8KPwv17iCCa97AAFAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAf/9k="
)


class Rejected(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message


class Job:
    def __init__(self, action, hardware, *, device=None):
        self.action = action
        self.stop = Event()
        self.lease = BusyLease(device=device) if hardware else None
        if self.lease is not None:
            self.lease.acquire()

    def close(self):
        if self.lease is not None:
            self.lease.close()


class Console:
    actions = ACTIONS

    def __init__(self, hardware, *, avc=False, synthetic_video=False,
                 width=1920, height=1080, fps=AVC_FPS, bitrate=AVC_BITRATE):
        if (avc and not hardware) or (synthetic_video and not avc):
            raise ValueError("AVC requires hardware mode")
        if avc and not synthetic_video and fps != AVC_FPS:
            raise ValueError("live AVC requires a fixed 30 fps")
        self.hardware = hardware
        self.avc = avc
        self.synthetic_video = synthetic_video
        if not avc:
            width, height = (320, 240) if hardware else (160, 120)
        self.width, self.height = width, height
        self.fps, self.bitrate = fps, bitrate
        self.avc_reader = None
        self.video_codec = None
        self.lock = Lock()
        self.frame_changed = Condition(self.lock)
        self.frame_stats = deque(maxlen=180)
        self._reset_avc_status()
        self._reset_avc_failure()
        self.last_heartbeat = time.monotonic()
        self.camera = "paused"
        self.audio = self.phase = "idle"
        self.camera_job = self.audio_job = None
        self.camera_error = self.audio_error = None
        self.frame_id = 0
        self.jpeg = self.mic_level = self.dialog_result = self.warning = None
        self.closing = False

    def snapshot(self, *, heartbeat=False):
        with self.lock:
            self._expire()
            if heartbeat and not self.closing:
                self.last_heartbeat = time.monotonic()
            return {
                "mode": "hardware" if self.hardware else "simulate",
                "camera": self.camera,
                "audio": self.audio,
                "phase": self.phase,
                "frame_id": self.frame_id,
                "preview_format": "avc" if self.avc else "jpeg",
                "video_source": "synthetic" if self.synthetic_video or not self.hardware else "camera",
                "video_width": self.width,
                "video_height": self.height,
                "video_fps": self.fps if self.avc else None,
                "video_bitrate": self.bitrate if self.avc else None,
                "video_codec": self.video_codec,
                "audio_available": not self.synthetic_video,
                **self._frame_metrics(),
                **self.avc_status,
                **self.avc_failure,
                "mic_level": self.mic_level,
                "dialog_result": self.dialog_result,
                "camera_error": self.camera_error,
                "audio_error": self.audio_error,
                "warning": self.warning or self.audio_error or self.camera_error,
                "closing": self.closing,
                "prompt": PROMPT,
                "speaker_text": SPEAKER_TEXT,
                "expected_reply": EXPECTED_REPLY,
            }

    def _reset_avc_status(self):
        self.last_avc_capture = None
        self.avc_status = {
            "device_fps": None,
            "isp_fps_locked": None,
            "capture_interval_max_ms": None,
            "capture_intervals_over_50ms": None,
            "vin_source_width": None,
            "vin_source_height": None,
        }

    def _reset_avc_failure(self):
        self.avc_failure = {
            "camera_error_code": None,
            "camera_error_kind": None,
            "camera_error_stage": None,
            "camera_error_line": None,
            "camera_error_signal": None,
            "camera_error_source_width": None,
            "camera_error_source_height": None,
        }

    def _frame_metrics(self):
        cutoff = time.monotonic() - METRICS_SECONDS
        while self.frame_stats and self.frame_stats[0][2] < cutoff:
            self.frame_stats.popleft()
        capture_fps = preview_fps = encoding_ms = None
        count = len(self.frame_stats)
        if count:
            encoding_ms = round(sum(sample[3] for sample in self.frame_stats) / count, 2)
        if count > 1:
            raw_first, capture_first, published_first, _ = self.frame_stats[0]
            raw_last, capture_last, published_last, _ = self.frame_stats[-1]
            capture_span = capture_last - capture_first
            preview_span = published_last - published_first
            if capture_span > 0:
                capture_fps = round((raw_last - raw_first) / capture_span, 1)
            if preview_span > 0:
                preview_fps = round((count - 1) / preview_span, 1)
        return {
            "capture_fps": capture_fps,
            "preview_fps": preview_fps,
            "jpeg_ms": None if self.avc else encoding_ms,
            "encode_ms": encoding_ms if self.avc else None,
        }

    def frame(self, after=None):
        deadline = time.monotonic() + FRAME_WAIT_SECONDS
        with self.frame_changed:
            if self.avc:
                raise Rejected(404, "当前为 AVC 预览。")
            if after is None:
                self._expire()
                return self.frame_id, self.jpeg
            while True:
                self._expire()
                if self.closing or self.camera not in ("starting", "live"):
                    raise Rejected(404, "暂无相机画面。")
                if self.jpeg is not None and self.frame_id > after:
                    return self.frame_id, self.jpeg
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self.frame_id, None
                self.frame_changed.wait(remaining)

    def open_avc(self):
        with self.frame_changed:
            self._expire()
            if not self.avc or self.closing or self.camera not in ("starting", "live"):
                raise Rejected(404, "暂无 AVC 预览。")
            if self.avc_reader is not None:
                raise Rejected(409, "已有浏览器在查看 AVC 预览。")
            self.avc_reader = Reader(self.frame_changed)
            return self.avc_reader

    def close_avc(self, reader):
        with self.frame_changed:
            if self.avc_reader is reader:
                self._close_avc()

    def _close_avc(self):
        if self.avc_reader is not None:
            self.avc_reader.close()
            self.avc_reader = None

    def maintain(self, *, shutdown=False):
        with self.lock:
            if shutdown:
                self.closing = True
                self._pause()
            self._expire()
            return self.closing and self.camera_job is None and self.audio_job is None

    def _expire(self):
        elapsed = time.monotonic() - self.last_heartbeat
        if elapsed >= IDLE_SECONDS:
            self.closing = True
        if elapsed >= HEARTBEAT_SECONDS and (
            self.camera_job is not None and not self.camera_job.stop.is_set()
            or self.audio_job is not None and not self.audio_job.stop.is_set()
        ):
            self.warning = "电脑端心跳已断开，采集已暂停。"
            self._pause()

    def _stop_audio(self):
        if self.audio_job is not None:
            self.audio_job.stop.set()
            self.audio = self.phase = "stopping"
            self.mic_level = None

    def _pause(self):
        self._close_avc()
        self.jpeg = self.video_codec = None
        self.frame_stats.clear()
        self._reset_avc_status()
        self.frame_changed.notify_all()
        if self.camera_job is None:
            self.camera = "paused"
        else:
            self.camera_job.stop.set()
            self.camera = "stopping"
        self._stop_audio()

    def act(self, action):
        with self.lock:
            self._expire()
            if self.closing:
                raise Rejected(409, "调试服务正在关闭。")
            if action not in self.actions:
                raise Rejected(404, "找不到调试操作。")
            self._act(action)
            self.last_heartbeat = time.monotonic()
            self.warning = None
        return self.snapshot()

    def _act(self, action):
        if action in ("pause", "quit"):
            self.closing = action == "quit"
            self._pause()
        elif action == "stop":
            self._stop_audio()
        else:
            self._start_job(action)

    def _start_job(self, action):
        is_camera = action == "start"
        if not is_camera and self.synthetic_video:
            raise Rejected(409, "合成视频模式不使用音频设备。")
        if (self.camera_job if is_camera else self.audio_job) is not None:
            raise Rejected(409, "相机正在运行或释放。" if is_camera else "音频正在运行或释放。")
        other = self.audio_job if is_camera else self.camera_job
        if other is not None and other.stop.is_set():
            raise Rejected(409, "正在释放设备，请稍候。")
        try:
            device = None
            if is_camera and self.avc:
                device = "avc_encoder" if self.synthetic_video else "camera"
            job = Job(action, self.hardware, device=device)
        except DeviceBusy:
            raise Rejected(409, "设备正在被其他程序使用。") from None
        except OSError:
            raise Rejected(503, "无法取得设备忙标记。") from None
        if is_camera:
            self.camera_job = job
            self.camera = "starting"
            self.camera_error = None
            self._reset_avc_status()
            self._reset_avc_failure()
        else:
            self.audio_job = job
            self.audio = action
            self.phase = "listening" if action == "mic" else "playing"
            self.audio_error = None
            if action == "dialog":
                self.dialog_result = None
        try:
            Thread(target=self._run, args=(job,), daemon=True).start()
        except RuntimeError:
            self._complete(job, True)
            raise Rejected(503, "无法启动调试任务。") from None

    def _run(self, job):
        failed = False
        avc_error = None
        try:
            if job.stop.is_set():
                return
            if job.action == "start":
                if self.avc:
                    self._avc_frames(job.stop)
                else:
                    self._camera_frames(job.stop)
            else:
                runner = run_hardware if self.hardware else run_simulated
                result = runner(job.action, job.stop,
                                lambda value: self._set_audio(job, "phase", value),
                                lambda value: self._set_audio(job, "mic_level", value))
                if job.action == "dialog":
                    self._set_audio(job, "dialog_result", result)
        except Exception as error:
            failed = True
            if job.action == "start" and self.avc:
                avc_error = error if isinstance(error, AVCWorkerError) else AVCWorkerError(
                    "AVC preview failed", kind="Exception",
                )
        finally:
            with self.lock:
                self._complete(job, failed, avc_error)

    def _complete(self, job, failed, avc_error=None):
        try:
            job.close()
        except OSError:
            failed = True
        if job.action == "start":
            self._close_avc()
            self.camera_job = self.jpeg = self.video_codec = None
            self.frame_stats.clear()
            self.frame_changed.notify_all()
            stopped = job.stop.is_set()
            self.camera = "error" if failed and not stopped else "paused"
            if failed and (not stopped or avc_error is not None):
                self.camera_error = ("硬编码预览失败，请检查编码器和输入设备。"
                                     if self.avc else "相机采集失败，请检查设备占用和相机接口。")
                if self.avc:
                    self._describe_avc_failure(avc_error or AVCWorkerError(
                        "AVC preview failed", kind="Exception",
                    ))
        else:
            self.audio_job = self.mic_level = None
            self.audio = self.phase = "idle"
            if failed and not job.stop.is_set():
                self.audio_error = {
                    "speaker": "扬声器测试失败，请检查播放设备和语音合成连接。",
                    "mic": "本地电平读取失败，请检查麦克风和音频设备占用。",
                    "dialog": "语音对话失败，请检查音频设备和比赛语音服务连接。",
                }[job.action]
                if job.action == "dialog":
                    self.dialog_result = "error"

    def _describe_avc_failure(self, error):
        details = AVCWorkerError.diagnostics(error)
        self.avc_failure.update(
            camera_error_code=details["code"], camera_error_kind=details["kind"],
            camera_error_stage=details["step"], camera_error_line=details["line"],
            camera_error_signal=details["signal"],
            camera_error_source_width=details.get("source_width"),
            camera_error_source_height=details.get("source_height"),
        )
        # A progress checkpoint records an attempted step. Only a failure packet
        # can classify an ISP operation as failed.
        if type(error.step) is not str:
            return
        if error.step in _ISP_LOCK_FAILURE_STAGES:
            self.avc_status["isp_fps_locked"] = False
            self.camera_error = "相机固定帧率设置或回读失败。"
        elif error.step == "verifying camera read cadence":
            self.avc_status["isp_fps_locked"] = True
            self.camera_error = "相机实际采集帧率超出允许偏差。"

    def _set_audio(self, job, name, value):
        with self.lock:
            if not job.stop.is_set():
                setattr(self, name, value)

    def _publish(self, stop, data, raw_seq, raw_at, jpeg_ms):
        with self.frame_changed:
            if not stop.is_set():
                self.frame_id += 1
                self.jpeg = data
                self.camera = "live"
                self.frame_stats.append((raw_seq, raw_at, time.monotonic(), jpeg_ms))
                self.frame_changed.notify_all()

    def _avc_frames(self, stop):
        from native.video.avc_worker import stream

        stream(stop, lambda unit: self._publish_avc(stop, unit), width=self.width,
               height=self.height, fps=self.fps, bitrate=self.bitrate,
               gop=self.fps, synthetic=self.synthetic_video, prefetch=True)
        if not stop.is_set():
            raise RuntimeError("AVC worker stopped")

    def _publish_avc(self, stop, unit):
        if not 0 < len(unit.data) <= MAX_UNIT_BYTES:
            raise RuntimeError("invalid AVC access-unit size")
        codec = avc_codec(unit.data) if unit.keyframe else None
        with self.frame_changed:
            if stop.is_set():
                return
            if codec is not None:
                self.video_codec = codec
            if self.video_codec is None:
                return
            self.frame_id += 1
            self.camera = "live"
            captured_at = unit.capture_at
            if not self.synthetic_video:
                if unit.device_fps is not None:
                    # The C++ camera path verifies fixed ISP timing before publishing.
                    self.avc_status["device_fps"] = unit.device_fps
                    self.avc_status["isp_fps_locked"] = True
                source_width = getattr(unit, "source_width", None)
                source_height = getattr(unit, "source_height", None)
                if valid_vin_size(source_width, source_height):
                    self.avc_status.update(vin_source_width=source_width, vin_source_height=source_height)
            previous = self.last_avc_capture
            if previous is not None and unit.captured == previous[0] + 1:
                interval_ms = (captured_at - previous[1]) * 1000
                if interval_ms > 0:
                    maximum = self.avc_status["capture_interval_max_ms"] or 0
                    late = self.avc_status["capture_intervals_over_50ms"] or 0
                    self.avc_status["capture_interval_max_ms"] = round(max(maximum, interval_ms), 2)
                    self.avc_status["capture_intervals_over_50ms"] = late + (interval_ms > 50)
            self.last_avc_capture = (unit.captured, captured_at)
            self.frame_stats.append((unit.captured, captured_at, time.monotonic(),
                                     unit.encode_seconds * 1000))
            if self.avc_reader is not None:
                self.avc_reader.offer(unit)

    def _camera_frames(self, stop):
        if not self.hardware:
            seq = 0
            while not stop.is_set():
                seq += 1
                self._publish(stop, _SIM_FRAME, seq, time.monotonic(), 0.0)
                stop.wait(.125)
            return

        from native.camera import Camera

        with Camera(hardware=True) as camera, camera.subscribe() as preview:
            while not stop.is_set():
                frame = preview.take(.10)
                if frame is None:
                    if not camera.running:
                        raise RuntimeError("camera stopped")
                    continue
                started = time.perf_counter()
                jpeg = frame.jpeg()
                jpeg_ms = (time.perf_counter() - started) * 1000
                self._publish(stop, jpeg, frame.seq, frame.at, jpeg_ms)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def handle_one_request(self):
        super().handle_one_request()
        if not self.close_connection:
            self.request.settimeout(1.0)

    def log_message(self, *_):
        pass

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        self._json(code, {"error": "请求未获支持。"})

    def _response_headers(self, code, content_type, length=None, **headers):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()

    def _send(self, code, body, content_type, **headers):
        self._response_headers(code, content_type, None if code == 204 else len(body), **headers)
        self.wfile.write(body)

    def _json(self, code, data):
        self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _check_source(self, *, post=False):
        host = self.server.authority
        origin = self.headers.get_all("Origin")
        source = self.headers.get_all("Sec-Fetch-Site")
        if (self.headers.get_all("Host") != [host]
                or source not in (None, ["none"], ["same-origin"])
                or (origin is not None or post) and origin != [f"http://{host}"]
                or post and self.headers.get_all("X-Yingmen") != ["1"]):
            raise Rejected(403, "请求来源无效。")

    def do_GET(self):
        try:
            self._check_source()
            path, _, query = self.path.partition("?")
            if path == "/":
                self._page()
            elif path == "/api/status":
                self._json(200, self.server.console.snapshot(heartbeat=query != "passive=1"))
            elif path == "/stream.avc":
                self._avc_stream()
            elif path == "/frame.jpg":
                after = self._after(query)
                frame_id, jpeg = self.server.console.frame(after)
                if jpeg is None and after is None:
                    raise Rejected(404, "暂无相机画面。")
                if jpeg is None:
                    self._send(204, b"", "image/jpeg")
                else:
                    self._send(200, jpeg, "image/jpeg", X_Frame_Id=str(frame_id))
            else:
                raise Rejected(404, "找不到页面。")
        except Rejected as error:
            self._json(error.code, {"error": error.message})

    def _avc_stream(self):
        if self.request_version != "HTTP/1.1":
            raise Rejected(400, "AVC 预览需要 HTTP/1.1。")
        console = self.server.console
        reader = console.open_avc()
        self.close_connection = True
        try:
            self.connection.settimeout(.6)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
            self._response_headers(200, CONTENT_TYPE, Transfer_Encoding="chunked")
            while True:
                closed, packet = reader.read(.2)
                if closed:
                    self.wfile.write(b"0\r\n\r\n")
                    return
                if select([self.connection], [], [], 0)[0]:
                    return
                if packet is not None:
                    payload, timestamp, flags = packet
                    header = PACKET_HEADER.pack(len(payload), timestamp, flags)
                    size = len(header) + len(payload)
                    self.wfile.write(f"{size:x}\r\n".encode() + header + payload + b"\r\n")
        except OSError:
            pass
        finally:
            console.close_avc(reader)

    @staticmethod
    def _after(query):
        if not query:
            return None
        name, _, value = query.partition("=")
        if (name != "after" or len(value) > 19 or not value.isascii()
                or not value.isdecimal() or int(value) >= 2 ** 63):
            raise Rejected(400, "帧号参数无效。")
        return int(value)

    def _page(self):
        try:
            page = (ROOT / "ui" / "live.html").read_bytes()
        except OSError:
            raise Rejected(503, "调试页面不可用。") from None
        nonce = secrets.token_urlsafe(18)
        page = page.replace(b"<script>", f'<script nonce="{nonce}">'.encode())
        policy = ("default-src 'none'; style-src 'unsafe-inline'; "
                  f"script-src 'nonce-{nonce}'; connect-src 'self'; img-src 'self' blob: data:; "
                  "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self._send(200, page, "text/html; charset=utf-8", Content_Security_Policy=policy)

    def do_POST(self):
        # Rejected requests may leave an unread body. Control calls are infrequent.
        self.close_connection = True
        try:
            self._check_source(post=True)
            action = self.path.removeprefix("/api/")
            if not self.path.startswith("/api/") or action not in self.server.console.actions:
                raise Rejected(404, "找不到调试操作。")
            size = self.headers.get_all("Content-Length")
            try:
                if (self.headers.get("Transfer-Encoding") is not None
                        or self.headers.get_content_type() != "application/json"
                        or size is None or len(size) != 1 or not size[0].isascii()
                        or not size[0].isdecimal() or not 2 <= int(size[0]) <= 64
                        or json.loads(self.rfile.read(int(size[0]))) != {}):
                    raise ValueError
            except (ValueError, TimeoutError):
                raise Rejected(400, "需要空 JSON 对象。") from None
            self._json(202, self.server.console.act(action))
        except Rejected as error:
            self._json(error.code, {"error": error.message})


class Server(ThreadingHTTPServer):
    timeout = .2
    daemon_threads = False

    def __init__(self, port, console):
        self.console = console
        self.authority = f"127.0.0.1:{port}"
        self.connections = set()
        self.connections_lock = Lock()
        super().__init__(("127.0.0.1", port), Handler)

    def get_request(self):
        connection, address = super().get_request()
        with self.connections_lock:
            self.connections.add(connection)
        return connection, address

    def shutdown_request(self, connection):
        try:
            super().shutdown_request(connection)
        finally:
            with self.connections_lock:
                self.connections.discard(connection)

    def server_close(self):
        # Wake handlers waiting for the next keep-alive request without shutting
        # down the write side of the quit response.
        with self.connections_lock:
            for connection in self.connections:
                try:
                    connection.shutdown(socket.SHUT_RD)
                except OSError:
                    pass
        super().server_close()

    def handle_error(self, *_):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--hardware", action="store_true")
    mode.add_argument("--simulate", action="store_true")
    parser.add_argument("--port", type=int, default=18763)
    parser.add_argument("--avc", action="store_true", help="Use the board H.264 encoder for preview")
    parser.add_argument("--synthetic-video", action="store_true",
                        help="Feed the hardware encoder a generated pattern; disable all device audio")
    parser.add_argument("--width", type=int)
    parser.add_argument("--height", type=int)
    parser.add_argument("--fps", type=int)
    parser.add_argument("--bitrate", type=int, choices=(AVC_BITRATE,),
                        help="AVC CBR bitrate in bits per second")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be 1–65535")
    video_options = (args.width, args.height, args.fps, args.bitrate)
    if args.avc and not args.hardware:
        parser.error("--avc requires --hardware")
    if not args.avc and (args.synthetic_video or any(value is not None for value in video_options)):
        parser.error("video options require --avc")
    width = 1920 if args.width is None else args.width
    height = 1080 if args.height is None else args.height
    fps = AVC_FPS if args.fps is None else args.fps
    bitrate = AVC_BITRATE if args.bitrate is None else args.bitrate
    if (width, height) not in ((1920, 1080), (1280, 720)):
        parser.error("AVC dimensions must be 1920x1080 or 1280x720")
    if not 1 <= fps <= AVC_FPS:
        parser.error("AVC requires 1–30 fps")
    if args.avc and not args.synthetic_video and fps != AVC_FPS:
        parser.error("live AVC requires a fixed 30 fps")
    if args.hardware and sys.platform != "linux":
        parser.error("hardware requires the Linux board")
    if args.hardware:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        # Use the board's fixed search path and trust store for hardware helpers.
        os.environ.clear()
        os.environ.update(PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                          LANG="C.UTF-8")

    down = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: down.set())
    console = Console(args.hardware, avc=args.avc, synthetic_video=args.synthetic_video,
                      width=width, height=height, fps=fps, bitrate=bitrate)
    try:
        with Server(args.port, console) as server:
            while not console.maintain(shutdown=down.is_set()):
                server.handle_request()
    except OSError:
        print("Failed to open the loopback live console.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
