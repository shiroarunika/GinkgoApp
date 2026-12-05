"""Ikon dari folder supportfile yang menyesuaikan diri ke ukuran dan resolusi layar.

Cukup TIMPA file ikon di supportfile/ (png/webp/jpg/svg, resolusi bebas, boleh 16 px atau 512 px).
Tiap ikon digambar ulang ke ukuran yang dibutuhkan (dikali skala layar/HiDPI) dengan
penghalusan, lalu disimpan di cache; cache otomatis diperbarui kalau file ikonnya berganti.

    icons.icon("chat", 18, tint=theme.text.primary)   -> QIcon (untuk QPushButton.setIcon)
    icons.pixmap("Sent", 12)                       -> QPixmap
    icons.html_img("link", 12, tint="#4da3ff")     -> '<img ...>' untuk teks kaya (QLabel)

Nama tanpa ekstensi. Bila file tidak ada, fungsi mengembalikan None / "" dan pemanggil memakai
teks/emoji cadangan. tint=None berarti warna asli ikon dipertahankan.
"""
import base64
import os

from PySide6.QtCore import QBuffer, QIODevice, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QImage, QPainter, QPixmap

from data import userdata
from appearance import resource_path

_EXTENSIONS = (".png", ".webp", ".jpg", ".jpeg", ".svg")
_ASSET_DIRS = (
    os.path.join("assets", "icons"),
    os.path.join("assets", "images"),
    "supportfile",
)
_pixmap_cache = {}
_html_cache = {}


def icon_path(name: str):
    for folder in _ASSET_DIRS:
        for ext in _EXTENSIONS:
            for variant in (name, name.lower()):
                path = resource_path(os.path.join(folder, variant + ext))
                if os.path.isfile(path):
                    return path
    return None


def _dpr() -> float:
    screen = QGuiApplication.primaryScreen()
    return max(1.0, screen.devicePixelRatio()) if screen else 1.0


def _file_stamp(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _render(path: str, phys: int, tint) -> QImage:
    """Gambar ikon ke kanvas persegi phys x phys (transparan), dijaga proporsinya, halus."""
    if path.lower().endswith(".svg"):
        source = QIcon(path).pixmap(QSize(phys, phys)).toImage()
    else:
        source = QImage(path)
    canvas = QImage(phys, phys, QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(Qt.GlobalColor.transparent)
    if source.isNull():
        return canvas
    scale = min(phys / source.width(), phys / source.height())
    w, h = source.width() * scale, source.height() * scale
    p = QPainter(canvas)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.drawImage(QRectF((phys - w) / 2, (phys - h) / 2, w, h), source)
    if tint:
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        p.fillRect(canvas.rect(), QColor(tint))
    p.end()
    return canvas


def pixmap(name: str, size: int, tint=None):
    """QPixmap ikon `name` seukuran `size` piksel logis (dikali skala layar). None kalau tidak ada."""
    path = icon_path(name)
    if path is None:
        return None
    dpr = _dpr()
    key = (path, size, tint, dpr, _file_stamp(path))
    cached = _pixmap_cache.get(key)
    if cached is None:
        image = _render(path, max(1, round(size * dpr)), tint)
        cached = QPixmap.fromImage(image)
        cached.setDevicePixelRatio(dpr)
        _pixmap_cache[key] = cached
    return cached


def icon(name: str, size: int, tint=None):
    """QIcon dari ikon `name`, atau None kalau filenya tidak ada."""
    pm = pixmap(name, size, tint)
    return QIcon(pm) if pm is not None else None


def html_img(name: str, size: int, tint=None) -> str:
    """Tag <img> untuk teks kaya Qt. Gambar disematkan sebagai data URI (base64) pada resolusi fisik
    layar lalu ditampilkan `size` x `size`. Hanya disimpan di memori: tidak ada file di disk."""
    path = icon_path(name)
    if path is None:
        return ""
    dpr = _dpr()
    key = (path, size, tint, dpr, _file_stamp(path))
    cached = _html_cache.get(key)
    if cached is not None:
        return cached
    tag = ""
    try:
        phys = max(1, round(size * dpr))
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        if not _render(path, phys, tint).save(buf, "PNG"):
            raise OSError("PNG encode failed")
        b64 = base64.b64encode(bytes(buf.data())).decode("ascii")
        tag = f'<img src="data:image/png;base64,{b64}" width="{size}" height="{size}">'
    except Exception as e:
        userdata.log(f"[WARN] Icon {name!r} could not be created for rich text: {type(e).__name__}: {e}")
    _html_cache[key] = tag
    return tag
