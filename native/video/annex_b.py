"""Validate complete AVC pictures, returning only the small SPS and PPS copies."""

from ctypes import POINTER, c_char_p, c_size_t
import re

from native import load


_lib = load("annex_b")
AVAILABLE = _lib is not None and hasattr(_lib, "video_inspect_annex_b")
_Result = c_size_t * 5
if AVAILABLE:
    _lib.video_inspect_annex_b.argtypes = [c_char_p, c_size_t, POINTER(c_size_t)]
    _lib.video_inspect_annex_b.restype = c_char_p


def inspect_access_unit(data):
    if not AVAILABLE:
        return _inspect_python(data)
    if not isinstance(data, bytes):
        raise TypeError("expected encoded bytes")
    result = _Result()
    error = _lib.video_inspect_annex_b(data, len(data), result)
    if error:
        raise ValueError(error.decode("ascii"))
    idr, sps, sps_end, pps, pps_end = result
    return bool(idr), [data[sps:sps_end], data[pps:pps_end]] if sps_end else []


# Source-only desktop reference used for CAM_NATIVE=0 comparisons.
_NAL_START = re.compile(rb"\x00\x00(?:\x00)?\x01")


def _slice_header(data, start, end):
    # The first two Exp-Golomb fields are first_mb_in_slice and slice_type.
    prefix = data[start:min(end, start + 8)].replace(b"\x00\x00\x03", b"\x00\x00")
    bits = "".join(f"{byte:08b}" for byte in prefix)
    fields = []
    for _ in range(2):
        leading = bits.find("1")
        length = 2 * leading + 1
        if leading < 0 or length > len(bits):
            raise ValueError("truncated H.264 slice header")
        fields.append(int(bits[leading:length], 2) - 1)
        bits = bits[length:]
    return fields


def _inspect_python(data):
    starts = _NAL_START.finditer(data)
    current = next(starts, None)
    if current is None or data[:current.start()].strip(b"\x00"):
        raise ValueError("expected an Annex B access unit")

    picture = None
    headers = []
    while current is not None:
        following = next(starts, None)
        start = current.end()
        end = following.start() if following is not None else len(data)
        current = following
        if end - start < 2 or data[start] & 0x80:
            raise ValueError("invalid H.264 NAL unit")
        kind = data[start] & 31
        if kind in (7, 8):
            if picture is not None or kind != 7 + len(headers):
                raise ValueError("H.264 SPS and PPS must precede the picture in order")
            headers.append(data[start:end].rstrip(b"\x00"))
        elif kind in (1, 5):
            first_mb, slice_type = _slice_header(data, start + 1, end)
            if slice_type not in ((2, 7) if kind == 5 else (0, 2, 5, 7)):
                raise ValueError("expected H.264 I/P slices without frame reordering")
            if ((first_mb == 0) != (picture is None)
                    or picture is not None and picture != kind):
                raise ValueError("expected one H.264 picture per access unit")
            picture = kind
        elif kind in (6, 9):
            if picture is not None:
                raise ValueError("H.264 AUD and SEI must precede the picture")
        elif kind != 12:
            raise ValueError("unsupported H.264 NAL unit")

    if picture is None:
        raise ValueError("H.264 access unit has no picture")
    if (picture == 5 or headers) and len(headers) != 2:
        raise ValueError("H.264 access unit must carry both SPS and PPS")
    return picture == 5, headers
