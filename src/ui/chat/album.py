"""Auto-collapse album gambar dalam satu bubble + popup galeri 1 kolom besar ("Show more").

Aturan tampilan dalam 1 bubble:
  - 2 gambar : 2 gambar atas-bawah
  - 3 gambar : 1 besar di atas, 2 kotak kecil di bawah
  - 4 gambar : 4 kotak kecil (grid 2x2)
  - >4 gambar: 4 kotak kecil + tombol link "Show more (+N)" di bawah gambar
"""
import os

try:
    from shiboken6 import isValid as _qt_is_valid
except ImportError:
    def _qt_is_valid(_obj) -> bool:
        return True

from PySide6.QtCore import QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from appearance import qcolor_text, qfont, scrollbar_stylesheet, theme
from utils import icons

from .constants import GROUP_GAP_SECONDS
from .crop_dialog import _OverlayDialog
from .datechip import day_of
from .helpers import plain_tooltip
from .thumbnails import THUMB_MAX, load_thumbnail
from .widgets import clear_scrollbar_background

TILE_GAP = 4
TILE_RADIUS = 8
MAX_VISIBLE_TILES = 4


def is_collapsible_image(msg: dict) -> bool:
    """True bila pesan adalah gambar yang sudah selesai diterima/terkirim (siap dilipat ke album)."""
    if not isinstance(msg, dict) or msg.get("type") != "image":
        return False
    if msg.get("file_state", "done") != "done":
        return False
    return bool((msg.get("content") or "").strip())


def can_collapse_with(prev_msg: dict, msg: dict) -> bool:
    """True bila `msg` boleh digabung ke dalam album yang sama dengan `prev_msg`."""
    if not is_collapsible_image(prev_msg) or not is_collapsible_image(msg):
        return False
    prev_rt = prev_msg.get("reply_to")
    cur_rt = msg.get("reply_to")
    if cur_rt:
        # Boleh digabung hanya bila keduanya gambar forward dari pengirim asal yang sama.
        if not (
            isinstance(prev_rt, dict)
            and isinstance(cur_rt, dict)
            and prev_rt.get("forwarded")
            and cur_rt.get("forwarded")
            and (prev_rt.get("sender_id") or "") == (cur_rt.get("sender_id") or "")
            and (prev_rt.get("sender_name") or prev_rt.get("sender") or "")
            == (cur_rt.get("sender_name") or cur_rt.get("sender") or "")
        ):
            return False
    elif isinstance(prev_rt, dict) and prev_rt.get("forwarded"):
        return False
    if bool(prev_msg.get("is_me", False)) != bool(msg.get("is_me", False)):
        return False
    if (prev_msg.get("sender") or "Unknown") != (msg.get("sender") or "Unknown"):
        return False
    if prev_msg.get("force_id") != msg.get("force_id"):
        return False
    prev_day, cur_day = day_of(prev_msg), day_of(msg)
    if prev_day is not None and cur_day is not None and prev_day != cur_day:
        return False
    prev_epoch = prev_msg.get("epoch") or 0
    cur_epoch = msg.get("epoch") or 0
    if prev_epoch and cur_epoch and abs(cur_epoch - prev_epoch) > GROUP_GAP_SECONDS:
        return False
    return True


def _load_tile_pixmap(path: str, dpr: float, target_w: int, target_h: int) -> QPixmap | None:
    if not path:
        return None
    thumb, _size = load_thumbnail(path, dpr)
    if thumb is not None and not thumb.isNull():
        return thumb
    return None


def _tile_colors():
    bg = QColor(*qcolor_text(theme.dialog.background))
    is_dark = bg.lightness() < 128
    if is_dark:
        return QColor(34, 34, 34), QColor(58, 58, 58), QColor(130, 130, 130)
    return QColor(226, 226, 226), QColor(196, 196, 196), QColor(120, 120, 120)


class _AlbumTile(QWidget):
    """Satu ubin gambar di dalam bubble album (center-crop, klik kiri buka, klik kanan menu pesan itu)."""

    clicked = Signal(object)                     # msg dict
    context_requested = Signal(object, QPoint)   # msg dict, global pos

    def __init__(self, msg: dict, width: int, height: int, dpr: float, parent=None):
        super().__init__(parent)
        self.msg = msg
        self._path = (msg.get("content") or "").strip()
        self._name = (msg.get("file_name") or os.path.basename(self._path) or "Image").strip()
        self.pixmap = _load_tile_pixmap(self._path, dpr, width, height)
        self._hovered = False
        self._highlighted = False
        self.setFixedSize(width, height)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor if self._path else Qt.CursorShape.ArrowCursor)
        self.setToolTip(plain_tooltip(self._name))

    def flash_highlight(self, ms: int = 1000):
        self._highlighted = True
        self.update()
        QTimer.singleShot(ms, self, self._clear_highlight)

    def _clear_highlight(self):
        self._highlighted = False
        self.update()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._path:
                self.clicked.emit(self.msg)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.context_requested.emit(self.msg, event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event):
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

        tile_bg, tile_border, tile_hover = _tile_colors()
        p.fillRect(rect, tile_bg)

        pm = self.pixmap
        if pm is not None and not pm.isNull():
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
        else:
            p.setPen(QColor(*qcolor_text(theme.text.secondary)))
            p.setFont(qfont("Regular", 8))
            p.drawText(rect.adjusted(6, 6, -6, -6), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                       "Image preview unavailable")

        if self._hovered:
            shade = QLinearGradient(rect.left(), rect.bottom(), rect.left(), rect.top() + rect.height() * 0.45)
            shade.setColorAt(0.0, QColor(0, 0, 0, 125))
            shade.setColorAt(1.0, QColor(0, 0, 0, 0))
            p.fillRect(rect, shade)

        if self._highlighted:
            hl = QColor(*qcolor_text(theme.accent.link))
            hl.setAlpha(51)   # 80% transparan (20% opasitas)
            p.fillRect(rect, hl)

        p.restore()

        if self._highlighted:
            hl_pen = QColor(*qcolor_text(theme.accent.link))
            hl_pen.setAlpha(180)
            pen = QPen(hl_pen, 2.0)
        else:
            pen = QPen(tile_hover if self._hovered else tile_border, 1.0)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, TILE_RADIUS, TILE_RADIUS)


class AlbumGridWidget(QWidget):
    """Tata letak 2 / 3 / 4 / 4+Show more gambar di dalam satu ChatBubble."""

    image_clicked = Signal(object)                    # msg dict
    image_context_requested = Signal(object, QPoint)  # msg dict, global pos
    show_more_clicked = Signal()

    def __init__(self, msgs: list[dict], max_width: int, dpr: float, parent=None):
        super().__init__(parent)
        self.msgs = list(msgs)
        self.tiles: list[_AlbumTile] = []
        self.pixmaps: list[QPixmap] = []
        self.btn_show_more: QPushButton | None = None
        self.setStyleSheet("background: transparent;")

        grid_w = min(THUMB_MAX, max(180, int(max_width) - 10))
        cell = (grid_w - TILE_GAP) // 2
        total_w = cell * 2 + TILE_GAP

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(TILE_GAP)

        count = len(self.msgs)
        visible = self.msgs[:MAX_VISIBLE_TILES]

        if count == 2:
            tile_h = max(96, int(total_w * 0.56))
            for m in visible:
                root.addWidget(self._make_tile(m, total_w, tile_h, dpr))
        elif count == 3:
            top_h = max(112, int(total_w * 0.62))
            root.addWidget(self._make_tile(visible[0], total_w, top_h, dpr))
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(TILE_GAP)
            row.addWidget(self._make_tile(visible[1], cell, cell, dpr))
            row.addWidget(self._make_tile(visible[2], cell, cell, dpr))
            root.addLayout(row)
        else:
            # 4 gambar atau lebih -> 2x2 grid kotak kecil
            top_row = QHBoxLayout()
            top_row.setContentsMargins(0, 0, 0, 0)
            top_row.setSpacing(TILE_GAP)
            top_row.addWidget(self._make_tile(visible[0], cell, cell, dpr))
            top_row.addWidget(self._make_tile(visible[1], cell, cell, dpr))
            root.addLayout(top_row)

            bot_row = QHBoxLayout()
            bot_row.setContentsMargins(0, 0, 0, 0)
            bot_row.setSpacing(TILE_GAP)
            bot_row.addWidget(self._make_tile(visible[2], cell, cell, dpr))
            bot_row.addWidget(self._make_tile(visible[3], cell, cell, dpr))
            root.addLayout(bot_row)

        if count > MAX_VISIBLE_TILES:
            extra = count - MAX_VISIBLE_TILES
            btn = QPushButton(f"Show more (+{extra})")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFont(qfont("SemiBold", 8.5))
            btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {theme.accent.link};"
                " border: none; padding: 4px 2px 2px 2px; text-align: center; }"
                f"QPushButton:hover {{ text-decoration: underline; color: {theme.accent.link}; }}"
            )
            btn.clicked.connect(self.show_more_clicked)
            self.btn_show_more = btn
            root.addWidget(btn, 0, Qt.AlignmentFlag.AlignHCenter)

    def _make_tile(self, msg: dict, w: int, h: int, dpr: float) -> _AlbumTile:
        tile = _AlbumTile(msg, w, h, dpr, self)
        tile.clicked.connect(self.image_clicked)
        tile.context_requested.connect(self.image_context_requested)
        self.tiles.append(tile)
        if tile.pixmap is not None:
            self.pixmaps.append(tile.pixmap)
        return tile

    def highlight_msg(self, msg_id: str) -> bool:
        """Sorot ubin milik `msg_id`. Return True jika ada di 4 ubin terlihat, False jika di urutan ke-5+."""
        if not msg_id:
            return False
        for tile in self.tiles:
            if tile.msg.get("msg_id") == msg_id:
                tile.flash_highlight()
                return True
        return False


class _LargeAlbumItem(QWidget):
    """Satu gambar besar (1 kolom penuh) di dalam popup galeri album."""

    clicked = Signal(object)                     # msg dict
    context_requested = Signal(object, QPoint)   # msg dict, global pos

    MAX_HEIGHT = 400
    MIN_HEIGHT = 180

    def __init__(self, msg: dict, index: int, total: int, width: int, dpr: float, parent=None):
        super().__init__(parent)
        self.msg = msg
        self._index = index
        self._total = total
        self._path = (msg.get("content") or "").strip()
        self._name = (msg.get("file_name") or os.path.basename(self._path) or f"Image {index + 1}").strip()
        self._hovered = False
        self._highlighted = False

        self.pixmap = self._load_large(self._path, width, dpr)
        if self.pixmap is not None and not self.pixmap.isNull():
            p_dpr = self.pixmap.devicePixelRatio() or 1.0
            pw = max(1.0, self.pixmap.width() / p_dpr)
            ph = max(1.0, self.pixmap.height() / p_dpr)
            scaled_h = int(round(ph * (width / pw)))
            height = max(self.MIN_HEIGHT, min(self.MAX_HEIGHT, scaled_h))
        else:
            height = 200

        self.setFixedSize(width, height)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor if self._path else Qt.CursorShape.ArrowCursor)
        self.setToolTip(plain_tooltip(f"{self._name}  (Right-click for Reply / Copy / Forward / Delete)"))

    @staticmethod
    def _load_large(path: str, max_w: int, dpr: float) -> QPixmap | None:
        if not path or not os.path.isfile(path):
            return None
        pm = QPixmap(path)
        if pm.isNull():
            return None
        phys_w = max(1, int(round(max_w * dpr)))
        phys_h = max(1, int(round(_LargeAlbumItem.MAX_HEIGHT * dpr)))
        if pm.width() > phys_w or pm.height() > phys_h:
            pm = pm.scaled(QSize(phys_w, phys_h), Qt.AspectRatioMode.KeepAspectRatio,
                           Qt.TransformationMode.SmoothTransformation)
        pm.setDevicePixelRatio(dpr)
        return pm

    def flash_highlight(self, ms: int = 1200):
        self._highlighted = True
        self.update()
        QTimer.singleShot(ms, self, self._clear_highlight)

    def _clear_highlight(self):
        self._highlighted = False
        self.update()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._path:
                self.clicked.emit(self.msg)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.context_requested.emit(self.msg, event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
            | QPainter.RenderHint.TextAntialiasing
        )
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(rect, 12, 12)
        p.save()
        p.setClipPath(clip)

        tile_bg, tile_border, tile_hover = _tile_colors()
        p.fillRect(rect, tile_bg)

        pm = self.pixmap
        if pm is not None and not pm.isNull():
            p_dpr = pm.devicePixelRatio() or 1.0
            pw = max(1.0, pm.width() / p_dpr)
            ph = max(1.0, pm.height() / p_dpr)
            scale = min(rect.width() / pw, rect.height() / ph)
            dw, dh = pw * scale, ph * scale
            target = QRectF(
                rect.x() + (rect.width() - dw) / 2.0,
                rect.y() + (rect.height() - dh) / 2.0,
                dw, dh,
            )
            p.drawPixmap(target, pm, QRectF(0, 0, pm.width(), pm.height()))
        else:
            p.setPen(QColor(*qcolor_text(theme.text.secondary)))
            p.setFont(qfont("Regular", 9))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, "Image unavailable")

        # Badge indeks + nama file saat hover
        if self._hovered:
            grad = QLinearGradient(rect.left(), rect.bottom(), rect.left(), rect.bottom() - 56)
            grad.setColorAt(0.0, QColor(0, 0, 0, 185))
            grad.setColorAt(1.0, QColor(0, 0, 0, 0))
            p.fillRect(QRectF(rect.left(), rect.bottom() - 56, rect.width(), 56), grad)
            p.setFont(qfont("Medium", 9))
            p.setPen(QColor(255, 255, 255, 235))
            label = f"{self._index + 1}/{self._total}  ·  {self._name}"
            p.drawText(
                QRectF(rect.left() + 12, rect.bottom() - 28, rect.width() - 24, 20),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                p.fontMetrics().elidedText(label, Qt.TextElideMode.ElideMiddle, int(rect.width() - 24)),
            )

        if self._highlighted:
            hl = QColor(*qcolor_text(theme.accent.link))
            hl.setAlpha(51)   # 80% transparan (20% opasitas)
            p.fillRect(rect, hl)

        p.restore()
        if self._highlighted:
            hl_pen = QColor(*qcolor_text(theme.accent.link))
            hl_pen.setAlpha(180)
            pen = QPen(hl_pen, 2.0)
        else:
            pen = QPen(tile_hover if self._hovered else tile_border, 1.0)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, 12, 12)


class AlbumGalleryDialog(_OverlayDialog):
    """Popup galeri album (1 kolom besar vertikal) saat tombol 'Show more' diklik."""

    CARD_WIDTH = 580
    CARD_HEIGHT = 560

    def __init__(
        self,
        host: QWidget,
        msgs: list[dict],
        on_open_image=None,
        on_reply=None,
        on_forward=None,
        on_delete=None,
        highlight_msg_id: str = "",
    ):
        card_w = self.CARD_WIDTH
        card_h = self.CARD_HEIGHT
        if host is not None and host.width() > 0 and host.height() > 0:
            card_w = min(self.CARD_WIDTH, max(400, host.width() - 64))
            card_h = min(self.CARD_HEIGHT, max(380, host.height() - 64))
        super().__init__(host, "", card_width=card_w)
        self._card.setFixedSize(card_w, card_h)

        first = self._layout.takeAt(0)
        if first is not None and first.widget() is not None:
            first.widget().deleteLater()
        self._layout.setContentsMargins(20, 16, 20, 18)
        self._layout.setSpacing(12)

        self._msgs = list(msgs)
        self._on_open_image = on_open_image
        self._on_reply = on_reply
        self._on_forward = on_forward
        self._on_delete = on_delete
        self._highlight_msg_id = highlight_msg_id or ""
        self._items: list[_LargeAlbumItem] = []

        # ---- Header ----
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)

        sender = "You" if (self._msgs and self._msgs[0].get("is_me")) else (
            (self._msgs[0].get("sender") if self._msgs else "") or "Photos"
        )
        self._title_lbl = self._label(f"Photos ({len(self._msgs)}) · {sender}", size=14, subtle=False, bold=True)
        header.addWidget(self._title_lbl, 1)

        btn_close = QPushButton()
        btn_close.setFixedSize(28, 28)
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.setToolTip("Close")
        btn_close.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {theme.dialog.subtle};"
            " border: none; border-radius: 14px; font-size: 11pt; font-weight: bold; padding: 0; }"
            f"QPushButton:hover {{ background-color: {theme.settings_button.hover}; color: {theme.dialog.text}; }}"
        )
        close_ic = icons.icon("close", 13, tint=theme.dialog.subtle)
        if close_ic is not None:
            btn_close.setIcon(close_ic)
            btn_close.setIconSize(QSize(13, 13))
        else:
            btn_close.setText("✕")
        btn_close.clicked.connect(lambda: self._finish(False))
        header.addWidget(btn_close)
        self._layout.addLayout(header)

        # ---- Scrollable 1-column large gallery ----
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QWidget#albumGalleryBody { background: transparent; }"
            + scrollbar_stylesheet()
        )
        self._scroll.viewport().setStyleSheet("background: transparent;")
        clear_scrollbar_background(self._scroll)
        self._body = QWidget()
        self._body.setObjectName("albumGalleryBody")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 0, 6, 4)
        self._body_layout.setSpacing(14)
        self._body_layout.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)

        self._item_width = card_w - 58
        self._populate()
        self._scroll.setWidget(self._body)
        self._layout.addWidget(self._scroll, 1)

    def _populate(self):
        while self._body_layout.count():
            it = self._body_layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._items.clear()
        dpr = self.devicePixelRatioF()
        total = len(self._msgs)
        for idx, m in enumerate(self._msgs):
            card = _LargeAlbumItem(m, idx, total, self._item_width, dpr, self._body)
            card.clicked.connect(self._on_item_clicked)
            card.context_requested.connect(self._on_item_context)
            self._items.append(card)
            self._body_layout.addWidget(card, 0, Qt.AlignmentFlag.AlignHCenter)

    def _after_show(self):
        if not self._highlight_msg_id:
            return
        for item in self._items:
            if item.msg.get("msg_id") == self._highlight_msg_id:
                self._scroll.ensureWidgetVisible(item, ymargin=24)
                item.flash_highlight()
                break

    def _on_item_clicked(self, msg: dict):
        path = (msg.get("content") or "").strip()
        if path and callable(self._on_open_image):
            self._on_open_image(path)

    def _on_item_context(self, msg: dict, global_pos: QPoint):
        path = (msg.get("content") or "").strip()
        menu = QMenu(self)
        try:
            menu.setStyleSheet(f"""
                QMenu {{ background-color: {theme.popup.background}; color: {theme.text.primary}; border: 1px solid {theme.border.default}; }}
                QMenu::item:selected {{ background-color: {theme.popup.item_hover}; }}
            """)
            act_copy = menu.addAction("Copy") if path and os.path.isfile(path) else None
            act_reply = menu.addAction("Reply") if callable(self._on_reply) else None
            act_forward = menu.addAction("Forward") if callable(self._on_forward) and path else None
            act_delete = menu.addAction("Delete Message") if callable(self._on_delete) else None
            chosen = menu.exec(global_pos)
        finally:
            if _qt_is_valid(menu):
                menu.deleteLater()
        if chosen is None or not _qt_is_valid(self):
            return
        if chosen is act_copy:
            pm = QPixmap(path)
            if not pm.isNull():
                QApplication.clipboard().setPixmap(pm)
        elif chosen is act_reply:
            self._finish(False)
            self._on_reply(msg)
        elif chosen is act_forward:
            self._finish(False)
            self._on_forward(msg)
        elif chosen is act_delete:
            self._on_delete(msg)
            self._msgs = [m for m in self._msgs if m is not msg]
            if not self._msgs:
                self._finish(False)
            else:
                sender = "You" if self._msgs[0].get("is_me") else (self._msgs[0].get("sender") or "Photos")
                self._title_lbl.setText(f"Photos ({len(self._msgs)}) · {sender}")
                self._populate()
