"""Pratinjau lampiran gambar: strip thumbnail kecil di atas bar input (sebelum dikirim)."""
import os

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, Qt, Signal
from PySide6.QtGui import QColor, QImageReader, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from appearance import theme


def make_thumb(path: str, size: int, dpr: float = 1.0) -> QPixmap:
    """Thumbnail persegi (dipotong di tengah, sudut membulat). Gambar didekode langsung pada
    ukuran kecil, jadi tangkapan layar besar pun tidak berat. File tak terbaca -> kotak abu-abu."""
    px = max(1, round(size * dpr))
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    src = reader.size()
    if src.isValid() and src.width() > 0 and src.height() > 0:
        reader.setScaledSize(src.scaled(px, px, Qt.AspectRatioMode.KeepAspectRatioByExpanding))
    image = reader.read()

    out = QPixmap(px, px)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
    clip = QPainterPath()
    clip.addRoundedRect(0, 0, px, px, 10 * dpr, 10 * dpr)
    painter.setClipPath(clip)
    if image.isNull():
        painter.fillRect(out.rect(), QColor(128, 128, 128, 70))
    else:
        pm = QPixmap.fromImage(image)
        painter.drawPixmap((px - pm.width()) // 2, (px - pm.height()) // 2, pm)
    painter.end()
    out.setDevicePixelRatio(dpr)
    return out


class _Tile(QWidget):
    """Satu thumbnail dengan tombol hapus kecil di pojok kanan atas."""
    removed = Signal(str)

    def __init__(self, path: str, pixmap: QPixmap, size: int, parent=None):
        super().__init__(parent)
        self.path = path
        self.setFixedSize(size, size)
        self.setToolTip(os.path.basename(path))
        label = QLabel(self)
        label.setPixmap(pixmap)
        label.setGeometry(0, 0, size, size)
        label.setStyleSheet("background: transparent;")
        btn = QPushButton("\u2715", self)
        btn.setFixedSize(20, 20)
        btn.move(size - 23, 3)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip("Remove")
        btn.setStyleSheet(
            "QPushButton { background-color: rgba(0, 0, 0, 150); color: white; border: none;"
            " border-radius: 10px; font-size: 10px; padding: 0; }"
            f"QPushButton:hover {{ background-color: {theme.status.failed}; }}")
        btn.clicked.connect(lambda: self.removed.emit(self.path))


class _HScroll(QScrollArea):
    """Scroll horizontal tanpa scrollbar; roda mouse menggulirkan ke samping."""

    def wheelEvent(self, event):
        bar = self.horizontalScrollBar()
        if bar.maximum() > 0:
            delta = event.angleDelta().y() or event.angleDelta().x()
            bar.setValue(bar.value() - delta)
            event.accept()
        else:
            event.ignore()


class AttachmentStrip(QWidget):
    """Strip thumbnail yang naik di atas bar input saat ada gambar yang menunggu dikirim, dan
    turun lagi (tersembunyi) saat kosong. Teks di kotak ketik menjadi caption-nya."""
    removed = Signal(str)          # path gambar yang dihapus dari pratinjau

    TILE = 64
    FULL_HEIGHT = 88               # 8 (jarak atas) + kartu 80 (tile 64 + padding 8 + 8)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._paths = []
        self._open = False
        self._cache = {}           # (path, dpr) -> QPixmap

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 8, 16, 0)
        outer.setSpacing(0)
        card = QFrame()
        card.setObjectName("attachCard")
        card.setStyleSheet(f"QFrame#attachCard {{ background-color: {theme.composer.bar_background};"
                           " border-radius: 18px; }")
        card_lay = QVBoxLayout(card)
        card_lay.setContentsMargins(10, 8, 10, 8)

        self._scroll = _HScroll()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(self.TILE)
        self._scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._scroll.viewport().setStyleSheet("background: transparent;")
        host = QWidget()
        host.setStyleSheet("background: transparent;")
        self._row = QHBoxLayout(host)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(8)
        self._row.addStretch(1)
        self._scroll.setWidget(host)
        card_lay.addWidget(self._scroll)
        outer.addWidget(card)

        self._anim = QPropertyAnimation(self, b"maximumHeight", self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.finished.connect(self._on_anim_finished)
        self.setMaximumHeight(0)
        self.hide()

    def paths(self) -> list:
        return list(self._paths)

    def is_open(self) -> bool:
        return self._open

    def set_paths(self, paths, animate: bool = True):
        paths = list(paths)
        if paths == self._paths and bool(paths) == self._open:
            return
        self._paths = paths
        self._rebuild()
        want_open = bool(paths)
        if want_open == self._open:
            return
        self._open = want_open
        self._anim.stop()
        target = self.FULL_HEIGHT if want_open else 0
        if not animate:
            self.setMaximumHeight(target)
            self.setVisible(want_open)
            return
        if want_open:
            self.show()
        self._anim.setStartValue(self.maximumHeight())
        self._anim.setEndValue(target)
        self._anim.start()

    def _rebuild(self):
        while self._row.count() > 1:                       # sisakan stretch di akhir
            item = self._row.takeAt(0)
            if item.widget() is not None:
                item.widget().setParent(None)
                item.widget().deleteLater()
        dpr = self.devicePixelRatioF()
        keep = set()
        for path in self._paths:
            key = (path, dpr)
            keep.add(key)
            if key not in self._cache:
                self._cache[key] = make_thumb(path, self.TILE, dpr)
            tile = _Tile(path, self._cache[key], self.TILE)
            tile.removed.connect(self.removed)
            self._row.insertWidget(self._row.count() - 1, tile)
        for key in [k for k in self._cache if k not in keep]:
            del self._cache[key]

    def _on_anim_finished(self):
        if not self._open:
            self.hide()
