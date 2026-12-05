import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def resource_path(relative_path: str) -> str:
    """Lokasi file BAWAAN program (font, ikon, config). Mode biasa, PyInstaller (_MEIPASS), atau Nuitka."""
    if hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS
    elif getattr(sys, "frozen", False) or "__compiled__" in globals():
        base = os.path.dirname(sys.executable)
    else:
        base = _ROOT
    return os.path.join(base, relative_path)
