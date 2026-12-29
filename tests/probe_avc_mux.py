"""Check MP4 stream copy from the board AVC encoder using synthetic input."""

import argparse
from fractions import Fraction
import json
from math import sin, tau
from pathlib import Path
import shutil
import signal
from struct import pack
import sys
from tempfile import TemporaryDirectory
from threading import Event, Timer

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from native.busy import BusyLease
from native.video import avc_worker, codec
from native.video.avc_mp4 import MAX_MP4_BYTES, mux_access_units
from tests.probe_avc import ProbeFailure, _START_CODE, check_access_unit, release_status, stage


WIDTH, HEIGHT = 1920, 1080
FPS, FRAMES = 30, 90
TIMEOUT = 24


def acquire_units(units, stop, evidence):
    lease = BusyLease(device="camera")
    total_bytes = keyframes = 0
    timed_out = Event()

    def expire():
        timed_out.set()
        stop.set()

    def receive(unit):
        nonlocal total_bytes, keyframes
        if stop.is_set():
            return
        keyframes += check_access_unit(unit)
        total_bytes += len(unit.data)
        if total_bytes > MAX_MP4_BYTES:
            raise ProbeFailure("synthetic AVC exceeds the MP4 byte limit")
        units.append(unit)
        if len(units) == FRAMES:
            stop.set()

    try:
        with lease:
            evidence["busy_acquired"] = True
            timer = Timer(TIMEOUT, expire)
            timer.start()
            try:
                avc_worker.stream(
                    stop, receive, width=WIDTH, height=HEIGHT, fps=FPS,
                    bitrate=4_000_000, gop=FPS, synthetic=True,
                )
            finally:
                timer.cancel()
                timer.join()
    finally:
        evidence.update(frames=len(units), idr_with_sps_pps=keyframes, bytes=total_bytes)
        if evidence.get("busy_acquired"):
            evidence["busy_released"] = release_status(lease)
    if timed_out.is_set():
        raise ProbeFailure("synthetic AVC acquisition timed out")
    if len(units) != FRAMES or not evidence.get("busy_released"):
        raise ProbeFailure("synthetic AVC frame count or busy cleanup did not pass")


def synthetic_audio(start, stop):
    encoder = codec.AudioEncoder()
    samples = pack("<320h", *(round(8000 * sin(tau * index / 32)) for index in range(320)))
    # Supply a few additional PCM blocks to drain the encoder's delay.
    for index in range(FRAMES * 50 // FPS + 12):
        if stop.is_set():
            return
        yield from encoder.encode(start + index * codec.PCM_DURATION, samples)


def slice_payloads(annex_b):
    return tuple(nal.rstrip(b"\0") for nal in _START_CODE.split(annex_b)
                 if nal and (nal[0] & 31) in (1, 5))


def inspect_mp4(av, output, units, evidence):
    video_duration = Fraction(FRAMES, FPS)
    audio_frames = FRAMES * codec.AUDIO_RATE // (FPS * 1024)
    audio_duration = Fraction(audio_frames * 1024, codec.AUDIO_RATE)
    with av.open(str(output), mode="r", timeout=TIMEOUT) as source:
        if len(source.streams.video) != 1 or len(source.streams.audio) != 1:
            raise ProbeFailure("expected one video track and one audio track")
        video, audio = source.streams.video[0], source.streams.audio[0]
        picture, sound = video.codec_context, audio.codec_context
        if (picture.name != "h264" or (picture.width, picture.height) != (WIDTH, HEIGHT)
                or video.average_rate != FPS or picture.has_b_frames
                or sound.name != "aac" or sound.sample_rate != codec.AUDIO_RATE or sound.channels != 1):
            raise ProbeFailure("MP4 video or audio format did not match")
        if (video.start_time != 0 or audio.start_time != 0
                or video.duration is None or audio.duration is None
                or video.duration * video.time_base != video_duration
                or audio.duration * audio.time_base != audio_duration):
            raise ProbeFailure("MP4 video or audio timeline did not match")
        decoded_video = decoded_audio_samples = 0
        for packet in source.demux(video, audio):
            for frame in packet.decode():
                if packet.stream.type == "video":
                    if frame.pts is None or frame.pts * frame.time_base != Fraction(decoded_video, FPS):
                        raise ProbeFailure("MP4 video frame timestamps did not follow 30 fps")
                    decoded_video += 1
                else:
                    decoded_audio_samples += frame.samples
        if decoded_video != FRAMES or decoded_audio_samples != audio_frames * 1024:
            raise ProbeFailure("MP4 decoded video or audio frame count did not match")

    with av.open(str(output), mode="r", timeout=TIMEOUT) as source:
        video = source.streams.video[0]
        converter = av.BitStreamFilterContext("h264_mp4toannexb", in_stream=video)

        def annex_b_packets():
            for packet in source.demux(video):
                if packet.size:
                    yield from converter.filter(packet)
            yield from converter.filter()

        for unit, packet in zip(units, annex_b_packets(), strict=True):
            if slice_payloads(unit.data) != slice_payloads(bytes(packet)):
                raise ProbeFailure("MP4 changed a hardware-encoded H.264 slice")

    evidence.update(
        video="h264", width=WIDTH, height=HEIGHT, fps=FPS, decoded_video_frames=decoded_video,
        audio="aac", audio_sample_rate=codec.AUDIO_RATE, audio_channels=1,
        decoded_audio_samples=decoded_audio_samples, start_delta_ms=0,
        video_duration_ms=round(1000 * float(video_duration), 3),
        audio_duration_ms=round(1000 * float(audio_duration), 3), video_slices_preserved=True,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic", action="store_true", required=True)
    parser.parse_args(argv)
    report = {"input": "synthetic"}
    try:
        import av
    except ImportError:
        report["status"] = "failed"
        report["reason"] = "pyav_unavailable"
        print(json.dumps(report, sort_keys=True))
        return 1
    if not (ffmpeg := shutil.which("ffmpeg")):
        report["status"] = "failed"
        report["reason"] = "ffmpeg_unavailable"
        print(json.dumps(report, sort_keys=True))
        return 1

    acquisition_stop = Event()
    interrupted = Event()

    def interrupt(*_):
        interrupted.set()
        acquisition_stop.set()

    handlers = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        units = []
        with TemporaryDirectory(prefix="pineacam-avc-mux-check-") as directory:
            output = Path(directory) / "synthetic.mp4"
            captured = stage(report, "hardware_encode", lambda evidence: acquire_units(
                units, acquisition_stop, evidence,
            ))
            if captured["status"] == "passed" and not interrupted.is_set():
                start = units[0].capture_at

                def mux(evidence):
                    mux_access_units(
                        units, synthetic_audio(start, interrupted), output, interrupted,
                        start_at=start, ffmpeg=ffmpeg,
                    )
                    evidence["bytes"] = output.stat().st_size

                packaged = stage(report, "mp4_mux", mux)
                if packaged["status"] == "passed" and not interrupted.is_set():
                    stage(report, "mp4_probe", lambda evidence: inspect_mp4(av, output, units, evidence))
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    for name in ("mp4_mux", "mp4_probe"):
        report.setdefault(name, {"status": "unavailable", "reason": "prerequisite_not_completed"})
    passed = report["mp4_probe"]["status"] == "passed" and not interrupted.is_set()
    report["status"] = "passed" if passed else "failed"
    print(json.dumps(report, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
