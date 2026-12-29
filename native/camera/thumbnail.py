"""Preserve the Pillow grayscale/bicubic reference exactly at the capture size."""
import ctypes

from native import load

_kernel = getattr(load("thumbnail"), "door_thumb_v1", None)
if _kernel is not None:
    _kernel.argtypes = (ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t)
    _kernel.restype = ctypes.c_int

AVAILABLE = _kernel is not None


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
