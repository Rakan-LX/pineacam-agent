"""Exercise the board AVC encoder and decoder using only synthetic video."""

import argparse
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Timer
import time


_START_CODE = re.compile(rb"\x00\x00(?:\x00)?\x01")
_BITRATE = 4_000_000
_WORKER_ERROR_CODES = frozenset({
    "board_required", "launch_failed", "reap_timeout", "response_timeout", "worker_disconnected",
    "worker_exited", "invalid_worker_response", "maix_unavailable", "encode_failed",
    "decode_failed", "request_failed", "invalid_packet_size", "source_open_failed",
    "invalid_decode_result", "avc_error",
})
_ERROR_KINDS = frozenset({
    "Exception", "ImportError", "AVCWorkerError", "TypeError", "ValueError", "OSError", "RuntimeError",
})
_ERROR_STEPS = frozenset({
    "worker", "initializing or running encoder", "capturing a frame", "preparing synthetic input",
    "normalizing H.264", "decoding H.264",
})


class ProbeFailure(RuntimeError):
    pass


def nal_types(data):
    starts = list(_START_CODE.finditer(data))
    if not starts or any(data[:starts[0].start()]):
        raise ProbeFailure("access unit is not Annex B")
    types = []
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(data)
        if start.end() >= end:
            raise ProbeFailure("empty Annex B NAL")
        header = data[start.end()]
        kind = header & 31
        if header & 128 or not 1 <= kind <= 23:
            raise ProbeFailure("invalid H.264 NAL header")
        types.append(kind)
    return types


def check_access_unit(unit):
    kinds = nal_types(unit.data)
    idr = 5 in kinds
    if idr != unit.keyframe or not any(1 <= kind <= 5 for kind in kinds):
        raise ProbeFailure("access unit does not match its frame or IDR flag")
    if idr and not {7, 8}.issubset(kinds[:kinds.index(5)]):
        raise ProbeFailure("IDR is missing preceding SPS and PPS")
    return idr


def release_status(lease):
    try:
        return lease.path.read_bytes() != f"{os.getpid()}\n".encode()
    except FileNotFoundError:
        return True


def encode_sample(module, lease, path, args, stop, evidence):
    timestamps = []
    encoded_seconds = 0.0
    last_encoded = last_captured = keyframes = written = 0
    timed_out = Event()

    def expire():
        timed_out.set()
        stop.set()

    try:
        with path.open("wb") as output:
            def receive(unit):
                nonlocal encoded_seconds, last_encoded, last_captured, keyframes, written
                if stop.is_set():
                    return
                keyframe = check_access_unit(unit)
                if not timestamps and not keyframe:
                    raise ProbeFailure("first access unit is not independently decodable")
                if (not math.isfinite(unit.at) or timestamps and unit.at <= timestamps[-1]
                        or unit.encoded <= last_encoded or unit.captured < last_captured
                        or unit.captured < unit.encoded
                        or not math.isfinite(unit.encode_seconds) or unit.encode_seconds < 0):
                    raise ProbeFailure("invalid access unit counters or timing")
                written += output.write(unit.data)
                keyframes += int(keyframe)
                timestamps.append(unit.at)
                encoded_seconds += unit.encode_seconds
                last_encoded, last_captured = unit.encoded, unit.captured
                if len(timestamps) == args.frames:
                    stop.set()

            with lease:
                evidence["busy_acquired"] = True
                timer = Timer(args.timeout, expire)
                timer.start()
                try:
                    module.stream(
                        stop, receive, width=args.width, height=args.height, fps=args.fps,
                        bitrate=_BITRATE, gop=args.fps, synthetic=True,
                    )
                finally:
                    timer.cancel()
                    timer.join()
    finally:
        if evidence.get("busy_acquired"):
            evidence["busy_released"] = release_status(lease)
        count = len(timestamps)
        span = timestamps[-1] - timestamps[0] if count > 1 else 0
        evidence.update(
            frames=count, reported_captured=last_captured, reported_encoded=last_encoded,
            bytes=written, idr_with_sps_pps=keyframes,
            output_fps=round((count - 1) / span, 2) if span else None,
            mean_encode_ms=round(1000 * encoded_seconds / count, 2) if count else None,
            target_fps=args.fps, minimum_fps=round(.95 * args.fps, 2),
            requested_bitrate_bps=_BITRATE,
            stream_bitrate_bps=round(written * 8 * args.fps / count) if count else None,
        )
    if timed_out.is_set():
        raise ProbeFailure("encoding exceeded the acquisition deadline")
    if not evidence.get("busy_released"):
        raise ProbeFailure("encoder busy marker remained after capture")
    if evidence["frames"] != args.frames:
        raise ProbeFailure("encoder ended before the requested sample count")
    if evidence["output_fps"] < evidence["minimum_fps"]:
        raise ProbeFailure("encoder throughput below the requested profile")


def run_media(program, arguments, timeout):
    if not program:
        raise ProbeFailure("required media tool unavailable")
    result = subprocess.run(
        [program, *map(str, arguments)], stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, check=False,
    )
    if result.returncode:
        raise ProbeFailure(f"media tool exit status {result.returncode}")
    return result.stdout


def copy_into_mp4(ffmpeg, elementary, container, args, frames, evidence):
    tone = f"sine=frequency=440:sample_rate=48000:duration={frames / args.fps:.6f}"
    run_media(ffmpeg, [
        "-nostdin", "-v", "error", "-y", "-f", "h264", "-framerate", args.fps,
        "-i", elementary, "-f", "lavfi", "-i", tone,
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
        "-movflags", "+faststart", container,
    ], args.timeout)
    evidence.update(video="stream_copy", audio="synthetic_aac", bytes=container.stat().st_size)


def ffprobe_tracks(ffprobe, container, timeout):
    result = json.loads(run_media(ffprobe, [
        "-v", "error", "-count_frames", "-show_entries",
        "stream=codec_type,codec_name,width,height,avg_frame_rate,nb_read_frames,start_time,duration,sample_rate",
        "-of", "json", container,
    ], timeout))
    return {stream["codec_type"]: stream for stream in result["streams"]}


def pyav_tracks(container, timeout):
    try:
        import av
    except ImportError:
        raise ProbeFailure("ffprobe and PyAV unavailable") from None

    with av.open(str(container), mode="r", timeout=timeout) as source:
        video = next(iter(source.streams.video), None)
        audio = next(iter(source.streams.audio), None)
        if video is None or audio is None:
            raise ProbeFailure("MP4 is missing its video or audio track")

        def track(stream):
            if stream.time_base is None or stream.start_time is None or stream.duration is None:
                raise ProbeFailure("MP4 track has incomplete timing")
            return {
                "codec_name": stream.codec_context.name,
                "start_time": stream.start_time * stream.time_base,
                "duration": stream.duration * stream.time_base,
            }

        video_track, audio_track = track(video), track(audio)
        video_track.update(
            width=video.codec_context.width, height=video.codec_context.height,
            avg_frame_rate=video.average_rate, nb_read_frames=sum(1 for _ in source.decode(video=0)),
        )
        audio_track["sample_rate"] = audio.codec_context.sample_rate
        return {"video": video_track, "audio": audio_track}


def check_mp4(ffprobe, container, args, frames, evidence):
    evidence["inspector"] = "ffprobe" if ffprobe else "pyav"
    streams = (ffprobe_tracks(ffprobe, container, args.timeout) if ffprobe
               else pyav_tracks(container, args.timeout))
    if not {"video", "audio"}.issubset(streams):
        raise ProbeFailure("MP4 is missing its video or audio track")
    video, audio = streams["video"], streams["audio"]
    evidence.update(
        video=video["codec_name"], audio=audio["codec_name"], width=video["width"],
        height=video["height"], video_frames=int(video["nb_read_frames"]),
        nominal_fps=round(float(Fraction(video["avg_frame_rate"])), 3),
        audio_sample_rate=int(audio["sample_rate"]),
        start_delta_ms=round(1000 * abs(float(video["start_time"]) - float(audio["start_time"])), 2),
        duration_delta_ms=round(1000 * abs(float(video["duration"]) - float(audio["duration"])), 2),
    )
    if (evidence["video"] != "h264" or evidence["audio"] != "aac"
            or (evidence["width"], evidence["height"]) != (args.width, args.height)
            or evidence["video_frames"] != frames
            or abs(evidence["nominal_fps"] - args.fps) > .1
            or evidence["audio_sample_rate"] != 48000
            or evidence["start_delta_ms"] > 100 or evidence["duration_delta_ms"] > 150):
        raise ProbeFailure("MP4 stream profile, frame count or alignment mismatch")


def software_decode(ffmpeg, container, frames, timeout, evidence):
    result = run_media(ffmpeg, [
        "-nostdin", "-v", "error", "-xerror", "-progress", "pipe:1", "-nostats",
        "-c:v", "h264", "-threads", 2, "-i", container,
        "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-",
    ], timeout)
    decoded = [int(line[6:].strip()) for line in result.splitlines() if line.startswith("frame=")]
    evidence["frames"] = decoded[-1] if decoded else 0
    if evidence["frames"] != frames or "progress=end" not in result:
        raise ProbeFailure("software decoder did not decode all muxed frames")


def make_decode_input(ffmpeg, path, args, frames):
    run_media(ffmpeg, [
        "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
        f"testsrc2=size={args.width}x{args.height}:rate={args.fps}",
        "-frames:v", frames, "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-threads", 2, "-pix_fmt", "yuv420p", "-f", "h264", path,
    ], args.timeout)


def hardware_decode(module, lease, ffmpeg, raw, container, fallback, args, frames, evidence):
    target = min(args.fps, args.frames, 30)
    path = raw
    if frames >= target:
        if container is None:
            evidence["input"] = "hardware_encoder_annex_b"
        else:
            path = container
            evidence["input"] = "hardware_encoder_mp4"
    else:
        evidence["input"] = "independent_synthetic_annex_b"
        path = fallback
        make_decode_input(ffmpeg, path, args, target)
    try:
        with lease:
            evidence["busy_acquired"] = True
            decoded = module.verify_synthetic_decode(path, max_frames=target, timeout=args.timeout)
    finally:
        if evidence.get("busy_acquired"):
            evidence["busy_released"] = release_status(lease)
    evidence.update(
        frames=decoded.frames, width=decoded.width, height=decoded.height,
        seconds=round(decoded.seconds, 3), target_frames=target,
    )
    if ((decoded.width, decoded.height) != (args.width, args.height)
            or decoded.frames != target or not evidence["busy_released"]):
        raise ProbeFailure("hardware decoder dimensions, frame count or cleanup mismatch")


def stage(report, name, action):
    evidence = report[name] = {}
    try:
        action(evidence)
    except ProbeFailure as error:
        evidence.update(status="failed", reason=str(error))
    except Exception as error:
        evidence.update(status="failed", reason=type(error).__name__)
        code = getattr(error, "code", None)
        if type(error).__name__ == "AVCWorkerError" and code in _WORKER_ERROR_CODES:
            evidence["reason"] = code
            kind = getattr(error, "kind", None)
            step = getattr(error, "step", None)
            line = getattr(error, "line", None)
            if kind in _ERROR_KINDS:
                evidence["worker_error_kind"] = kind
            if step in _ERROR_STEPS:
                evidence["worker_step"] = step
            if type(line) is int and 0 <= line <= 65535:
                evidence["worker_line"] = line
    else:
        evidence["status"] = "passed"
    return evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic", action="store_true", required=True)
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--frames", type=int, default=90)
    parser.add_argument("--timeout", type=float, default=24)
    args = parser.parse_args(argv)
    if (not 64 <= args.width <= 1920 or not 64 <= args.height <= 1080
            or args.width % 16 or args.height % 2 or not 1 <= args.fps <= 30
            or not 2 <= args.frames <= 900 or not 0 < args.timeout <= 60):
        parser.error("invalid dimensions, frame rate, frame count or timeout")

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from native.busy import BusyLease
    from native.video import avc_worker

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    stop = Event()
    interrupted = Event()

    def interrupt(*_):
        interrupted.set()
        stop.set()

    old_signals = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    report = {"input": "synthetic", "requested_width": args.width, "requested_height": args.height}
    try:
        with TemporaryDirectory(prefix="pineacam-avc-check-") as directory:
            root = Path(directory)
            raw, mp4 = root / "sample.h264", root / "sample.mp4"
            encoded = stage(report, "hardware_encode", lambda evidence: encode_sample(
                avc_worker, BusyLease(device="camera"), raw, args, stop, evidence,
            ))
            frames = encoded.get("frames", 0)
            verified_container = None
            if frames and not interrupted.is_set():
                mux = stage(report, "mp4_mux", lambda evidence: copy_into_mp4(
                    ffmpeg, raw, mp4, args, frames, evidence,
                ))
                if mux["status"] == "passed":
                    inspected = stage(report, "mp4_probe", lambda evidence: check_mp4(
                        ffprobe, mp4, args, frames, evidence,
                    ))
                    if inspected["status"] == "passed":
                        verified_container = mp4
                    stage(report, "software_decode", lambda evidence: software_decode(
                        ffmpeg, mp4, frames, args.timeout, evidence,
                    ))
            if not interrupted.is_set():
                stage(report, "hardware_decode", lambda evidence: hardware_decode(
                    avc_worker, BusyLease(device="camera"), ffmpeg, raw, verified_container,
                    root / "decode-input.h264", args, frames, evidence,
                ))
    finally:
        for sig, handler in old_signals.items():
            signal.signal(sig, handler)
    for field in ("mp4_mux", "mp4_probe", "software_decode", "hardware_decode"):
        report.setdefault(field, {"status": "unavailable", "reason": "prerequisite_not_completed"})
    print(json.dumps(report, sort_keys=True))
    return 0 if all(
        report[field]["status"] == "passed" for field in
        ("hardware_encode", "mp4_mux", "mp4_probe", "software_decode", "hardware_decode")
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
