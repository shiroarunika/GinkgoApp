"""Floating in-chat search bar (text box, Up/Down navigation, Fuzzy toggle, Close)."""
from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
)

from appearance import qfont, theme
from utils import icons


class ChatSearchBar(QFrame):
    """Bar pencarian kecil mengambang di kanan atas area chat (tepat di bawah tombol search)."""

    query_changed = Signal(str, bool)   # (query, fuzzy_enabled)
    prev_requested = Signal()           # Up -> hasil lebih lama (ke atas)
    next_requested = Signal()           # Down -> hasil lebih baru (ke bawah)
    closed = Signal()

    TOP_MARGIN = 8
    RIGHT_MARGIN = 12

    def __init__(self, scroll_area: QScrollArea):
        super().__init__(scroll_area)
        self._scroll_area = scroll_area
        self.setObjectName("chatSearchBar")
        self.setStyleSheet(
            f"QFrame#chatSearchBar {{"
            f" background-color: {theme.popup.background};"
            f" border: 1px solid {theme.border.default};"
            f" border-radius: 10px;"
            f"}}"
        )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 5, 6, 5)
        layout.setSpacing(4)

        self.input = QLineEdit()
        self.input.setPlaceholderText("Search in chat...")
        self.input.setFont(qfont("Regular", 9))
        self.input.setFixedHeight(28)
        self.input.setFixedWidth(185)
        self.input.setStyleSheet(
            f"QLineEdit {{"
            f" background-color: {theme.composer.input_background};"
            f" color: {theme.text.primary};"
            f" border: 1px solid {theme.border.default};"
            f" border-radius: 6px;"
            f" padding: 0 8px;"
            f"}}"
            f"QLineEdit:focus {{ border: 1px solid {theme.dialog.input_focus}; }}"
        )
        self.input.textChanged.connect(self._emit_query)
        self.input.installEventFilter(self)
        layout.addWidget(self.input)

        self.lbl_count = QLabel("")
        self.lbl_count.setFont(qfont("Regular", 8))
        self.lbl_count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_count.setMinimumWidth(34)
        self.lbl_count.setStyleSheet(f"color: {theme.text.muted}; background: transparent; border: none;")
        self.lbl_count.hide()
        layout.addWidget(self.lbl_count)

        self.btn_up = self._make_icon_btn("search_up", "↑", "Older match (Up / Enter)")
        self.btn_up.clicked.connect(self.prev_requested)
        layout.addWidget(self.btn_up)

        self.btn_down = self._make_icon_btn("search_down", "↓", "Newer match (Down / Shift+Enter)")
        self.btn_down.clicked.connect(self.next_requested)
        layout.addWidget(self.btn_down)

        self.btn_fuzzy = self._make_icon_btn("fuzzy_search", "≈", "Fuzzy search (match typos)", checkable=True)
        self._fuzzy_icons = (
            icons.icon("fuzzy_search", 15, tint=theme.text.primary),
            icons.icon("fuzzy_search", 15, tint=theme.text.on_accent),
        )
        self.btn_fuzzy.toggled.connect(self._on_fuzzy_toggled)
        layout.addWidget(self.btn_fuzzy)

        self.btn_close = QPushButton("✕")
        self.btn_close.setFixedSize(26, 26)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setToolTip("Close search (Esc)")
        self.btn_close.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {theme.text.secondary}; border: none; "
            f"border-radius: 6px; font-size: 9pt; font-weight: bold; padding: 0; }}"
            f"QPushButton:hover {{ background-color: {theme.popup.item_hover}; color: {theme.text.primary}; }}"
        )
        self.btn_close.clicked.connect(self.close_bar)
        layout.addWidget(self.btn_close)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(14)
        shadow.setOffset(0, 3)
        shadow.setColor(QColor(0, 0, 0, 45))
        self.setGraphicsEffect(shadow)

        self.set_match_state(0, 0, has_query=False)
        self.adjustSize()
        self.hide()
        scroll_area.installEventFilter(self)

    @staticmethod
    def _make_icon_btn(icon_name: str, fallback: str, tooltip: str, checkable: bool = False) -> QPushButton:
        btn = QPushButton()
        btn.setCheckable(checkable)
        btn.setFixedSize(28, 28)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tooltip)
        btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {theme.text.primary}; border: none; "
            f"border-radius: 6px; font-size: 9.5pt; padding: 0; }}"
            f"QPushButton:hover {{ background-color: {theme.popup.item_hover}; }}"
            f"QPushButton:disabled {{ color: {theme.text.muted}; }}"
            f"QPushButton:checked {{ background-color: {theme.composer.send_background}; "
            f"color: {theme.text.on_accent}; }}"
            f"QPushButton:checked:hover {{ background-color: {theme.composer.send_hover}; }}"
        )
        ic = icons.icon(icon_name, 15, tint=theme.text.primary)
        if ic is not None:
            btn.setIcon(ic)
            btn.setIconSize(QSize(15, 15))
        else:
            btn.setText(fallback)
        return btn

    def _on_fuzzy_toggled(self, checked: bool):
        ic = self._fuzzy_icons[1 if checked else 0]
        if ic is not None:
            self.btn_fuzzy.setIcon(ic)
        self.btn_fuzzy.setToolTip(
            "Fuzzy search: ON (click to switch to exact)" if checked
            else "Fuzzy search: OFF (match typos & approximate words)"
        )
        self._emit_query()

    def _emit_query(self, *_):
        self.query_changed.emit(self.input.text(), self.btn_fuzzy.isChecked())

    def set_match_state(self, current: int, total: int, has_query: bool = True):
        if not has_query:
            self.lbl_count.setText("")
            self.lbl_count.hide()
            self.btn_up.setEnabled(False)
            self.btn_down.setEnabled(False)
        else:
            self.lbl_count.setText(f"{current}/{total}" if total > 0 else "0/0")
            self.lbl_count.setStyleSheet(
                f"color: {theme.status.failed if total == 0 else theme.text.muted}; "
                "background: transparent; border: none;"
            )
            self.lbl_count.show()
            self.btn_up.setEnabled(total > 0)
            self.btn_down.setEnabled(total > 0)
        self.reposition()

    def open_bar(self):
        self.reposition()
        self.show()
        self.raise_()
        self.input.setFocus()
        self.input.selectAll()

    def close_bar(self):
        was_visible = self.isVisible()
        self.input.blockSignals(True)
        self.input.clear()
        self.input.blockSignals(False)
        self.set_match_state(0, 0, has_query=False)
        self.hide()
        if was_visible:
            self.closed.emit()

    def reposition(self):
        vp = self._scroll_area.viewport().geometry()
        if vp.width() <= 0 or vp.height() <= 0:
            return
        self.adjustSize()
        x = vp.x() + max(8, vp.width() - self.width() - self.RIGHT_MARGIN)
        y = vp.y() + self.TOP_MARGIN
        self.move(x, y)

    def eventFilter(self, watched, event):
        if watched is self._scroll_area and event.type() == QEvent.Type.Resize:
            self.reposition()
        elif watched is self.input and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key == Qt.Key.Key_Escape:
                self.close_bar()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self.next_requested.emit()
                else:
                    self.prev_requested.emit()
                return True
            if key == Qt.Key.Key_Up:
                self.prev_requested.emit()
                return True
            if key == Qt.Key.Key_Down:
                self.next_requested.emit()
                return True
        return super().eventFilter(watched, event)
