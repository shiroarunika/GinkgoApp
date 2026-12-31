import os

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QImageReader, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from appearance import qfont, theme
from config import reader as configreader
from core import vault_media as vault_media
from utils import icons

from .helpers import format_size, is_image_file


def make_thumb(path: str, size: int, dpr: float = 1.0) -> QPixmap:
    px = max(1, round(size * dpr))
    with vault_media.qimage_reader(path) as reader:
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


def _file_subtitle(path: str) -> str:
    if os.path.isdir(path):
        try:
            count = 0
            with os.scandir(path) as it:
                for _ in it:
                    count += 1
                    if count > 99:
                        return "Folder · 99+ items"
            return f"Folder · {count} {'item' if count == 1 else 'items'}"
        except OSError:
            return "Folder"
    try:
        return format_size(vault_media.logical_size(path))
    except OSError:
        return "File"


class _FileTile(QFrame):
    removed = Signal(str)
    WIDTH = 176

    def __init__(self, path: str, height: int, parent=None):
        super().__init__(parent)
        self.path = path
        self.setObjectName("attachFileTile")
        self.setFixedSize(self.WIDTH, height)
        name = os.path.basename(path.rstrip("\\/")) or path
        sub = _file_subtitle(path)
        self.setToolTip(f"{name}\n{sub}")
        self.setStyleSheet(
            f"QFrame#attachFileTile {{ background-color: {theme.composer.button_background};"
            " border-radius: 10px; border: none; }"
        )

        row = QHBoxLayout(self)
        row.setContentsMargins(10, 8, 26, 8)
        row.setSpacing(8)

        icon_lbl = QLabel()
        icon_lbl.setFixedSize(26, 26)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setStyleSheet("background: transparent;")
        is_dir = os.path.isdir(path)
        pm = icons.pixmap("folder" if is_dir else "send_document", 22, tint=theme.text.primary)
        if pm is not None:
            icon_lbl.setPixmap(pm)
        else:
            icon_lbl.setText("📁" if is_dir else "📄")
            icon_lbl.setFont(qfont("Regular", 13))
        row.addWidget(icon_lbl)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        name_font = qfont("SemiBold", 8.5)
        elided = QFontMetrics(name_font).elidedText(name, Qt.TextElideMode.ElideMiddle, 108)
        name_lbl = QLabel(elided)
        name_lbl.setTextFormat(Qt.TextFormat.PlainText)
        name_lbl.setFont(name_font)
        name_lbl.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        text_col.addWidget(name_lbl)

        sub_lbl = QLabel(sub)
        sub_lbl.setTextFormat(Qt.TextFormat.PlainText)
        sub_lbl.setFont(qfont("Regular", 7.5))
        sub_lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        text_col.addWidget(sub_lbl)

        row.addLayout(text_col, stretch=1)

        btn = QPushButton("\u2715", self)
        btn.setFixedSize(20, 20)
        btn.move(self.WIDTH - 23, 3)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip("Remove")
        btn.setStyleSheet(
            "QPushButton { background-color: rgba(0, 0, 0, 150); color: white; border: none;"
            " border-radius: 10px; font-size: 10px; padding: 0; }"
            f"QPushButton:hover {{ background-color: {theme.status.failed}; }}"
        )
        btn.clicked.connect(lambda: self.removed.emit(self.path))


class _HScroll(QScrollArea):

    def wheelEvent(self, event):
        bar = self.horizontalScrollBar()
        if bar.maximum() > 0:
            delta = event.angleDelta().y() or event.angleDelta().x()
            bar.setValue(bar.value() - delta)
            event.accept()
        else:
            event.ignore()


class AttachmentStrip(QWidget):
    removed = Signal(str)

    TILE = 64
    FULL_HEIGHT = 88

    def __init__(self, parent=None):
        super().__init__(parent)
        self._paths = []
        self._open = False
        self._cache = {}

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
        if not animate or configreader.remove_animations:
            self.setMaximumHeight(target)
            self.setVisible(want_open)
            return
        if want_open:
            self.show()
        self._anim.setStartValue(self.maximumHeight())
        self._anim.setEndValue(target)
        self._anim.start()

    def _rebuild(self):
        while self._row.count() > 1:
            item = self._row.takeAt(0)
            if item.widget() is not None:
                item.widget().setParent(None)
                item.widget().deleteLater()
        dpr = self.devicePixelRatioF()
        keep = set()
        for path in self._paths:
            if os.path.isfile(path) and is_image_file(path):
                key = (path, dpr)
                keep.add(key)
                if key not in self._cache:
                    self._cache[key] = make_thumb(path, self.TILE, dpr)
                tile = _Tile(path, self._cache[key], self.TILE)
            else:
                tile = _FileTile(path, self.TILE)
            tile.removed.connect(self.removed)
            self._row.insertWidget(self._row.count() - 1, tile)
        for key in [k for k in self._cache if k not in keep]:
            del self._cache[key]

    def _on_anim_finished(self):
        if not self._open:
            self.hide()
