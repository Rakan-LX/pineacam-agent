"""Offline media probe. Run python -m tests.probe_native_media [--panel | --ring] in a fresh process."""

import argparse
import base64
import json
from pathlib import Path
import random
import socket
from statistics import median
import struct
import sys
from tempfile import TemporaryDirectory
import time
import tracemalloc

from native.audio import pcm
from native.audio.delivery import DeliveryAudio
from native.audio.realtime import _attenuate
from native.video.avc_mp4 import _inspect_access_unit
from native.video.avc_worker import _read
from native.video.delivery_clip import DeliveryClip
from native.video.maix_avc import AccessUnit
from tools import omni, speech


def _rss_kib():
    if sys.platform == "linux":
        line = next(s for s in Path("/proc/self/status").read_text().splitlines()
                    if s.startswith("VmRSS:"))
        return int(line.split()[1])
    return None


def _cpu_ms(function, repeat=1):
    """Median process CPU time per call, excluding setup, sleeps and scheduling delays."""
    times = []
    for _ in range(7):
        start = time.process_time_ns()
        for _ in range(repeat):
            function()
        times.append((time.process_time_ns() - start) / (1_000_000 * repeat))
    return round(median(times), 4)


def _ipc(payload):
    """One already available worker packet, including socket send and receive."""
    reader, writer = socket.socketpair()
    with reader, writer:
        reader.settimeout(.5)
        writer.settimeout(.5)

        def transfer():
            writer.sendall(payload)
            return _read(reader, len(payload), time.monotonic() + 1)

        if transfer() != payload:
            raise RuntimeError("worker packet changed")
        elapsed = _cpu_ms(transfer, 100)
        tracemalloc.start()
        try:
            transfer()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        return elapsed, peak


def _snapshot_ms(group, block):
    """Measure selection only. Payloads are intentionally shared between GOPs."""
    clip, audio = DeliveryClip(), DeliveryAudio()
    for i in range(130 * 30):
        at = 100 + i / 30
        unit = AccessUnit(at, group[i % 30], i % 30 == 0, i + 1, i + 1, .004, at, 30, 30)
        if not clip.offer(unit):
            raise RuntimeError("synthetic video was not retained")
    for i in range(132 * 50):
        if not audio.offer(100 + i / 50, block):
            raise RuntimeError("synthetic audio was not retained")

    def select():
        clip.extract_range(105, 225, audio=audio).close()

    return _cpu_ms(select, 10)


def _ring():
    """Advance two synthetic capture streams through four full history rotations."""
    from concurrent.futures import ThreadPoolExecutor

    clip, audio = DeliveryClip(), DeliveryAudio()

    def video(begin, end):
        for n in range(begin * 30, end * 30):
            at = 100 + n / 30
            # Allocate independent payloads. Repeating one bytes object hides RSS growth.
            key = n % 30 == 0
            data = bytes([n % 241 + 1]) * (65_000 if key else 15_000)
            if not clip.offer(AccessUnit(at, data, key, n + 1, n + 1, .004, at, 30, 30)):
                raise RuntimeError("lost synthetic video frame")

    def microphone(begin, end):
        for n in range(begin * 50, end * 50):
            if not audio.offer(100 + n / 50, bytes([n % 239 + 1]) * 1920):
                raise RuntimeError("lost synthetic audio block")

    samples = []
    initial = _rss_kib()
    try:
        # Match the two long-lived capture threads. Alternating the video
        # producer between allocator arenas can retain an extra ring of pages.
        with ThreadPoolExecutor(1) as camera, ThreadPoolExecutor(1) as mic:
            for sec in (135, 270, 405, 540):
                pictures = camera.submit(video, sec - 135, sec)
                blocks = mic.submit(microphone, sec - 135, sec)
                pictures.result()
                blocks.result()
                last = 100 + sec - 1 / 30
                view = clip.extract_range(last - 120, last, audio=audio)
                try:
                    if view.duration_seconds() < 120 or len(view._audio) < 6000:
                        raise RuntimeError("incomplete snapshot")
                finally:
                    view.close()
                samples.append({"seconds": sec, "frames": clip._frames, "avc_bytes": clip._bytes,
                                "audio_blocks": len(audio._frames), "rss_kib": _rss_kib()})
    finally:
        started = time.perf_counter_ns()
        audio.close()
        clip.close()
    elapsed = (time.perf_counter_ns() - started) / 1e6
    if clip._frames or clip._bytes or audio._frames:
        raise RuntimeError("capture history survived close")
    print(json.dumps({"initial_kib": initial, "samples": samples, "closed_kib": _rss_kib(),
                      "close_ms": round(elapsed, 2)}, sort_keys=True))


def _panel():
    """One synthetic Linux SEQPACKET producer, no screen or live camera connection."""
    from PIL import Image
    from ui.board_preview import BoardPreview

    packet = bytearray(8) + random.Random(853).randbytes(640 * 360 * 3 // 2)
    with TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
        path = Path(tmp) / "panel.sock"
        peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
        peer.settimeout(2)
        preview = BoardPreview(path, output_size=(528, 297))
        times = []
        rss = _rss_kib()
        started = time.perf_counter_ns()
        try:
            preview.open()
            peer.connect(str(path))
            for index in range(65):
                struct.pack_into("=d", packet, 0, time.monotonic())
                peer.sendall(packet)
                begin = time.process_time_ns()
                frame = preview.latest()
                elapsed = (time.process_time_ns() - begin) / 1e6
                if not isinstance(frame, Image.Image) or frame.size != (528, 297):
                    raise RuntimeError("missing synthetic panel frame")
                if index == 0:
                    first_ms = (time.perf_counter_ns() - started) / 1e6
                if index >= 5:
                    times.append(elapsed)
            print(json.dumps({
                "first_frame_ms": round(first_ms, 2), "rss_delta_kib": _rss_kib() - rss,
                "cpu_median_ms": round(median(times), 4), "cpu_p95_ms": round(sorted(times)[56], 4),
                "python_opencv": "cv2" in sys.modules,
            }, sort_keys=True))
        finally:
            preview.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--panel", action="store_true", help="measure Linux preview conversion")
    mode.add_argument("--ring", action="store_true", help="measure rolling history, allow 150 MiB free")
    args = parser.parse_args()
    if args.ring:
        _ring()
        return
    if args.panel:
        _panel()
        return
    # Deterministic microphone and model payloads. No device, network or file input.
    mic = random.Random(42).randbytes(48_000 * 2)
    block = mic[:1920]
    model = base64.b64encode(struct.pack("<4f", -1, -.3, .5, 1) * 1500).decode("ascii")
    rss = _rss_kib()
    start = time.perf_counter_ns()
    mono = pcm.speech_copy(mic)
    omni._audio_input(mono)
    omni._audio_output(model, 24_000, 24_000)
    _attenuate(block)
    cold_ms = round((time.perf_counter_ns() - start) / 1e6, 2)
    warm = _rss_kib()

    # Only the Annex B prefixes and slice headers are meaningful here. A 30-frame
    # group is 500 kB, equivalent to 4 Mbps. This is not a playback test.
    marker = b"\0\0\0\1"
    idr = marker + b"\x67\x64" + marker + b"\x68\xab" + marker + b"\x65\xb8"
    p = marker + b"\x41\xe0"
    body = random.Random(43).randbytes(65_000).replace(b"\0\0", b"\0\x03")
    group = [idr + body[:65_000 - len(idr)]] + [p + body[:15_000 - len(p)]] * 29

    def inspect():
        for frame in group:
            _inspect_access_unit(frame)

    ipc_ms, ipc_peak = _ipc(group[1])
    print(json.dumps({
        "native_audio": pcm.AVAILABLE, "numpy_loaded": "numpy" in sys.modules,
        "first_audio_ms": cold_ms, "audio_rss_delta_kib": warm - rss if rss else None,
        "ipc_15kb_python_peak_bytes": ipc_peak,
        "cpu_ms": {
            "gain_20ms": _cpu_ms(lambda: _attenuate(block), 100),
            "mic_1s": _cpu_ms(lambda: pcm.speech_copy(mic), 10),
            "uplink_1s": _cpu_ms(lambda: omni._audio_input(mono), 10),
            "downlink_250ms": _cpu_ms(lambda: omni._audio_output(model, 24_000, 24_000), 10),
            "asr_1s": _cpu_ms(lambda: speech._model_audio(mono)),
            "prompt_1s": _cpu_ms(lambda: speech._prompt_level(mic)),
            "annex_b_30_frames": _cpu_ms(inspect, 10),
            "ipc_15kb": ipc_ms,
            "snapshot_120s": _snapshot_ms(group, block),
        },
    }, sort_keys=True))


if __name__ == "__main__":
    main()
