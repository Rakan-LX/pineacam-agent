"""Optional libjpeg with matching Pillow input and quality."""

import ctypes

from native import load


_kernel = getattr(load("jpeg"), "pineacam_encode_rgb", None)
if _kernel is not None:
    _kernel.argtypes = (
        ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_size_t,
    )
    _kernel.restype = ctypes.c_size_t

AVAILABLE = _kernel is not None


def encode_native(rgb, width, height, quality=80):
    if not _kernel:
        return None
    capacity = len(rgb) + 4096
    output = ctypes.create_string_buffer(capacity)
    written = _kernel(rgb, len(rgb), width, height, quality, output, capacity)
    return output[:written] if 0 < written <= capacity else None


def encode(rgb, width, height, quality=80):
    """Encode a bounded packed RGB888 frame as JPEG."""
    if (type(width) is not int or type(height) is not int
            or not 1 <= width <= 1280 or not 1 <= height <= 720
            or not isinstance(rgb, bytes) or len(rgb) != width * height * 3
            or type(quality) is not int or not 1 <= quality <= 100):
        raise ValueError("invalid RGB888 dimensions, pixels or JPEG quality")
    jpeg = encode_native(rgb, width, height, quality)
    if jpeg is not None:
        return jpeg

    from io import BytesIO
    from PIL import Image

    with Image.frombytes("RGB", (width, height), rgb) as image, BytesIO() as output:
        image.save(output, format="JPEG", quality=quality)
        return output.getvalue()
