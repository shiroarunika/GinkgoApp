"""Galeri media & file tervirtualisasi untuk kartu profil kontak (PeerProfileDialog).

Hanya baris yang terlihat di viewport + 1 baris di atas dan + 1 baris di bawah yang dirender.
Semua gambar dan video memakai thumbnail sementara/ter-cache (bukan gambar resolusi penuh) yang
dimuat secara asinkron di thread latar agar scroll tetap mulus.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import math
import os
import threading

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap,
)
from PySide6.QtWidgets import QFrame, QLabel, QScrollArea, QVBoxLayout, QWidget

from appearance import qcolor_text, qfont, scrollbar_stylesheet, theme
from utils import icons

from . import thumbnails
from .helpers import plain_tooltip

IMAGE_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".tif", ".ico", ".avif", ".heic",
})
VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".mov", ".avi", ".wmv", ".webm", ".m4v", ".3gp", ".flv", ".mpeg", ".mpg", ".ts",
})

GALLERY_COLS = 3
TILE_GAP = 10
TILE_PAD = 4
TILE_RADIUS = 10
MIN_TILE_SIZE = 88
MAX_TILE_POOL = 24
VIDEO_THUMB_PHYS_PX = 180


@dataclass(frozen=True)
class GalleryItem:
    kind: str       # "image" | "video" | "file" | "folder"
    path: str
    name: str
    ext: str = ""


def classify_gallery_kind(msg: dict, path: str) -> str:
    if msg.get("is_folder"):
        return "folder"
    if msg.get("type") == "image":
        return "image"
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    return "file"


def collect_peer_gallery_items(messages: list) -> list:
    """Ambil semua gambar, video, file, dan folder dari histori chat (terbaru di atas).
    Pesan suara (voice note) dan transfer yang belum selesai/tersedia dikecualikan."""
    items = []
    if not messages:
        return items
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        msg_type = msg.get("type")
        if msg_type not in ("image", "file"):
            continue
        if msg.get("is_voice"):
            continue
        is_me = bool(msg.get("is_me"))
        file_state = msg.get("file_state", "done")
        if not is_me and file_state != "done":
            continue
        path = (msg.get("content") or "").strip()
        if not path:
            continue
        kind = classify_gallery_kind(msg, path)
        name = (msg.get("file_name") or os.path.basename(path.rstrip("\\/")) or kind.title()).strip()
        ext = "" if kind == "folder" else os.path.splitext(name or path)[1].lstrip(".").upper()[:6]
        items.append(GalleryItem(kind=kind, path=path, name=name, ext=ext))
    return items


def _tile_surface_colors():
    """Warna kartu tile yang adaptif terhadap tema gelap maupun terang."""
    bg = QColor(*qcolor_text(theme.dialog.background))
    is_dark = bg.lightness() < 128
    if is_dark:
        tile_bg = QColor(34, 34, 34)
        tile_border = QColor(56, 56, 56)
        tile_hover_border = QColor(125, 125, 125)
    else:
        tile_bg = QColor(228, 228, 228)
        tile_border = QColor(196, 196, 196)
        tile_hover_border = QColor(120, 120, 120)
    return tile_bg, tile_border, tile_hover_border


def _draw_play_badge(painter: QPainter, rect: QRectF, centered: bool = False):
    """Ikon putar halus untuk membedakan video dari gambar diam."""
    diameter = 30.0 if centered else 24.0
    if centered:
        cx, cy = rect.center().x(), rect.center().y()
    else:
        cx, cy = rect.right() - diameter * 0.5 - 7.0, rect.top() + diameter * 0.5 + 7.0
    r = diameter * 0.5
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(0, 0, 0, 150))
    painter.drawEllipse(QPointF(cx, cy), r, r)
    tri = QPainterPath()
    tri.moveTo(cx - r * 0.28, cy - r * 0.42)
    tri.lineTo(cx + r * 0.48, cy)
    tri.lineTo(cx - r * 0.28, cy + r * 0.42)
    tri.closeSubpath()
    painter.setBrush(QColor(255, 255, 255, 235))
    painter.drawPath(tri)
    painter.restore()


class _GalleryTile(QWidget):
    """Satu ubin galeri bersudut melengkung dengan shade gradient + nama file saat di-hover."""
    clicked = Signal(object)   # GalleryItem

    def __init__(self, parent=None):
        super().__init__(parent)
        self._item = None
        self._pixmap = None
        self._fallback_icon = None
        self._hovered = False
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def bind(self, item: GalleryItem, pixmap: QPixmap = None, fallback_icon: QPixmap = None):
        self._item = item
        self._pixmap = pixmap
        self._fallback_icon = fallback_icon
        self._hovered = False
        self.setToolTip(plain_tooltip(item.name))
        self.update()

    def unbind(self):
        self._item = None
        self._pixmap = None
        self._fallback_icon = None
        self._hovered = False
        self.setToolTip("")
        self.hide()

    def set_thumbnail(self, pixmap: QPixmap):
        self._pixmap = pixmap
        self.update()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self._item is not None
                and self.rect().contains(event.position().toPoint())):
            self.clicked.emit(self._item)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        item = self._item
        if item is None:
            return
        p = QPainter(self)
        p.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
            | QPainter.RenderHint.TextAntialiasing
        )
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(rect, TILE_RADIUS, TILE_RADIUS)
        p.save()
        p.setClipPath(clip)

        tile_bg, tile_border, tile_hover_border = _tile_surface_colors()
        p.fillRect(rect, tile_bg)

        pm = self._pixmap
        if pm is not None and not pm.isNull() and item.kind in ("image", "video"):
            # Center-crop (cover) agar thumbnail mengisi penuh ubin tanpa distorsi.
            dpr = pm.devicePixelRatio() or 1.0
            pw = max(1.0, pm.width() / dpr)
            ph = max(1.0, pm.height() / dpr)
            scale = max(rect.width() / pw, rect.height() / ph)
            dw, dh = pw * scale, ph * scale
            target = QRectF(
                rect.x() + (rect.width() - dw) / 2.0,
                rect.y() + (rect.height() - dh) / 2.0,
                dw, dh,
            )
            p.drawPixmap(target, pm, QRectF(0, 0, pm.width(), pm.height()))
            if item.kind == "video":
                _draw_play_badge(p, rect, centered=False)
        elif item.kind == "video":
            _draw_play_badge(p, rect, centered=True)
            if not self._hovered and item.ext:
                self._draw_type_caption(p, rect, item.ext)
        else:
            # File atau folder (atau gambar yang belum tersedia thumbnailnya)
            icon_pm = self._fallback_icon
            icon_size = 38.0
            if icon_pm is not None and not icon_pm.isNull():
                ix = rect.x() + (rect.width() - icon_size) / 2.0
                iy = rect.y() + (rect.height() - icon_size) / 2.0 - 6.0
                p.drawPixmap(
                    QRectF(ix, iy, icon_size, icon_size),
                    icon_pm,
                    QRectF(0, 0, icon_pm.width(), icon_pm.height()),
                )
            tag = "FOLDER" if item.kind == "folder" else (item.ext or "FILE")
            if not self._hovered:
                self._draw_type_caption(p, rect, tag)

        # Shade gradient menempel di dalam sisi kiri/bawah + nama file rata kiri saat di-hover.
        if self._hovered:
            self._draw_hover_overlay(p, rect, item.name)
        else:
            # Shade gradient sangat halus di bagian bawah-kiri agar kedalaman ubin terasa rapi.
            subtle = QLinearGradient(rect.left(), rect.bottom(), rect.right(), rect.top() + rect.height() * 0.45)
            subtle.setColorAt(0.0, QColor(0, 0, 0, 52))
            subtle.setColorAt(1.0, QColor(0, 0, 0, 0))
            p.fillRect(rect, subtle)

        p.restore()

        p.setPen(QPen(tile_hover_border if self._hovered else tile_border, 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, TILE_RADIUS, TILE_RADIUS)

    @staticmethod
    def _draw_type_caption(painter: QPainter, rect: QRectF, label: str):
        painter.save()
        font = qfont("SemiBold", 8)
        painter.setFont(font)
        painter.setPen(QColor(*qcolor_text(theme.text.secondary)))
        cap_rect = QRectF(rect.left() + 8, rect.bottom() - 24, rect.width() - 16, 18)
        painter.drawText(cap_rect, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter, label)
        painter.restore()

    @staticmethod
    def _draw_hover_overlay(painter: QPainter, rect: QRectF, filename: str):
        # Gradient gelap dari kiri-bawah ke kanan-atas menempel di atas thumbnail.
        grad = QLinearGradient(rect.left(), rect.bottom(), rect.right() * 0.95, rect.top() + rect.height() * 0.15)
        grad.setColorAt(0.0, QColor(0, 0, 0, 215))
        grad.setColorAt(0.55, QColor(0, 0, 0, 125))
        grad.setColorAt(1.0, QColor(0, 0, 0, 12))
        painter.fillRect(rect, grad)

        font = qfont("SemiBold", 8)
        painter.setFont(font)
        painter.setPen(QColor(255, 255, 255, 245))
        fm = QFontMetrics(font)
        pad_x = 8.0
        pad_bottom = 7.0
        text_w = max(20, int(rect.width() - pad_x * 2))
        elided = fm.elidedText(filename, Qt.TextElideMode.ElideMiddle, text_w)
        line_h = fm.height() + 2
        text_rect = QRectF(rect.left() + pad_x, rect.bottom() - pad_bottom - line_h, text_w, line_h)
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided,
        )


class PeerGalleryWidget(QWidget):
    """Area galeri virtual: hanya merender baris terlihat + 1 baris di atas & 1 baris di bawah."""
    item_clicked = Signal(object)          # GalleryItem
    _thumb_ready = Signal(int, int, object)  # (generation, item_index, QImage | None)

    def __init__(self, items: list, parent=None, cols: int = GALLERY_COLS):
        super().__init__(parent)
        self._items = list(items or [])
        self._cols = max(1, int(cols))
        self._tile_size = 112
        self._mounted = {}                 # index -> _GalleryTile
        self._pool = []                    # recycled _GalleryTile
        self._pending = set()              # index yang sedang dimuat di background
        self._wanted = set()               # index yang masih berada di jendela render aktif
        self._wanted_lock = threading.Lock()
        self._gen = 0
        self._closed = False
        self._rendered_rows = (0, -1)
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="gallery-thumb")
        self._icon_file = icons.pixmap("send_document", 38, tint=theme.text.secondary)
        self._icon_folder = icons.pixmap("send_folder", 38, tint=theme.text.secondary)

        self._thumb_ready.connect(self._on_thumb_ready)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(False)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }" + scrollbar_stylesheet())
        self._scroll.viewport().setStyleSheet("background: transparent;")

        self._canvas = QWidget()
        self._canvas.setStyleSheet("background: transparent;")
        self._scroll.setWidget(self._canvas)
        root.addWidget(self._scroll, 1)

        self._empty_label = QLabel("No shared media or files yet", self)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setFont(qfont("Regular", 10))
        self._empty_label.setStyleSheet(f"background: transparent; color: {theme.dialog.subtle};")
        root.addWidget(self._empty_label, 1)

        self._scroll.verticalScrollBar().valueChanged.connect(self._update_visible_window)

        has_items = bool(self._items)
        self._scroll.setVisible(has_items)
        self._empty_label.setVisible(not has_items)
        if has_items:
            self._relayout()

    # ------------------------------------------------------------------
    # Inspeksi untuk uji & diagnostik
    def total_items(self) -> int:
        return len(self._items)

    def mounted_indices(self) -> set:
        return set(self._mounted.keys())

    def rendered_row_range(self) -> tuple:
        return self._rendered_rows

    def scroll_area(self) -> QScrollArea:
        return self._scroll

    # ------------------------------------------------------------------
    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._items:
            self._relayout()

    def showEvent(self, event):
        super().showEvent(event)
        if self._items:
            self._relayout()

    def _compute_tile_size(self) -> int:
        vp_w = self._scroll.viewport().width()
        if vp_w <= 0:
            vp_w = max(280, self.width() - 12)
        usable = vp_w - TILE_PAD * 2 - TILE_GAP * (self._cols - 1)
        return max(MIN_TILE_SIZE, usable // self._cols)

    def _relayout(self):
        if not self._items:
            self._canvas.setFixedSize(1, 1)
            self._rendered_rows = (0, -1)
            return
        self._tile_size = self._compute_tile_size()
        total_rows = math.ceil(len(self._items) / self._cols)
        canvas_w = TILE_PAD * 2 + self._cols * self._tile_size + TILE_GAP * (self._cols - 1)
        canvas_h = TILE_PAD * 2 + total_rows * self._tile_size + TILE_GAP * max(0, total_rows - 1)
        self._canvas.setFixedSize(max(1, canvas_w), max(1, canvas_h))
        # Perbarui geometri ubin yang sudah terpasang bila lebar berubah.
        for idx, tile in self._mounted.items():
            tile.setGeometry(*self._tile_rect(idx))
        self._update_visible_window()

    def _tile_rect(self, idx: int) -> tuple:
        row, col = divmod(idx, self._cols)
        stride = self._tile_size + TILE_GAP
        x = TILE_PAD + col * stride
        y = TILE_PAD + row * stride
        return x, y, self._tile_size, self._tile_size

    def _update_visible_window(self, *_):
        if self._closed or not self._items:
            return
        total_rows = math.ceil(len(self._items) / self._cols)
        stride = self._tile_size + TILE_GAP
        scroll_y = self._scroll.verticalScrollBar().value()
        vp_h = max(self._tile_size, self._scroll.viewport().height())

        first_vis = max(0, (scroll_y - TILE_PAD) // stride)
        last_vis = min(total_rows - 1, max(0, (scroll_y + vp_h - TILE_PAD - 1) // stride))
        # Render hanya baris yang tampil + 1 baris di atas dan + 1 baris di bawah.
        start_row = max(0, first_vis - 1)
        end_row = min(total_rows - 1, last_vis + 1)
        self._rendered_rows = (start_row, end_row)

        start_idx = start_row * self._cols
        end_idx = min(len(self._items), (end_row + 1) * self._cols)
        active = set(range(start_idx, end_idx))

        with self._wanted_lock:
            self._wanted = set(active)

        # Lepas semua ubin di luar jendela render aktif.
        for idx in list(self._mounted.keys()):
            if idx not in active:
                tile = self._mounted.pop(idx)
                tile.unbind()
                if len(self._pool) < MAX_TILE_POOL:
                    self._pool.append(tile)
                else:
                    tile.deleteLater()

        # Pasang ubin yang baru masuk jendela render aktif.
        for idx in range(start_idx, end_idx):
            if idx in self._mounted:
                continue
            tile = self._pool.pop() if self._pool else self._new_tile()
            tile.setGeometry(*self._tile_rect(idx))
            item = self._items[idx]
            cached_pm = self._peek_cached_pixmap(item)
            fallback = self._fallback_for(item)
            tile.bind(item, pixmap=cached_pm, fallback_icon=fallback)
            tile.show()
            self._mounted[idx] = tile
            if cached_pm is None and item.kind in ("image", "video"):
                self._request_thumbnail(idx, item)

    def _new_tile(self) -> _GalleryTile:
        tile = _GalleryTile(self._canvas)
        tile.clicked.connect(self.item_clicked.emit)
        return tile

    def _fallback_for(self, item: GalleryItem):
        if item.kind == "folder":
            return self._icon_folder
        if item.kind in ("file", "image"):
            return self._icon_file
        return None

    def _dpr(self) -> float:
        try:
            return max(1.0, float(self.devicePixelRatioF()))
        except Exception:
            return 1.0

    def _peek_cached_pixmap(self, item: GalleryItem):
        if item.kind == "image":
            pm, _ = thumbnails.peek_cached_thumbnail(item.path, self._dpr())
            return pm
        if item.kind == "video":
            pm, _ = thumbnails.peek_cached_video_thumbnail(item.path, VIDEO_THUMB_PHYS_PX)
            return pm
        return None

    def _request_thumbnail(self, idx: int, item: GalleryItem):
        if self._closed or idx in self._pending:
            return
        self._pending.add(idx)
        gen = self._gen
        dpr = self._dpr()

        def _worker():
            if self._closed:
                return
            with self._wanted_lock:
                still_wanted = idx in self._wanted
            if not still_wanted:
                try:
                    self._thumb_ready.emit(gen, idx, None)
                except RuntimeError:
                    pass
                return
            img = None
            if item.kind == "image":
                img, _ = thumbnails.load_thumbnail_image(item.path, dpr)
            elif item.kind == "video":
                img = thumbnails.load_video_thumbnail_image(item.path, VIDEO_THUMB_PHYS_PX)
            if not self._closed:
                try:
                    self._thumb_ready.emit(gen, idx, img)
                except RuntimeError:
                    pass

        try:
            self._executor.submit(_worker)
        except RuntimeError:
            self._pending.discard(idx)

    def _on_thumb_ready(self, gen: int, idx: int, img):
        self._pending.discard(idx)
        if self._closed or gen != self._gen:
            return
        if img is None or img.isNull():
            return
        if idx < 0 or idx >= len(self._items):
            return
        item = self._items[idx]
        dpr = self._dpr()
        if item.kind == "image":
            pm, _ = thumbnails.cache_thumbnail_image(item.path, dpr, img)
        elif item.kind == "video":
            pm, _ = thumbnails.cache_video_thumbnail_image(item.path, VIDEO_THUMB_PHYS_PX, dpr, img)
        else:
            return
        tile = self._mounted.get(idx)
        if tile is not None:
            tile.set_thumbnail(pm)

    def shutdown(self):
        """Hentikan worker thumbnail dengan bersih saat dialog ditutup."""
        if self._closed:
            return
        self._closed = True
        self._gen += 1
        with self._wanted_lock:
            self._wanted.clear()
        self._pending.clear()
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            self._executor.shutdown(wait=False)
        except Exception:
            pass
