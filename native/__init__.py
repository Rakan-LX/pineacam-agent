"""Optional board-local C++ kernels. The application never compiles at startup."""
import ctypes
import os
from pathlib import Path
import sys


def load(name):
    """Resolve a sibling library only. CAM_NATIVE=0 selects the reference path."""
    if os.environ.get("CAM_NATIVE") == "0":
        return None
    if not name.isascii() or not name.isidentifier():
        raise ValueError("invalid kernel name")
    suffix = ".dll" if os.name == "nt" else ".so"
    path = Path(__file__).resolve().with_name("libdoor_" + name + suffix)
    try:
        return ctypes.CDLL(str(path))
    except OSError:
        return None


def trim_free_pages():
    """Let glibc return idle heap pages after a large board buffer is retired."""
    if sys.platform != "linux" or os.environ.get("CAM_NATIVE") == "0":
        return
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except (AttributeError, OSError):
        return  # The process allocator does not expose glibc's optional API.
    trim.argtypes = (ctypes.c_size_t,)
    trim.restype = ctypes.c_int
    trim(0)
