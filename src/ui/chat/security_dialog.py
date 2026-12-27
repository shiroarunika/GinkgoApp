from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from appearance import qfont, theme
from appearance import styles as _styles

from .crop_dialog import _OverlayDialog

CARD_WIDTH = 440


class SecurityDialog(_OverlayDialog):
    def __init__(self, host, title: str, message: str, old=None, new=None,
                 warning: str = "", trust_text: str = ""):
        super().__init__(host, title, card_width=CARD_WIDTH)
        self._layout.addWidget(self._label(message, size=13, subtle=False))
        for item in (old, new):
            if item is not None:
                self._layout.addWidget(self._value_card(*item))
        if warning:
            label = self._label(warning, size=12, subtle=False, bold=True)
            label.setStyleSheet(label.styleSheet() + f" color: {theme.status.failed};")
            self._layout.addWidget(label)

        row = QHBoxLayout()
        row.addWidget(self._button("Block", "danger", "block"))
        row.addStretch(1)
        row.addWidget(self._button("Later", "normal", None))
        if trust_text:
            row.addWidget(self._button(trust_text, "normal" if warning else "primary", "trust"))
        self._layout.addSpacing(4)
        self._layout.addLayout(row)
        self._answer = None

    def _value_card(self, caption: str, value: str, badge: str = "") -> QFrame:
        card = QFrame()
        card.setObjectName("securityValueCard")
        card.setStyleSheet(
            f"QFrame#securityValueCard {{ background-color: {theme.dialog.input_background};"
            f" border: 1px solid {theme.border.divider}; border-radius: 14px; }}")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(2)
        if badge:
            head = QHBoxLayout()
            head.setContentsMargins(0, 0, 0, 0)
            head.setSpacing(8)
            head.addWidget(self._label(caption, size=11))
            pill = QLabel(badge)
            pill.setTextFormat(Qt.TextFormat.PlainText)
            pill.setStyleSheet(
                f"background-color: {theme.dialog_button.primary_background};"
                f" color: {theme.dialog_button.primary_text};"
                " border: none; border-radius: 7px; padding: 1px 7px; font-size: 10px; font-weight: 600;"
            )
            head.addWidget(pill)
            head.addStretch(1)
            lay.addLayout(head)
        else:
            lay.addWidget(self._label(caption, size=11))
        text = self._label(value or "-", size=13, subtle=False, bold=True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(text)
        return card

    def _button(self, text: str, kind: str, value) -> QPushButton:
        btn = QPushButton(text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(_styles.dialog_button(theme, kind))
        btn.clicked.connect(lambda _=False, v=value: self._pick(v))
        return btn

    def _pick(self, value):
        self._answer = value
        self._finish(True)

    def _build_result(self):
        return self._answer

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return
        super().keyPressEvent(event)


class IdChangedDialog(_OverlayDialog):

    def __init__(self, host, *, username: str, avatar_pixmap=None, old_id: str, new_id: str,
                 fingerprint: str, ip_text: str, warning: str = ""):
        super().__init__(host, "Peer ID changed", card_width=470)
        self._answer = None

        peer_row = QHBoxLayout()
        peer_row.setContentsMargins(0, 0, 0, 2)
        peer_row.setSpacing(12)
        av = QLabel()
        av.setFixedSize(44, 44)
        av.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if avatar_pixmap is not None and not avatar_pixmap.isNull():
            av.setPixmap(avatar_pixmap)
            av.setStyleSheet("background: transparent;")
        else:
            av.setText((username or "?")[:1].upper())
            av.setFont(qfont("SemiBold", 14))
            av.setStyleSheet(
                f"background-color: {theme.dialog_button.background}; color: {theme.dialog.text};"
                " border-radius: 22px;"
            )
        peer_row.addWidget(av)
        meta = QVBoxLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(2)
        meta.addWidget(self._label(username or old_id[:8], size=14, subtle=False, bold=True))
        meta.addWidget(self._label(f"Device IP: {ip_text or '-'}", size=11, subtle=True))
        peer_row.addLayout(meta, stretch=1)
        self._layout.addLayout(peer_row)

        self._layout.addWidget(self._label(
            "This device announced a new peer ID while using the same Ed25519 identity key. "
            "Until you decide, packets from the new ID are held.",
            size=12, subtle=False,
        ))
        self._layout.addWidget(SecurityDialog._value_card(self, "Old ID", old_id))
        self._layout.addWidget(SecurityDialog._value_card(self, "New ID", new_id))
        self._layout.addWidget(SecurityDialog._value_card(
            self, "Ed25519 fingerprint", fingerprint or "-", badge="Unchanged",
        ))
        if warning:
            w_lbl = self._label(warning, size=12, subtle=False, bold=True)
            w_lbl.setStyleSheet(w_lbl.styleSheet() + f" color: {theme.status.failed};")
            self._layout.addWidget(w_lbl)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self._btn("Block", "danger", "block"))
        row.addStretch(1)
        row.addWidget(self._btn("Keep Separate", "normal", "separate"))
        row.addWidget(self._btn("Update Identity", "normal" if warning else "primary", "update"))
        self._layout.addSpacing(4)
        self._layout.addLayout(row)

    def _btn(self, text: str, kind: str, value) -> QPushButton:
        btn = QPushButton(text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(_styles.dialog_button(theme, kind, padding="8px 12px"))
        btn.clicked.connect(lambda _=False, v=value: self._pick(v))
        return btn

    def _pick(self, value):
        self._answer = value
        self._finish(True)

    def _build_result(self):
        return self._answer

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return
        super().keyPressEvent(event)
