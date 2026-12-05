"""Gaya kotak centang halaman Settings: kotaknya TIDAK berubah warna saat dicentang, hanya
muncul tanda centang di dalamnya. Tanda centang digambar sekali ke file PNG kecil di folder
temp (QSS hanya bisa memakai gambar dari file)."""
import os
import tempfile

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from data import userdata as userdata

_SIZE = 32


def _check_png(color: str) -> str:
    folder = os.path.join(tempfile.gettempdir(), "GinkgoApp")
    path = os.path.join(folder, f"check_{color.lstrip('#')}.png")
    if os.path.isfile(path):
        return path
    try:
        os.makedirs(folder, exist_ok=True)
        img = QImage(_SIZE, _SIZE, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color), 3.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawPolyline([QPointF(7, 17), QPointF(13.5, 23.5), QPointF(25, 9)])
        p.end()
        if not img.save(path, "PNG"):
            return ""
        return path
    except Exception as _exc:
        userdata.log_ignored("_check_png", _exc)
        return ""


def checkbox_stylesheet(t) -> str:
    box = (f"width: 15px; height: 15px; border-radius: 4px; "
           f"background-color: {t.window.background}; border: 1px solid {t.text.muted};")
    png = _check_png(t.text.primary)
    checked = f"image: url({png.replace(os.sep, '/')});" if png else ""
    return f"""
        QCheckBox {{ spacing: 8px; }}
        QCheckBox::indicator {{ {box} }}
        QCheckBox::indicator:hover {{ border-color: {t.text.primary}; }}
        QCheckBox::indicator:checked {{ {box} {checked} }}
        QCheckBox::indicator:checked:hover {{ border-color: {t.text.primary}; }}
    """
