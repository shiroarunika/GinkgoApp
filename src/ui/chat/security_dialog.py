"""Popup keamanan di DALAM jendela aplikasi (gaya sama dengan Create Group), bukan kotak pesan Windows.

    answer = SecurityDialog(host, "Identity key changed", "...", old=("Old key (trusted)", fp),
                            new=("New key (not trusted)", fp2), trust_text="Trust new key").exec()
    # answer: "trust" | "block" | None  (None = Later, Esc, atau jendela ditutup)

Enter sengaja tidak memilih apa pun, supaya kunci/IP baru tidak pernah diterima tanpa sengaja.
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QVBoxLayout

from appearance import styles as _styles
from appearance import theme

from .crop_dialog import _OverlayDialog

CARD_WIDTH = 440


class SecurityDialog(_OverlayDialog):
    def __init__(self, host, title: str, message: str, old=None, new=None,
                 warning: str = "", trust_text: str = ""):
        """old / new : (label, nilai) yang ditampilkan sebagai kartu; None = tanpa kartu.
        trust_text : teks tombol terima; kosong = hanya Later dan Block."""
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
            # Ada peringatan penyamaran: tombol terima tidak disorot, supaya tidak diklik refleks.
            row.addWidget(self._button(trust_text, "normal" if warning else "primary", "trust"))
        self._layout.addSpacing(4)
        self._layout.addLayout(row)
        self._answer = None

    def _value_card(self, caption: str, value: str) -> QFrame:
        card = QFrame()
        card.setObjectName("securityValueCard")
        card.setStyleSheet(
            f"QFrame#securityValueCard {{ background-color: {theme.dialog.input_background};"
            f" border: 1px solid {theme.border.divider}; border-radius: 14px; }}")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(2)
        lay.addWidget(self._label(caption, size=11))
        text = self._label(value or "-", size=13, subtle=False, bold=True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)   # bisa disalin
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
