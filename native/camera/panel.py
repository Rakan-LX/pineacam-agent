"""Bind a fixed 640x360 NV21 receive buffer to the screen's RGB conversion."""

from ctypes import c_int, c_size_t, c_ubyte, c_void_p

from native import load


SIZE = (640, 360)
NV21_BYTES = 640 * 360 * 3 // 2
_convert = getattr(load("panel"), "door_panel_rgb_v1", None)
AVAILABLE = _convert is not None
if AVAILABLE:
    _convert.argtypes = (c_void_p, c_size_t, c_int, c_int, c_void_p, c_size_t)
    _convert.restype = c_int


def converter(pixels, output_size=None):
    """Return a reader for one reusable input buffer. Each returned image owns its pixels."""
    from PIL import Image

    if len(pixels) != NV21_BYTES:
        raise ValueError("invalid panel frame length")
    size = SIZE if output_size is None else tuple(output_size)
    if len(size) != 2 or any(type(n) is not int or n <= 0 for n in size):
        raise ValueError("invalid panel image size")
    if not AVAILABLE or size[0] > SIZE[0] or size[1] > SIZE[1]:
        import cv2
        import numpy as np

        cv2.setNumThreads(1)
        array = np.frombuffer(pixels, dtype=np.uint8).reshape(540, 640)

        def reference():
            rgb = cv2.cvtColor(array, cv2.COLOR_YUV2RGB_NV21)
            if size != SIZE:
                rgb = cv2.resize(rgb, size, interpolation=cv2.INTER_LINEAR)
            return Image.fromarray(rgb)

        return reference

    source = (c_ubyte * NV21_BYTES).from_buffer(pixels)
    length = size[0] * size[1] * 3
    buffer = (c_ubyte * length)()
    rgb = memoryview(buffer).cast("B")

    def read():
        if not _convert(source, len(source), *size, buffer, len(buffer)):
            return None
        return Image.frombytes("RGB", size, rgb)

    return read
