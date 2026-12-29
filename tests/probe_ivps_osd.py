"""Opt-in board check of both H.264 tiles and clean JPEGs. No media leaves RAM."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys
from threading import Event, Timer
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from native.busy import BusyLease, BUSY_PATH
from native.video import avc_worker
from native.video.maix_avc import AVCWorkerError, JpegFrame


# Read the fixed 5 x 7 cells from decoded video, independently of the C++ renderer.
_LETTERS = {
    (14, 17, 17, 17, 17, 17, 14): "0", (4, 12, 4, 4, 4, 4, 14): "1",
    (14, 17, 1, 2, 4, 8, 31): "2", (30, 1, 1, 14, 1, 1, 30): "3",
    (2, 6, 10, 18, 31, 2, 2): "4", (31, 16, 16, 30, 1, 1, 30): "5",
    (14, 16, 16, 30, 17, 17, 14): "6", (31, 1, 2, 4, 8, 8, 8): "7",
    (14, 17, 17, 14, 17, 17, 14): "8", (14, 17, 17, 15, 1, 1, 14): "9",
    (0, 0, 0, 14, 0, 0, 0): "-", (0, 4, 4, 0, 4, 4, 0): ":",
    (0, 0, 0, 0, 0, 4, 4): ".", (31, 16, 16, 30, 16, 16, 16): "F",
    (30, 17, 17, 30, 16, 16, 16): "P", (15, 16, 16, 14, 1, 1, 30): "S",
    (0, 0, 0, 0, 0, 0, 0): " ",
}


def _read(tile, length):
    start = (tile.shape[1] - 24 * length + 4) // 2
    result = ""
    for index in range(length):
        x = start + index * 24
        cells = tile[10:38, x:x + 20].reshape(7, 4, 5, 4).mean(axis=(1, 3)) > 125
        result += _LETTERS.get(tuple(cells @ [16, 8, 4, 2, 1]), "?")
    return result


def _jpeg_matches(jpeg, x, width, template):
    # Test the bright strokes against their dark surrounds after 3:1 scaling.
    # Include partially covered boundary pixels in neither sample set.
    import numpy as np
    lo, hi = (x + 2) // 3, (x + width) // 3
    region = jpeg[8:24, lo:hi].astype(np.float32)
    offset = lo * 3 - x
    mask = template[:, offset:offset + 3 * (hi - lo)] > 125
    coverage = mask.reshape(16, 3, hi - lo, 3).mean(axis=(1, 3))
    bright = region[coverage > .8]
    dark = region[coverage == 0]
    return bool(bright.size and dark.size and bright.mean() - dark.mean() > 75)


def _collect():
    stop = Event()
    keyframes, secondary = [], []

    def accept(unit):
        if unit.keyframe:
            keyframes.append((time.time(), unit.data))
        if len(keyframes) >= 5 or unit.encoded >= 170:
            stop.set()

    timeout = Timer(10., stop.set)
    with BusyLease(device="camera"):
        timeout.start()
        try:
            avc_worker.stream(stop, accept, jpeg_callback=secondary.append, prefetch=True)
        finally:
            timeout.cancel()
            timeout.join()
    return keyframes, secondary


def probe():
    import av
    import cv2
    import numpy as np
    cv2.setNumThreads(1)
    keyframes, secondary = _collect()
    stamps, rates, templates = set(), [], []
    for received, packet in keyframes:
        decoder = av.CodecContext.create("h264", "r")
        decoder.thread_count = 1
        frames = decoder.decode(av.Packet(packet)) + decoder.decode(None)
        if len(frames) != 1 or (frames[0].width, frames[0].height) != (1920, 1080):
            continue
        image = frames[0].to_ndarray(format="gray")
        left, right = image[24:72, 24:504], image[24:72, 1672:1896]
        clock = _read(left, 19)
        rate = _read(right, 8)
        try:
            stamp = datetime.strptime(clock, "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            continue
        if abs(received - stamp) > 2.5:
            continue
        stamps.add(stamp)
        if re.fullmatch(r"\d\d\.\d FPS", rate):
            rates.append(float(rate[:4]))
            templates.append((left.copy(), right.copy()))

    checked = matches = 0
    for frame in secondary:
        if not isinstance(frame, JpegFrame):
            continue
        image = cv2.imdecode(np.frombuffer(frame.data, np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None or image.shape != (360, 640):
            continue
        if templates:
            checked += 1
            if any(_jpeg_matches(image, 24, 480, left) or _jpeg_matches(image, 1672, 224, right)
                   for left, right in templates):
                matches += 1
    passed = (len(stamps) >= 3 and len(rates) >= 2 and all(27 <= rate <= 33 for rate in rates)
              and checked >= 3 and matches == 0 and not BUSY_PATH.exists())
    return dict(status="passed" if passed else "failed", keyframes=len(keyframes),
                clock_seconds_read=len(stamps), fps_read=rates, jpeg_frames=len(secondary),
                jpeg_checked=checked, jpeg_overlay_matches=matches, busy_released=not BUSY_PATH.exists())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera-avc-jpeg", action="store_true", required=True)
    parser.parse_args()
    try:
        result = probe()
    except AVCWorkerError as error:
        result = dict(status="failed", code=error.code, stage=error.step, line=error.line)
    print(json.dumps(result, sort_keys=True))
    sys.exit(0 if result["status"] == "passed" else 1)
