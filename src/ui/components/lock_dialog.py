"""Modal dialogs for Argon2id App Lock (unlock, enable, change, disable).

IMPORTANT: Must NOT import `appearance` or `config.reader` at module import time,
because AppLockDialog runs during early startup in main.py BEFORE vault.dat is
unlocked and BEFORE config.reader loads secrets.dat.
"""
from __future__ import annotations

import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout,
)

from core import vault_lock


def _ui_font(weight: str, size: int) -> QFont:
    if "appearance.fonts" in sys.modules:
        try:
            from appearance.fonts import qfont as _app_qfont
            return _app_qfont(weight, size)
        except Exception:
            pass
    w_map = {
        "Regular": QFont.Weight.Normal,
        "Medium": QFont.Weight.Medium,
        "SemiBold": QFont.Weight.DemiBold,
        "Bold": QFont.Weight.Bold,
    }
    f = QFont("Segoe UI", size)
    f.setWeight(w_map.get(weight, QFont.Weight.Normal))
    return f


def _palette() -> dict[str, str]:
    if "appearance.theme" in sys.modules:
        try:
            from appearance.theme import theme as _app_theme
            return {
                "bg": _app_theme.dialog.background,
                "fg": _app_theme.text.primary,
                "fg_sec": _app_theme.text.secondary,
                "in_bg": _app_theme.dialog.input_background,
                "in_bd": _app_theme.dialog.input_border,
                "in_fc": _app_theme.dialog.input_focus,
                "btn_bg": _app_theme.dialog_button.background,
                "btn_hv": _app_theme.topbar.hover,
                "pri_bg": _app_theme.dialog_button.primary_background,
                "pri_fg": _app_theme.dialog_button.primary_text,
                "pri_hv": _app_theme.dialog_button.primary_hover,
            }
        except Exception:
            pass
    return {
        "bg": "#1B1E24",
        "fg": "#F0F2F5",
        "fg_sec": "#9AA3B2",
        "in_bg": "#13161B",
        "in_bd": "#303642",
        "in_fc": "#4C8BF5",
        "btn_bg": "#262B34",
        "btn_hv": "#313844",
        "pri_bg": "#3B7DDD",
        "pri_fg": "#FFFFFF",
        "pri_hv": "#4D8CE8",
    }


def _dialog_style() -> str:
    p = _palette()
    return (
        f"QDialog {{ background-color: {p['bg']}; color: {p['fg']}; }}"
        f"QLabel {{ color: {p['fg']}; background: transparent; }}"
        f"QLineEdit {{ background-color: {p['in_bg']}; color: {p['fg']};"
        f" border: 1px solid {p['in_bd']}; border-radius: 8px; padding: 8px 12px; }}"
        f"QLineEdit:focus {{ border-color: {p['in_fc']}; }}"
        f"QPushButton {{ background-color: {p['btn_bg']}; color: {p['fg']};"
        f" border: 1px solid {p['in_bd']}; border-radius: 8px; padding: 8px 16px; }}"
        f"QPushButton:hover {{ background-color: {p['btn_hv']}; }}"
        f"QPushButton#primaryBtn {{ background-color: {p['pri_bg']};"
        f" color: {p['pri_fg']}; border: none; }}"
        f"QPushButton#primaryBtn:hover {{ background-color: {p['pri_hv']}; }}"
    )


class AppLockDialog(QDialog):
    """Prompt for the Argon2id passphrase to unlock vault.dat (startup or session resume)."""

    def __init__(self, *, reason: str = "Unlock Ginkgo App", allow_cancel: bool = True, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Ginkgo App — Unlock")
        self.setModal(True)
        self.setFixedWidth(400)
        self.setWindowFlags(
            self.windowFlags()
            & ~Qt.WindowType.WindowContextHelpButtonHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setStyleSheet(_dialog_style())

        self.unlocked_blob: bytes | None = None
        self.passphrase: str = ""
        self._attempts = 0

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(12)

        title = QLabel(reason)
        title.setFont(_ui_font("SemiBold", 13))
        lay.addWidget(title)

        desc = QLabel(
            "Enter your Argon2id app lock passphrase to decrypt the local vault. "
            "No chat history, identity keys, or network services load until unlocked."
        )
        desc.setWordWrap(True)
        desc.setFont(_ui_font("Regular", 9))
        desc.setStyleSheet(f"color: {_palette()['fg_sec']};")
        lay.addWidget(desc)

        self._input = QLineEdit()
        self._input.setEchoMode(QLineEdit.EchoMode.Password)
        self._input.setPlaceholderText("Passphrase")
        self._input.setFont(_ui_font("Regular", 10))
        self._input.returnPressed.connect(self._on_unlock)
        lay.addWidget(self._input)

        self._err = QLabel("")
        self._err.setObjectName("errBanner")
        self._err.setWordWrap(True)
        self._err.setFont(_ui_font("Medium", 9))
        self._err.setStyleSheet(
            "QLabel#errBanner { color: #FF7B7B; background-color: rgba(224, 82, 82, 0.16);"
            " border: 1px solid #E05252; border-radius: 8px; padding: 8px 10px; }"
        )
        self._err.hide()
        lay.addWidget(self._err)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        if allow_cancel:
            self._btn_cancel = QPushButton("Exit" if parent is None else "Cancel")
            self._btn_cancel.setAutoDefault(False)
            self._btn_cancel.setDefault(False)
            self._btn_cancel.setFont(_ui_font("Medium", 9))
            self._btn_cancel.clicked.connect(self.reject)
            btn_row.addWidget(self._btn_cancel)
        self._btn_ok = QPushButton("Unlock")
        self._btn_ok.setObjectName("primaryBtn")
        self._btn_ok.setAutoDefault(False)
        self._btn_ok.setDefault(False)
        self._btn_ok.setFont(_ui_font("SemiBold", 9))
        self._btn_ok.clicked.connect(self._on_unlock)
        btn_row.addWidget(self._btn_ok)
        lay.addLayout(btn_row)

        self._input.setFocus()

    def _show_error(self, msg: str):
        self._err.setText(msg)
        self._err.show()
        self.adjustSize()

    def _on_unlock(self):
        pw = self._input.text()
        if not pw:
            self._show_error("Please enter your passphrase.")
            return
        self._err.hide()
        self._btn_ok.setEnabled(False)
        self._btn_ok.setText("Verifying...")
        try:
            self.unlocked_blob = vault_lock.verify_current_vault(pw)
            self.passphrase = pw
            self._input.clear()
            self.accept()
        except vault_lock.WrongPassphraseError:
            self._attempts += 1
            self._show_error(f"Incorrect passphrase (attempt {self._attempts}). Please try again.")
            self._input.selectAll()
            self._input.setFocus()
        except vault_lock.VaultLockError as exc:
            self._show_error(str(exc))
        finally:
            self._btn_ok.setEnabled(True)
            self._btn_ok.setText("Unlock")


class SetupAppLockDialog(QDialog):
    """Enable, change, or disable the Argon2id App Lock passphrase."""

    def __init__(self, mode: str = "enable", parent=None):
        """mode: 'enable' | 'change' | 'disable' | 'confirm'"""
        super().__init__(parent)
        self._mode = mode
        titles = {
            "enable": "Enable App Lock (Argon2id)",
            "change": "Change App Lock Passphrase",
            "disable": "Disable App Lock",
            "confirm": "Confirm Vault Passphrase",
        }
        self.setWindowTitle(titles.get(mode, "App Lock"))
        self.setModal(True)
        self.setFixedWidth(420)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)
        self.setStyleSheet(_dialog_style())

        self.old_passphrase: str = ""
        self.new_passphrase: str = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(10)

        head = QLabel(titles.get(mode, "App Lock"))
        head.setFont(_ui_font("SemiBold", 12))
        lay.addWidget(head)

        if mode == "enable":
            sub_text = (
                "Your vault key will be wrapped with Argon2id (64 MiB) + ChaCha20-Poly1305. "
                "You will be asked for this passphrase every time Ginkgo App starts or after Windows unlocks. "
                "There is no recovery if forgotten."
            )
        elif mode == "change":
            sub_text = "Enter your current passphrase and choose a new passphrase (at least 8 characters)."
        elif mode == "disable":
            sub_text = "Enter your current passphrase to remove Argon2id app lock protection from vault.dat."
        else:
            sub_text = "Enter your current Argon2id passphrase to re-wrap vault.dat after this operation."

        sub = QLabel(sub_text)
        sub.setWordWrap(True)
        sub.setFont(_ui_font("Regular", 9))
        sub.setStyleSheet(f"color: {_palette()['fg_sec']};")
        lay.addWidget(sub)

        self._old_edit = None
        self._new_edit = None
        self._confirm_edit = None

        if mode in ("change", "disable", "confirm"):
            lbl = QLabel("Current passphrase")
            lbl.setFont(_ui_font("Medium", 9))
            lay.addWidget(lbl)
            self._old_edit = QLineEdit()
            self._old_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self._old_edit.setFont(_ui_font("Regular", 10))
            lay.addWidget(self._old_edit)

        if mode in ("enable", "change"):
            lbl = QLabel("New passphrase (min. 8 characters)")
            lbl.setFont(_ui_font("Medium", 9))
            lay.addWidget(lbl)
            self._new_edit = QLineEdit()
            self._new_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self._new_edit.setFont(_ui_font("Regular", 10))
            lay.addWidget(self._new_edit)

            lbl2 = QLabel("Confirm new passphrase")
            lbl2.setFont(_ui_font("Medium", 9))
            lay.addWidget(lbl2)
            self._confirm_edit = QLineEdit()
            self._confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self._confirm_edit.setFont(_ui_font("Regular", 10))
            self._confirm_edit.returnPressed.connect(self._on_submit)
            lay.addWidget(self._confirm_edit)
        elif self._old_edit is not None:
            self._old_edit.returnPressed.connect(self._on_submit)

        self._err = QLabel("")
        self._err.setObjectName("errBanner")
        self._err.setWordWrap(True)
        self._err.setFont(_ui_font("Medium", 9))
        self._err.setStyleSheet(
            "QLabel#errBanner { color: #FF7B7B; background-color: rgba(224, 82, 82, 0.16);"
            " border: 1px solid #E05252; border-radius: 8px; padding: 8px 10px; }"
        )
        self._err.hide()
        lay.addWidget(self._err)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.setAutoDefault(False)
        cancel.setDefault(False)
        cancel.setFont(_ui_font("Medium", 9))
        cancel.clicked.connect(self.reject)
        btn_row.addWidget(cancel)

        ok_label = {
            "enable": "Enable Lock",
            "change": "Update Passphrase",
            "disable": "Disable Lock",
            "confirm": "Confirm",
        }.get(mode, "OK")
        self._ok = QPushButton(ok_label)
        self._ok.setObjectName("primaryBtn")
        self._ok.setAutoDefault(False)
        self._ok.setDefault(False)
        self._ok.setFont(_ui_font("SemiBold", 9))
        self._ok.clicked.connect(self._on_submit)
        btn_row.addWidget(self._ok)
        lay.addLayout(btn_row)

        if self._old_edit is not None:
            self._old_edit.setFocus()
        elif self._new_edit is not None:
            self._new_edit.setFocus()

    def _show_error(self, msg: str):
        self._err.setText(msg)
        self._err.show()
        self.adjustSize()

    def _on_submit(self):
        self._err.hide()
        old_pw = self._old_edit.text() if self._old_edit is not None else ""
        new_pw = self._new_edit.text() if self._new_edit is not None else ""
        confirm_pw = self._confirm_edit.text() if self._confirm_edit is not None else ""

        if self._mode in ("change", "disable", "confirm"):
            if not old_pw:
                self._show_error("Enter your current passphrase.")
                return
            self._ok.setEnabled(False)
            try:
                vault_lock.verify_current_vault(old_pw)
            except vault_lock.WrongPassphraseError:
                self._show_error("Current passphrase is incorrect. Please try again.")
                self._old_edit.selectAll()
                self._old_edit.setFocus()
                return
            except vault_lock.VaultLockError as exc:
                self._show_error(str(exc))
                return
            finally:
                self._ok.setEnabled(True)
        if self._mode in ("enable", "change"):
            if len(new_pw) < vault_lock.MIN_PASSPHRASE_LEN:
                self._show_error(f"Passphrase must be at least {vault_lock.MIN_PASSPHRASE_LEN} characters.")
                return
            if new_pw != confirm_pw:
                self._show_error("Passphrases do not match.")
                return

        self.old_passphrase = old_pw
        self.new_passphrase = new_pw
        self.accept()
