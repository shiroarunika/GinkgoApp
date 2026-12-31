import json
import os

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QGuiApplication
from core import vault as vault
from data import userdata as userdata

STATE_FILE = os.path.join(userdata.DATA_DIR, "window_state.json")
_MIN_W, _MIN_H = 400, 300


def load() -> dict:
    try:
        payload, legacy = vault.read_file(STATE_FILE, allow_plaintext=True, domain="state")
        data = json.loads(payload.decode("utf-8-sig"))
        if not isinstance(data, dict):
            return {}
        if legacy:
            try:
                vault.write_file(STATE_FILE, json.dumps(data).encode("utf-8"), domain="state")
            except Exception as _exc:
                userdata.log_ignored("window_state.migrate", _exc)
        return data
    except (OSError, ValueError, vault.VaultError):
        return {}


def save(window, sidebar_width: int | None):
    try:
        geo = window.normalGeometry() if (window.isMaximized() or window.isFullScreen()) else window.geometry()
        data = {"x": geo.x(), "y": geo.y(), "w": geo.width(), "h": geo.height(),
                "maximized": bool(window.isMaximized()),
                "sidebar": int(sidebar_width) if sidebar_width else None}
        vault.write_file(STATE_FILE, json.dumps(data).encode("utf-8"), domain="state")
    except Exception as _exc:
        userdata.log_ignored("save", _exc)


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def restore_geometry(window, default_w: int, default_h: int):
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
