"""Preserve the Pillow grayscale/bicubic reference exactly at the capture size."""
import ctypes

from native import load

_lib = load("thumbnail")
_kernel = getattr(_lib, "door_thumb_v1", None)
_difference = getattr(_lib, "door_thumb_sad_v1", None)
if _kernel is not None:
    _kernel.argtypes = (ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t)
    _kernel.restype = ctypes.c_int

if _difference is not None:
    _difference.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t)
    _difference.restype = ctypes.c_int

AVAILABLE = _kernel is not None and _difference is not None


def mean_difference(a, b):
    """Mean absolute pixel change between two 64x36 grayscale thumbnails."""
    if type(a) is not bytes or type(b) is not bytes or len(a) != 64 * 36 or len(b) != len(a):
        raise ValueError("expected two packed grayscale thumbnails")
    if _difference is None:
        return sum(abs(x - y) for x, y in zip(a, b)) / len(a)
    return _difference(a, b, len(a)) / len(a)


def _preview(rgb):
    if not isinstance(rgb, bytes) or len(rgb) not in (320 * 180 * 3, 320 * 240 * 3):
        raise ValueError("expected packed RGB888 preview or QVGA frame")
    if len(rgb) == 320 * 240 * 3:
        return rgb[320 * 30 * 3:320 * 210 * 3]
    return rgb


def reference(rgb):
    from PIL import Image

    rgb = _preview(rgb)
    return Image.frombytes("RGB", (320, 180), rgb).convert("L").resize((64, 36))


def thumbnail(rgb):
    from PIL import Image

    rgb = _preview(rgb)
    if _kernel is not None:
        out = ctypes.create_string_buffer(64 * 36)
        if _kernel(rgb, len(rgb), out, len(out)):
            return Image.frombytes("L", (64, 36), out.raw)
    return reference(rgb)
