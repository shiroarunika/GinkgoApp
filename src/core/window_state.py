"""Ingat ukuran + posisi jendela dan lebar panel samping di folder temp
(%TEMP%\\GinkgoApp\\window_state.json). Hanya kenyamanan: kalau file hilang/rusak atau
posisinya sudah di luar layar, jendela memakai ukuran bawaan."""
import json
import os
import tempfile

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QGuiApplication
from data import userdata as userdata

STATE_FILE = os.path.join(tempfile.gettempdir(), "GinkgoApp", "window_state.json")
_MIN_W, _MIN_H = 400, 300


def load() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(window, sidebar_width: int | None):
    try:
        geo = window.normalGeometry() if (window.isMaximized() or window.isFullScreen()) else window.geometry()
        data = {"x": geo.x(), "y": geo.y(), "w": geo.width(), "h": geo.height(),
                "maximized": bool(window.isMaximized()),
                "sidebar": int(sidebar_width) if sidebar_width else None}
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, STATE_FILE)
    except Exception as _exc:
        userdata.log_ignored("save", _exc)


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def restore_geometry(window, default_w: int, default_h: int):
    """Terapkan ukuran/posisi tersimpan bila masih wajar. Return state (dict) yang dipakai."""
    st = load()
    w, h, x, y = (_int(st.get(k)) for k in ("w", "h", "x", "y"))
    window.resize(default_w, default_h)
    if w is None or h is None or w < _MIN_W or h < _MIN_H:
        return st
    screens = [s.availableGeometry() for s in QGuiApplication.screens()]
    if not screens:
        return st
    if x is not None and y is not None:
        rect = QRect(x, y, w, h)
        # Harus cukup terlihat di salah satu layar (mis. monitor kedua sudah dicabut -> abaikan posisi)
        visible = any((rect.intersected(s).width() >= 100 and rect.intersected(s).height() >= 60) for s in screens)
        if visible:
            window.setGeometry(rect)
        else:
            window.resize(min(w, screens[0].width()), min(h, screens[0].height()))
    else:
        window.resize(w, h)
    if st.get("maximized"):
        window.setWindowState(window.windowState() | Qt.WindowState.WindowMaximized)
    return st
