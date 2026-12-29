"""Optional board-local C++ kernels. The application never compiles at startup."""
import ctypes
import os
from pathlib import Path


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
