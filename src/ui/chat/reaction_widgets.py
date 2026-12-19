"""Popup pemilih reaksi: pill emoji cepat, dan panel emoji lengkap (memakai EmojiPanel)."""
from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QPushButton, QScrollArea, QVBoxLayout, QWidget

from appearance import theme
from utils import icons

from .widgets import EmojiPanel, _load_emoji_groups

QUICK_EMOJIS = ["\U0001F44D", "\u2764\ufe0f", "\U0001F602", "\U0001F62E", "\U0001F622", "\U0001F64F"]
WINDOW_MARGIN = 40      # jarak minimum popup dari sisi kiri/kanan jendela aplikasi (px)
_known = None


def is_known_emoji(text: str) -> bool:
    """Hanya emoji dari emoji_data (termasuk varian warna kulit) yang diterima dari jaringan."""
    global _known
    if _known is None:
        groups, tones = _load_emoji_groups()
        _known = {e for items in groups.values() for e in items}
        _known.update(v for variants in tones.values() for v in variants.values())
        _known.update(QUICK_EMOJIS)
    return text in _known


def emoji_button_style(radius: int, size: int) -> str:
    return (f"QPushButton {{ background: transparent; border: none; border-radius: {radius}px; padding: 0;"
            f" color: {theme.text.primary}; font-family: 'Segoe UI Emoji'; font-size: {size}px; }}"
            "QPushButton:hover { background: rgba(128, 128, 128, 70); }")


class _HScroll(QScrollArea):
    """Roda mouse menggeser emoji ke samping."""

    def wheelEvent(self, event):
        delta = event.angleDelta().y() or event.angleDelta().x()
        bar = self.horizontalScrollBar()
        bar.setValue(bar.value() - delta // 2)
        event.accept()


class _Popup(QWidget):
    picked = Signal(str)

    def __init__(self, parent):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

    def _card(self, radius: int) -> QFrame:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setObjectName("reactionCard")
        card.setStyleSheet(f"QFrame#reactionCard {{ background: {theme.popup.background};"
                           f" border: 1px solid {theme.border.divider}; border-radius: {radius}px; }}")
        outer.addWidget(card)
        return card

    def popup_at(self, anchor: QPoint):
        """Di bawah titik `anchor`, tetap di dalam area chat UI dengan jarak WINDOW_MARGIN."""
        parent = self.parentWidget()
        bounds = (getattr(parent, "chat_area", None) or parent.window()) if parent is not None else None
        if bounds is not None:
            area = QRect(bounds.mapToGlobal(QPoint(0, 0)), bounds.size())
        else:
            screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
            area = screen.availableGeometry() if screen is not None else QRect(anchor.x() - 200, anchor.y() - 200, 800, 600)
        left = area.x() + WINDOW_MARGIN
        right = max(left, area.x() + area.width() - WINDOW_MARGIN - self.width())
        x = max(left, min(anchor.x(), right))
        y = anchor.y() + 4
        if y + self.height() > area.y() + area.height() - 8:   # tidak muat di bawah -> di atas pesan
            y = anchor.y() - self.height() - 28
        top = area.y() + 8
        bottom = max(top, area.y() + area.height() - 8 - self.height())
        self.move(x, max(top, min(y, bottom)))
        self.show()

    def _choose(self, emoji: str):
        self.picked.emit(emoji)
        self.close()


class ReactionPill(_Popup):
    expand = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        row = QHBoxLayout(self._card(22))
        row.setContentsMargins(6, 4, 10, 4)
        row.setSpacing(4)

        more = QPushButton()
        more.setFixedSize(34, 34)
        more.setToolTip("All emojis")
        icon = icons.icon("emoji", 20, tint=theme.text.primary)
        if icon is not None:
            more.setIcon(icon)
        else:
            more.setText("\u263a")
        more.setStyleSheet(emoji_button_style(17, 18))
        more.clicked.connect(self.expand)
        more.clicked.connect(self.close)
        row.addWidget(more)

        scroll = _HScroll()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFixedSize(6 * 36, 34)
        scroll.setStyleSheet("background: transparent; border: none;")
        strip = QWidget()
        strip_row = QHBoxLayout(strip)
        strip_row.setContentsMargins(0, 0, 0, 0)
        strip_row.setSpacing(2)
        groups, _tones = _load_emoji_groups()
        for emoji in QUICK_EMOJIS + [e for e in groups.get("people", [])[:40] if e not in QUICK_EMOJIS]:
            btn = QPushButton(emoji)
            btn.setFixedSize(34, 34)
            btn.setStyleSheet(emoji_button_style(17, 20))
            btn.clicked.connect(lambda _=False, e=emoji: self._choose(e))
            strip_row.addWidget(btn)
        strip.adjustSize()
        scroll.setWidget(strip)
        row.addWidget(scroll)
        self.setFixedSize(34 + 6 * 36 + 20, 44)     # pill: tinggi tetap, sudut penuh


class ReactionPanel(_Popup):
    """Semua emoji dengan header kategori, sama seperti panel di kotak ketik."""

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self._card(14))
        layout.setContentsMargins(4, 4, 4, 4)
        self._panel = EmojiPanel()
        self._panel.emoji_selected.connect(self._choose)
        layout.addWidget(self._panel)
        # Tanpa latar sendiri: panel dan grid menyatu dengan kartu popup.
        self._panel.setStyleSheet("QWidget#emojiPanel { background: transparent; border: none; }")
        grid = self._panel._grid
        grid.viewport().setAutoFillBackground(False)
        grid.viewport().setStyleSheet("background: transparent; border: none;")
        self._panel.set_open(True)
        self._sync_size(parent.screen() if parent is not None else None)

    def _sync_size(self, screen=None):
        grid = self._panel._grid
        grid.refresh_metrics(screen)
        self._panel._full_height = self._panel._compute_full_height()
        self._panel._anim.stop()
        self._panel.setMaximumHeight(self._panel._full_height)
        cell = grid.cell
        chrome_w = 16 + 2 * grid.PAD   # 8px card margins + 2px card border + 6px vertical scrollbar
        cols = max(1, (360 - chrome_w) // cell)
        if cols * cell + chrome_w < 348:
            cols += 1
        self.setFixedSize(cols * cell + chrome_w, self._panel._full_height + 10)

    def popup_at(self, anchor: QPoint):
        parent = self.parentWidget()
        bounds = (getattr(parent, "chat_area", None) or parent.window()) if parent is not None else None
        screen = bounds.screen() if bounds is not None else (QApplication.screenAt(anchor) or QApplication.primaryScreen())
        self._sync_size(screen)
        super().popup_at(anchor)
