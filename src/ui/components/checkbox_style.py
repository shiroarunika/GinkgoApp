"""Gaya kotak centang halaman Settings: kotaknya TIDAK berubah warna saat dicentang, hanya
muncul tanda centang di dalamnya. Tanda centang digambar sekali ke file PNG kecil di folder
temp (QSS hanya bisa memakai gambar dari file)."""
import os
import tempfile

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from appearance import qcolor_text
from data import userdata as userdata

_SIZE = 32


def _parse_qcolor(color: str) -> QColor:
    qc = QColor(color)
    if qc.isValid():
        return qc
    try:
        return QColor(*qcolor_text(color))
    except Exception:
        return QColor(255, 255, 255)


def _check_png(color: str) -> str:
    folder = os.path.join(userdata.DATA_DIR, "cache")
    safe_color = "".join(ch for ch in color.lstrip("#") if ch.isalnum()) or "default"
    path = os.path.join(folder, f"check_{safe_color}.png")
    if os.path.isfile(path):
        return path
    try:
        os.makedirs(folder, exist_ok=True)
        img = QImage(_SIZE, _SIZE, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(_parse_qcolor(color), 3.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawPolyline([QPointF(7, 17), QPointF(13.5, 23.5), QPointF(25, 9)])
        p.end()
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".chk_", suffix=".png")
        os.close(fd)
        try:
            if not img.save(tmp, "PNG"):
                os.remove(tmp)
                return ""
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return path
    except Exception as _exc:
        userdata.log_ignored("_check_png", _exc)
        return ""


def checkbox_stylesheet(t) -> str:
    box = (f"width: 15px; height: 15px; border-radius: 4px; "
           f"background-color: {t.window.background}; border: 1px solid {t.text.muted};")
    png = _check_png(t.text.primary)
    escaped = png.replace(os.sep, "/").replace('"', '\\"') if png else ""
    checked = f'image: url("{escaped}");' if escaped else ""
    return f"""
        QCheckBox {{ spacing: 8px; }}
        QCheckBox::indicator {{ {box} }}
        QCheckBox::indicator:hover {{ border-color: {t.text.primary}; }}
        QCheckBox::indicator:checked {{ {box} {checked} }}
        QCheckBox::indicator:checked:hover {{ border-color: {t.text.primary}; }}
    """
