"""Isian password di DALAM jendela (overlay), sama dengan dialog buat grup / unblock peer.

    pw = PasswordDialog(host, "Import data", "This backup is encrypted. Enter its password.").exec()
    # pw: str, atau None bila dibatalkan (Cancel / Esc)

Kotak password punya tombol mata di sisi kanannya (di dalam kotak) untuk menampilkan atau
menyembunyikan teks. Gambar mata diambil dari folder supportfile: eye.png (password tersembunyi,
klik untuk menampilkan) dan eye_off.png (opsional, password terlihat; bila tidak ada, eye.png
dipakai untuk keduanya). Selama gambar belum ada, tombolnya memakai teks "Show" / "Hide".
"""
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QPushButton

from utils import icons as icons
from appearance import styles as _styles
from appearance import theme

from .crop_dialog import _OverlayDialog

MAX_PASSWORD_LEN = 256
EYE_ICON, EYE_OFF_ICON = "eye", "eye_off"


class PasswordDialog(_OverlayDialog):
    """confirm=True menambah kotak 'Confirm password' (untuk membuat password baru, mis. ekspor).
    allow_empty=True mengizinkan password kosong setelah peringatan (ekspor tanpa enkripsi).
    min_length: password yang lebih pendek diberi peringatan dulu; Confirm kedua tetap menerimanya.
    Semua peringatan tampil di dalam kartu ini, tidak ada kotak pesan atau jendela baru."""

    def __init__(self, host, title: str, message: str = "", confirm: bool = False, error: str = "",
                 allow_empty: bool = False, min_length: int = 0, card_width: int = 380):
        super().__init__(host, title, card_width=card_width)
        self._allow_empty = allow_empty
        self._min_length = min_length
        self._armed = None            # peringatan yang sudah ditampilkan; Confirm berikutnya menerima

        if message:
            self._layout.addWidget(self._label(message))

        self._pw = self._make_edit("Password")
        self._eye = QPushButton()
        self._eye.setCheckable(True)
        self._eye.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._eye.setCursor(Qt.CursorShape.PointingHandCursor)
        self._eye.toggled.connect(self._on_eye)
        inner = QHBoxLayout(self._pw)                 # tombol berada di dalam kotak, di kanan
        inner.setContentsMargins(0, 0, 6, 0)
        inner.addStretch(1)
        inner.addWidget(self._eye, 0, Qt.AlignmentFlag.AlignVCenter)
        self._layout.addWidget(self._pw)

        self._pw2 = None
        if confirm:
            self._pw2 = self._make_edit("Confirm password")
            self._layout.addWidget(self._pw2)

        self._notice = self._label(error, size=12, subtle=False)
        self._notice.setStyleSheet(f"background: transparent; color: {theme.status.failed}; font-size: 12px;")
        self._notice.setVisible(bool(error))
        self._layout.addWidget(self._notice)

        self._confirm_btn = self._add_buttons("Confirm")
        self._on_eye(False)

        self._pw.returnPressed.connect(self._enter_in_first)
        if self._pw2 is not None:
            self._pw2.returnPressed.connect(lambda: self._finish(True))

    # ------------------------------------------------------------------
    def _make_edit(self, placeholder: str) -> QLineEdit:
        edit = QLineEdit()
        edit.setEchoMode(QLineEdit.EchoMode.Password)
        edit.setMaxLength(MAX_PASSWORD_LEN)
        edit.setPlaceholderText(placeholder)
        edit.setStyleSheet(_styles.dialog_input(theme))
        edit.textChanged.connect(self._on_edited)
        return edit

    def _on_eye(self, visible: bool):
        """Tampilkan / sembunyikan teks pada semua kotak password."""
        mode = QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        for edit in (self._pw, self._pw2):
            if edit is not None:
                edit.setEchoMode(mode)
        icon = icons.icon(EYE_OFF_ICON if visible else EYE_ICON, 18, tint=self._text)
        if icon is None and visible:
            icon = icons.icon(EYE_ICON, 18, tint=self._text)
        if icon is not None:
            self._eye.setIcon(icon)
            self._eye.setIconSize(QSize(18, 18))
            self._eye.setText("")
            self._eye.setFixedSize(30, 24)
        else:
            self._eye.setIcon(QIcon())
            self._eye.setText("Hide" if visible else "Show")
            self._eye.setFixedSize(44, 24)
        self._eye.setToolTip("Hide password" if visible else "Show password")
        pressed = theme.dialog.input_focus
        self._eye.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; border-radius: 6px; padding: 0;"
            f" color: {self._subtle}; font-size: 11px; }}"
            f"QPushButton:hover {{ color: {self._text}; }}"
            f"QPushButton:checked {{ color: {self._text}; border: 1px solid {pressed}; }}")
        self._pw.setTextMargins(0, 0, self._eye.width() + 10, 0)

    # ------------------------------------------------------------------
    def _set_notice(self, text: str, arm=None):
        self._armed = arm
        self._notice.setText(text)
        self._notice.setVisible(bool(text))
        self._layout.invalidate()
        self._layout.activate()                        # hitung ulang sekarang, supaya kartu ikut menyusut/melebar
        self._center_card()

    def _on_edited(self, _text: str = ""):
        if self._notice.isVisible() or self._armed:
            self._set_notice("")

    def _enter_in_first(self):
        if self._pw2 is not None and not self._pw2.text():
            self._pw2.setFocus()
        else:
            self._finish(True)

    def _can_accept(self) -> bool:
        pw = self._pw.text()
        if self._pw2 is not None and pw != self._pw2.text():
            self._set_notice("The passwords do not match.")
            self._pw2.setFocus()
            return False
        if not pw:
            if not self._allow_empty:
                self._set_notice("Enter the password.")
                self._pw.setFocus()
                return False
            if self._armed == "empty":
                return True
            self._set_notice("No password: the file will NOT be encrypted and will contain your chats and "
                             "identity key in readable form. Press Confirm again to continue.", arm="empty")
            return False
        if len(pw) < self._min_length:
            if self._armed == "short":
                return True
            self._set_notice(f"This password has fewer than {self._min_length} characters and is easy to "
                             "guess. Press Confirm again to use it anyway.", arm="short")
            return False
        return True

    def _build_result(self):
        return self._pw.text()

    def _after_show(self):
        self._pw.setFocus()
