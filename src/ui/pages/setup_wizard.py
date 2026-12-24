"""First-run Setup Wizard shown inside MainWindow when secrets.dat does not exist yet."""
from __future__ import annotations

import html
import os

from PySide6.QtCore import QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QRadioButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)

from appearance import qfont, resource_path, scrollbar_stylesheet, theme
from appearance import styles as _styles
from config import reader as configreader
from core import firewall
from data import data_transfer, userdata
from networking.shared import list_local_ipv4_interfaces
from ui.chat.crop_dialog import CropDialog
from ui.components.toggle_switch import ToggleSwitch
from ui.pages.settings_widgets import make_android_card, restart_application
from utils import icons

SECURITY_PRESETS = {
    "low": {
        "title": "Low",
        "desc": (
            "Use this for trusted network ex. Private company one network. "
            "File and message are encrypted, but your identity can be spoofed by the others"
        ),
        "bullets": (
            "Ed25519 key change warnings OFF  ·  Auto-download files ON  ·  "
            "IP roaming ON  ·  UDP broadcast ON  ·  Forward Secrecy OFF  ·  Open UNC confirmation OFF"
        ),
    },
    "medium": {
        "title": "Medium",
        "desc": "Use this for trusted network but not public area. Your identity are safe",
        "bullets": (
            "Ed25519 signature & key change warnings ON  ·  Auto-download files ON  ·  "
            "IP roaming ON  ·  UDP broadcast ON  ·  Forward Secrecy OFF  ·  Open UNC confirmation OFF"
        ),
    },
    "high": {
        "title": "High",
        "desc": (
            "The app will block any spoofing, changed IP, Changed ID, Changed ID Key, "
            "and your file encrypted with random key for a session"
        ),
        "bullets": (
            "Strict identity & IP warnings ON  ·  Auto-download files OFF  ·  IP roaming OFF  ·  "
            "UDP broadcast OFF  ·  Allow search from broadcast OFF  ·  Forward Secrecy ON  ·  "
            "Open UNC confirmation ON"
        ),
    },
}

UNC_MODES = [("Off", "off"), ("Ask before opening", "ask"), ("Auto open", "always")]
QUICK_REPLY_MODES = [
    ("Off", "off"),
    ("Always", "always"),
    ("Urgent only", "urgent"),
    ("Toast reply", "toast"),
]


class _Worker(QThread):
    finished_ok = Signal(object)
    finished_err = Signal(object)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            self.finished_ok.emit(self._fn())
        except Exception as exc:
            self.finished_err.emit(exc)


def _circular_pixmap(image: QImage, size: int) -> QPixmap:
    scaled = image.scaled(
        size, size, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addEllipse(0, 0, size, size)
    p.setClipPath(path)
    x = (size - scaled.width()) // 2
    y = (size - scaled.height()) // 2
    p.drawImage(x, y, scaled)
    p.end()
    return out


class _OptionCard(QFrame):
    """Clickable selectable option card styled to match Ginkgo settings cards."""
    toggled = Signal(bool)

    def __init__(self, title: str, subtitle: str = "", extra: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("setupOptionCard")
        self._checked = False
        self._group: _OptionCardGroup | None = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(4)

        lbl_title = QLabel(title)
        lbl_title.setFont(qfont("SemiBold", 11))
        lbl_title.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        lbl_title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        lay.addWidget(lbl_title)

        if subtitle:
            lbl_sub = QLabel(subtitle)
            lbl_sub.setFont(qfont("Regular", 9))
            lbl_sub.setWordWrap(True)
            lbl_sub.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
            lbl_sub.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            lay.addWidget(lbl_sub)

        if extra:
            lbl_ex = QLabel(extra)
            lbl_ex.setFont(qfont("Regular", 8))
            lbl_ex.setWordWrap(True)
            lbl_ex.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
            lbl_ex.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            lay.addWidget(lbl_ex)

        self._update_style()

    def setChecked(self, checked: bool):
        checked = bool(checked)
        if checked and self._group is not None:
            for other in self._group.cards:
                if other is not self and other._checked:
                    other._checked = False
                    other._update_style()
                    other.toggled.emit(False)
        if self._checked == checked:
            return
        self._checked = checked
        self._update_style()
        self.toggled.emit(checked)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setChecked(True)
        super().mousePressEvent(event)

    def _update_style(self):
        accent = theme.accent.link
        border = accent if self._checked else theme.dialog.input_border
        bg = theme.settings_button.pressed if self._checked else theme.popup.background
        bw = 2 if self._checked else 1
        self.setStyleSheet(
            f"QFrame#setupOptionCard {{ background-color: {bg}; border: {bw}px solid {border};"
            f" border-radius: 14px; }}"
            f"QFrame#setupOptionCard:hover {{ border-color: {accent}; }}"
        )


class _OptionCardGroup:
    """Exclusive selection group for _OptionCard widgets."""

    def __init__(self):
        self.cards: list[_OptionCard] = []

    def addButton(self, card: _OptionCard):
        card._group = self
        self.cards.append(card)


class SetupWizard(QWidget):
    """Full-window solid-background first-run setup wizard inside MainWindow."""

    PAGE_WELCOME = 0
    PAGE_IMPORT = 1
    PAGE_PROFILE = 2
    PAGE_SECURITY = 3
    PAGE_NETWORK = 4
    PAGE_PERSONALIZE = 5
    PAGE_FINISH = 6

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("setupWizardRoot")
        self.setStyleSheet(
            f"QWidget#setupWizardRoot {{ background-color: {theme.window.background}; }}"
            f"QLabel {{ color: {theme.text.primary}; background: transparent; }}"
            f"QRadioButton {{ color: {theme.text.primary}; background: transparent; spacing: 8px; }}"
            f"QComboBox {{ background-color: {theme.dialog.input_background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.dialog.input_border}; border-radius: 8px; padding: 6px 10px; }}"
        )

        self._workers: set[_Worker] = set()
        self._closing = False
        self._welcome_choice = "new"
        self._security_level = "medium"
        self._cropped_avatar: QImage | None = None
        self._import_staged = False
        self._import_summary_text = ""
        self._selected_ip = ""
        self._ifaces: list[dict] = []
        self._net_checked = False
        self._net_scan_busy = False
        self._net_probe_busy = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._stack = QStackedWidget()
        outer.addWidget(self._stack, stretch=1)

        self._stack.addWidget(self._build_welcome_page())      # 0
        self._stack.addWidget(self._build_import_page())       # 1
        self._stack.addWidget(self._build_profile_page())      # 2
        self._stack.addWidget(self._build_security_page())     # 3
        self._stack.addWidget(self._build_network_page())      # 4
        self._stack.addWidget(self._build_personalize_page())  # 5
        self._stack.addWidget(self._build_finish_page())       # 6

        self._stack.setCurrentIndex(self.PAGE_WELCOME)

    # ------------------------------------------------------------------
    # Helpers
    def _wrap_scroll(self, max_width: int = 540):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet(
            f"QScrollArea {{ background-color: {theme.window.background}; border: none; }}"
            + scrollbar_stylesheet()
        )
        host = QWidget()
        host.setStyleSheet(f"background-color: {theme.window.background};")
        outer = QHBoxLayout(host)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.addStretch(1)

        inner = QWidget()
        inner.setMaximumWidth(max_width)
        inner.setMinimumWidth(min(440, max_width))
        col = QVBoxLayout(inner)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(14)
        outer.addWidget(inner, stretch=1)
        outer.addStretch(1)

        scroll.setWidget(host)
        return scroll, col

    def _btn(self, text: str, kind: str = "normal", back_icon: bool = False) -> QPushButton:
        btn = QPushButton(("  " + text) if back_icon else text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFont(qfont("SemiBold", 10))
        btn.setMinimumHeight(40)
        btn.setStyleSheet(_styles.dialog_button(theme, kind, radius=10, padding="10px 24px"))
        if back_icon:
            ic = icons.icon("exit_setting", 16, tint=theme.text.primary)
            if ic is not None:
                btn.setIcon(ic)
                btn.setIconSize(QSize(16, 16))
            else:
                btn.setText("← " + text)
        return btn

    def _nav_bar(self, on_back=None, next_text: str = "Continue", on_next=None):
        row = QHBoxLayout()
        row.setContentsMargins(0, 12, 0, 0)
        btn_back = None
        if on_back is not None:
            btn_back = self._btn("Back", "normal", back_icon=True)
            btn_back.clicked.connect(on_back)
            row.addWidget(btn_back)
        row.addStretch(1)
        btn_next = self._btn(next_text, "primary")
        if on_next is not None:
            btn_next.clicked.connect(on_next)
        row.addWidget(btn_next)
        return row, btn_back, btn_next

    def _title(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setFont(qfont("Bold", 16))
        return lbl

    def _subtitle(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setFont(qfont("Regular", 9))
        lbl.setWordWrap(True)
        lbl.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        return lbl

    def _run_bg(self, fn, on_ok, on_err=None):
        w = _Worker(fn, self)
        self._workers.add(w)

        def _ok(res):
            if not self._closing:
                on_ok(res)

        def _err(exc):
            if not self._closing and on_err:
                on_err(exc)

        w.finished_ok.connect(_ok)
        w.finished_err.connect(_err)
        w.finished.connect(lambda w=w: self._workers.discard(w))
        w.finished.connect(w.deleteLater)
        w.start()

    def stop_workers(self, timeout_ms: int = 4000):
        self._closing = True
        for w in list(self._workers):
            try:
                if w.isRunning():
                    w.wait(timeout_ms)
            except RuntimeError:
                pass
        self._workers.clear()

    def closeEvent(self, event):
        self.stop_workers()
        super().closeEvent(event)

    def _finish_and_restart(self):
        self.stop_workers()
        os.environ.pop("GINKGO_SETUP_MODE", None)
        restart_application()

    # ------------------------------------------------------------------
    # Page 0: Welcome to Ginkgo
    def _build_welcome_page(self) -> QWidget:
        scroll, col = self._wrap_scroll(480)
        col.addStretch(1)

        logo_lbl = QLabel()
        logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo_path = resource_path("assets/icons/icon_logo.png")
        if os.path.exists(logo_path):
            pix = QPixmap(logo_path).scaled(
                96, 96, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            logo_lbl.setPixmap(pix)
            col.addWidget(logo_lbl)

        title = QLabel("Welcome to Ginkgo")
        title.setFont(qfont("Bold", 20))
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        col.addWidget(title)

        sub = self._subtitle("Choose how you want to set up Ginkgo on this computer.")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        col.addWidget(sub)
        col.addSpacing(8)

        self._welcome_group = _OptionCardGroup()

        self.btn_opt_import = _OptionCard(
            "Import backup data",
            "Restore your identity, contacts, chat history, and settings from a .ginkgobak or .zip backup.",
        )
        self.btn_opt_new = _OptionCard(
            "Setup new user",
            "Create a new identity, configure security level, check your network, and personalize Ginkgo.",
        )
        self._welcome_group.addButton(self.btn_opt_import)
        self._welcome_group.addButton(self.btn_opt_new)
        self.btn_opt_new.setChecked(True)

        self.btn_opt_import.toggled.connect(lambda c: self._set_welcome_choice("import") if c else None)
        self.btn_opt_new.toggled.connect(lambda c: self._set_welcome_choice("new") if c else None)

        col.addWidget(self.btn_opt_import)
        col.addWidget(self.btn_opt_new)

        nav, _, _ = self._nav_bar(on_back=None, next_text="Continue", on_next=self._on_welcome_continue)
        col.addLayout(nav)
        col.addStretch(1)
        return scroll

    def _set_welcome_choice(self, choice: str):
        self._welcome_choice = choice

    def _discard_staged_import(self):
        if self._import_staged:
            self._import_staged = False
            self.btn_import_continue.setEnabled(False)
            try:
                data_transfer.discard_pending_import()
            except Exception:
                pass

    def _on_welcome_continue(self):
        if self._welcome_choice == "import":
            self._stack.setCurrentIndex(self.PAGE_IMPORT)
        else:
            self._discard_staged_import()
            self._stack.setCurrentIndex(self.PAGE_PROFILE)

    # ------------------------------------------------------------------
    # Page 1: Import Backup
    def _build_import_page(self) -> QWidget:
        scroll, col = self._wrap_scroll(520)
        col.addStretch(1)
        col.addWidget(self._title("Import Backup Data"))
        col.addWidget(self._subtitle(
            "Select a Ginkgo backup file (.ginkgobak or .zip) to restore your data."
        ))

        card = make_android_card()
        clay = QVBoxLayout(card)
        clay.setContentsMargins(16, 14, 16, 14)
        clay.setSpacing(10)

        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        self.edit_backup_path = QLineEdit()
        self.edit_backup_path.setPlaceholderText("Select .ginkgobak or .zip file...")
        self.edit_backup_path.setStyleSheet(_styles.dialog_input(theme))
        self.edit_backup_path.setMinimumHeight(40)
        self.edit_backup_path.textChanged.connect(self._on_backup_path_changed)
        path_row.addWidget(self.edit_backup_path, stretch=1)

        self.btn_browse_backup = self._btn("Browse", "normal")
        self.btn_browse_backup.clicked.connect(self._browse_backup)
        path_row.addWidget(self.btn_browse_backup)
        clay.addLayout(path_row)

        self.box_backup_pw = QWidget()
        self.box_backup_pw.setStyleSheet("background: transparent;")
        pw_lay = QVBoxLayout(self.box_backup_pw)
        pw_lay.setContentsMargins(0, 4, 0, 0)
        pw_lay.setSpacing(4)
        lbl_pw = QLabel("Backup password")
        lbl_pw.setFont(qfont("SemiBold", 9))
        pw_lay.addWidget(lbl_pw)
        self.edit_backup_pw = QLineEdit()
        self.edit_backup_pw.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_backup_pw.setPlaceholderText("Enter password for encrypted .ginkgobak")
        self.edit_backup_pw.setStyleSheet(_styles.dialog_input(theme))
        self.edit_backup_pw.setMinimumHeight(40)
        pw_lay.addWidget(self.edit_backup_pw)
        self.box_backup_pw.hide()
        clay.addWidget(self.box_backup_pw)

        imp_row = QHBoxLayout()
        self.btn_do_import = self._btn("Import", "primary")
        self.btn_do_import.clicked.connect(self._run_import_backup)
        imp_row.addWidget(self.btn_do_import)
        imp_row.addStretch(1)
        clay.addLayout(imp_row)

        self.lbl_import_status = self._subtitle("")
        clay.addWidget(self.lbl_import_status)

        col.addWidget(card)

        def _go_back_welcome():
            self.edit_backup_pw.clear()
            self._discard_staged_import()
            self._stack.setCurrentIndex(self.PAGE_WELCOME)

        nav, self.btn_import_back, self.btn_import_continue = self._nav_bar(
            on_back=_go_back_welcome,
            next_text="Continue",
            on_next=self._on_import_continue,
        )
        self.btn_import_continue.setEnabled(False)
        col.addLayout(nav)
        col.addStretch(1)
        return scroll

    def _browse_backup(self):
        start_dir = os.path.expanduser("~")
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Ginkgo Backup", start_dir,
            "Ginkgo backup (*.ginkgobak *.zip);;All files (*)",
        )
        if path:
            self.edit_backup_path.setText(path)

    def _on_backup_path_changed(self, text: str):
        path = text.strip()
        self._discard_staged_import()
        self.btn_import_continue.setEnabled(False)
        self.lbl_import_status.setText("")
        is_enc = False
        if path and not path.startswith("\\\\") and not path.startswith("//"):
            if path.lower().endswith(data_transfer.EXT_ENCRYPTED):
                is_enc = True
            elif os.path.isfile(path):
                try:
                    is_enc = data_transfer.detect_format(path) == "encrypted"
                except Exception:
                    is_enc = False
        self.box_backup_pw.setVisible(is_enc)
        if is_enc:
            self.edit_backup_pw.setFocus()

    def _run_import_backup(self):
        path = self.edit_backup_path.text().strip()
        if not path or path.startswith("\\\\") or path.startswith("//") or not os.path.isfile(path):
            self.lbl_import_status.setText("Please choose a valid local .ginkgobak or .zip file.")
            return
        password = self.edit_backup_pw.text() if self.box_backup_pw.isVisible() else ""
        self.edit_backup_pw.clear()
        self.btn_do_import.setEnabled(False)
        self.btn_import_continue.setEnabled(False)
        self.edit_backup_path.setEnabled(False)
        self.btn_browse_backup.setEnabled(False)
        if self.btn_import_back is not None:
            self.btn_import_back.setEnabled(False)
        self.lbl_import_status.setText("Opening and preparing backup...")

        def _job():
            with data_transfer.Archive(path, password) as arc:
                info = dict(arc.info)
                arc.stage()
                return info

        def _restore_inputs():
            self.btn_do_import.setEnabled(True)
            self.edit_backup_path.setEnabled(True)
            self.btn_browse_backup.setEnabled(True)
            if self.btn_import_back is not None:
                self.btn_import_back.setEnabled(True)

        def _ok(info):
            _restore_inputs()
            self._import_staged = True
            self.btn_import_continue.setEnabled(True)
            parts = [f"{info.get('files', 0)} file(s)"]
            if info.get("identity"):
                parts.append("identity")
            if info.get("contacts"):
                parts.append("contacts")
            if info.get("chats"):
                parts.append(f"{info['chats']} chat(s)")
            self._import_summary_text = ", ".join(parts)
            self.lbl_import_status.setStyleSheet(f"color: {theme.status.delivered}; background: transparent;")
            self.lbl_import_status.setText(
                f"Backup ready ({self._import_summary_text}). Click Continue to apply and restart Ginkgo."
            )

        def _err(exc):
            _restore_inputs()
            self._import_staged = False
            self.btn_import_continue.setEnabled(False)
            self.lbl_import_status.setStyleSheet(f"color: {theme.status.failed}; background: transparent;")
            self.lbl_import_status.setText(str(exc))

        self._run_bg(_job, _ok, _err)

    def _on_import_continue(self):
        if not self._import_staged:
            return
        self.btn_import_continue.setEnabled(False)
        self.btn_do_import.setEnabled(False)
        self.lbl_import_status.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        self.lbl_import_status.setText("Applying backup and restarting Ginkgo...")
        QTimer.singleShot(600, self, self._finish_and_restart)

    # ------------------------------------------------------------------
    # Page 2: Setup New User — Profile & Username
    def _build_profile_page(self) -> QWidget:
        scroll, col = self._wrap_scroll(460)
        col.addStretch(1)

        title = self._title("Profile & Username")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        col.addWidget(title)

        sub = self._subtitle("Set your display name and optional profile picture.")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        col.addWidget(sub)
        col.addSpacing(10)

        avatar_row = QHBoxLayout()
        avatar_row.addStretch(1)
        self.lbl_avatar_preview = QLabel()
        self.lbl_avatar_preview.setFixedSize(108, 108)
        self.lbl_avatar_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_avatar_preview.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lbl_avatar_preview.mousePressEvent = lambda _ev: self._pick_avatar()
        avatar_row.addWidget(self.lbl_avatar_preview)
        avatar_row.addStretch(1)
        col.addLayout(avatar_row)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_pick = self._btn("Choose Profile Photo", "normal")
        btn_pick.clicked.connect(self._pick_avatar)
        btn_row.addWidget(btn_pick)
        btn_row.addStretch(1)
        col.addLayout(btn_row)
        col.addSpacing(8)

        lbl_name = QLabel("Username")
        lbl_name.setFont(qfont("SemiBold", 10))
        col.addWidget(lbl_name)
        self.edit_username = QLineEdit(configreader.username)
        self.edit_username.setPlaceholderText("Enter your display name")
        self.edit_username.setMaxLength(48)
        self.edit_username.setFont(qfont("Regular", 11))
        self.edit_username.setMinimumHeight(42)
        self.edit_username.setStyleSheet(_styles.dialog_input(theme))
        self.edit_username.textChanged.connect(lambda _t: self._refresh_avatar_preview())
        col.addWidget(self.edit_username)
        col.addSpacing(10)

        nav, _, _ = self._nav_bar(
            on_back=lambda: self._stack.setCurrentIndex(self.PAGE_WELCOME),
            next_text="Continue",
            on_next=self._on_profile_continue,
        )
        col.addLayout(nav)
        col.addStretch(1)
        self._refresh_avatar_preview()
        return scroll

    def _refresh_avatar_preview(self):
        if self._cropped_avatar is not None and not self._cropped_avatar.isNull():
            self.lbl_avatar_preview.setPixmap(_circular_pixmap(self._cropped_avatar, 108))
            self.lbl_avatar_preview.setStyleSheet("background: transparent;")
        else:
            name = (self.edit_username.text().strip() or "G")[:1].upper()
            self.lbl_avatar_preview.setPixmap(QPixmap())
            self.lbl_avatar_preview.setText(name)
            self.lbl_avatar_preview.setFont(qfont("Bold", 32))
            self.lbl_avatar_preview.setStyleSheet(
                f"background-color: {theme.settings_button.pressed}; color: {theme.text.primary};"
                " border-radius: 54px;"
            )

    def _pick_avatar(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Profile Photo", os.path.expanduser("~"),
            "Images (*.png *.jpg *.jpeg *.webp *.bmp);;All files (*)",
        )
        if not path:
            return
        from ui.chat.crop_dialog import load_image_for_crop
        try:
            img = load_image_for_crop(path)
        except Exception:
            QMessageBox.warning(self, "Invalid image", "The selected file could not be opened as an image.")
            return
        cropped = CropDialog(self.window(), img, title="Set Profile Photo").exec()
        if cropped is not None and not cropped.isNull():
            self._cropped_avatar = cropped
            self._refresh_avatar_preview()

    def _on_profile_continue(self):
        if not self.edit_username.text().strip():
            QMessageBox.warning(self, "Username required", "Please enter a username to continue.")
            self.edit_username.setFocus()
            return
        self._stack.setCurrentIndex(self.PAGE_SECURITY)

    # ------------------------------------------------------------------
    # Page 3: Security Level (Low / Medium / High)
    def _build_security_page(self) -> QWidget:
        scroll, col = self._wrap_scroll(560)
        col.addStretch(1)
        col.addWidget(self._title("Security Level"))
        col.addWidget(self._subtitle(
            "Choose a security preset for your network. You can adjust individual switches anytime in Settings."
        ))

        self._sec_group = _OptionCardGroup()
        self._sec_cards: dict[str, _OptionCard] = {}

        for key in ("low", "medium", "high"):
            meta = SECURITY_PRESETS[key]
            card = _OptionCard(meta["title"], meta["desc"], meta["bullets"])
            self._sec_group.addButton(card)
            self._sec_cards[key] = card
            card.toggled.connect(lambda checked, k=key: self._set_security_level(k) if checked else None)
            col.addWidget(card)

        self._sec_cards["medium"].setChecked(True)

        nav, _, _ = self._nav_bar(
            on_back=lambda: self._stack.setCurrentIndex(self.PAGE_PROFILE),
            next_text="Continue",
            on_next=self._enter_network_page,
        )
        col.addLayout(nav)
        col.addStretch(1)
        return scroll

    def _set_security_level(self, level: str):
        self._security_level = level

    # ------------------------------------------------------------------
    # Page 4: Check Jaringan (IP selection + UDP broadcast + Firewall)
    def _build_network_page(self) -> QWidget:
        scroll, col = self._wrap_scroll(560)
        col.addStretch(1)
        col.addWidget(self._title("Network & Firewall Check"))
        col.addWidget(self._subtitle(
            "Select your primary LAN IP address. Ginkgo will send an initial UDP broadcast so Windows can prompt "
            "for network access."
        ))

        ip_card = make_android_card()
        ip_lay = QVBoxLayout(ip_card)
        ip_lay.setContentsMargins(16, 14, 16, 14)
        ip_lay.setSpacing(8)

        lbl_avail = QLabel("Available IP addresses & Primary IP")
        lbl_avail.setFont(qfont("SemiBold", 10))
        ip_lay.addWidget(lbl_avail)

        self.lbl_ip_list = self._subtitle("Scanning network adapters...")
        ip_lay.addWidget(self.lbl_ip_list)

        sel_row = QHBoxLayout()
        sel_row.setSpacing(8)
        lbl_primary = QLabel("Primary IP:")
        lbl_primary.setFont(qfont("SemiBold", 9))
        sel_row.addWidget(lbl_primary)
        self.combo_setup_ip = QComboBox()
        self.combo_setup_ip.currentIndexChanged.connect(self._on_setup_ip_changed)
        sel_row.addWidget(self.combo_setup_ip, stretch=1)
        ip_lay.addLayout(sel_row)
        col.addWidget(ip_card)

        fw_card = make_android_card()
        fw_lay = QVBoxLayout(fw_card)
        fw_lay.setContentsMargins(16, 14, 16, 14)
        fw_lay.setSpacing(8)

        head_row = QHBoxLayout()
        lbl_st = QLabel("Network status")
        lbl_st.setFont(qfont("SemiBold", 10))
        head_row.addWidget(lbl_st)
        head_row.addStretch(1)
        self.btn_recheck_net = self._btn("Check again", "normal")
        self.btn_recheck_net.clicked.connect(self._run_network_probe)
        head_row.addWidget(self.btn_recheck_net)
        fw_lay.addLayout(head_row)

        self.lbl_net_badge = QLabel("Checking network...")
        self.lbl_net_badge.setFont(qfont("Bold", 11))
        fw_lay.addWidget(self.lbl_net_badge)

        self.lbl_net_detail = self._subtitle("")
        fw_lay.addWidget(self.lbl_net_detail)

        self.box_fw_blocked = QWidget()
        self.box_fw_blocked.setStyleSheet("background: transparent;")
        blk_lay = QVBoxLayout(self.box_fw_blocked)
        blk_lay.setContentsMargins(0, 6, 0, 0)
        blk_lay.setSpacing(8)
        self.lbl_fw_warn = QLabel(
            "Windows Firewall appears to be blocking Ginkgo. Other peers on your LAN may not be able to "
            "discover or message you. Click \"Clear firewall\" to remove Inbound Block rules and add an Allow rule."
        )
        self.lbl_fw_warn.setFont(qfont("Regular", 9))
        self.lbl_fw_warn.setWordWrap(True)
        self.lbl_fw_warn.setStyleSheet(f"color: {theme.status.failed}; background: transparent;")
        blk_lay.addWidget(self.lbl_fw_warn)

        fw_btn_row = QHBoxLayout()
        self.btn_clear_fw = self._btn("Clear firewall", "primary")
        self.btn_clear_fw.clicked.connect(self._on_clear_firewall)
        fw_btn_row.addWidget(self.btn_clear_fw)
        fw_btn_row.addStretch(1)
        blk_lay.addLayout(fw_btn_row)
        self.box_fw_blocked.hide()
        fw_lay.addWidget(self.box_fw_blocked)

        col.addWidget(fw_card)

        nav, _, _ = self._nav_bar(
            on_back=lambda: self._stack.setCurrentIndex(self.PAGE_SECURITY),
            next_text="Continue",
            on_next=lambda: self._stack.setCurrentIndex(self.PAGE_PERSONALIZE),
        )
        col.addLayout(nav)
        col.addStretch(1)
        return scroll

    def _enter_network_page(self):
        self._stack.setCurrentIndex(self.PAGE_NETWORK)
        if not self._net_checked:
            self._net_checked = True
            self._scan_interfaces_and_probe()

    def _scan_interfaces_and_probe(self):
        if self._net_scan_busy or self._net_probe_busy:
            return
        self._net_scan_busy = True
        self.btn_recheck_net.setEnabled(False)
        self.lbl_ip_list.setText("Scanning network adapters...")
        self.lbl_net_badge.setText("Checking network...")
        self.lbl_net_detail.setText("Sending initial UDP broadcast and checking firewall rules...")
        self.box_fw_blocked.hide()

        def _scan():
            return list_local_ipv4_interfaces(check_static=True)

        def _ok(ifaces):
            self._net_scan_busy = False
            self._ifaces = ifaces or []
            self.combo_setup_ip.blockSignals(True)
            self.combo_setup_ip.clear()
            self.combo_setup_ip.addItem("Automatic (system default)", "")
            lines = []
            for item in self._ifaces:
                tags = []
                if item.get("is_virtual"):
                    tags.append("Virtual")
                if item.get("is_lan"):
                    tags.append("LAN")
                if item.get("is_static"):
                    tags.append("Static")
                tag_str = f" ({', '.join(tags)})" if tags else ""
                name = item["iface"]
                if item.get("is_virtual") and item.get("desc") and item["desc"] != name:
                    name = f"{name} · {item['desc']}"
                label = f"{item['ip']}  —  {name}{tag_str}"
                lines.append("• " + label)
                self.combo_setup_ip.addItem(label, item["ip"])
            # Default to Automatic (first item)
            self.combo_setup_ip.setCurrentIndex(0)
            self._selected_ip = ""
            self.combo_setup_ip.blockSignals(False)
            self.lbl_ip_list.setText("\n".join(lines) if lines else "No active IPv4 adapters detected.")
            self._run_network_probe()

        def _scan_err(e):
            self._net_scan_busy = False
            self.btn_recheck_net.setEnabled(True)
            self.lbl_ip_list.setText(f"Scan failed: {e}")
            self.lbl_net_badge.setStyleSheet(f"color: {theme.status.failed}; background: transparent;")
            self.lbl_net_badge.setText("Scan failed")
            self.lbl_net_detail.setText(str(e))

        self._run_bg(_scan, _ok, _scan_err)

    def _on_setup_ip_changed(self, _index: int):
        new_ip = self.combo_setup_ip.currentData() or ""
        if new_ip != self._selected_ip:
            self._selected_ip = new_ip
            if getattr(self, "_net_checked", False):
                self._run_network_probe()

    def _run_network_probe(self):
        if self._net_probe_busy:
            return
        self._net_probe_busy = True
        self.btn_recheck_net.setEnabled(False)
        self.lbl_net_badge.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        self.lbl_net_badge.setText("Checking network...")
        self.lbl_net_detail.setText("Sending UDP broadcast and inspecting Windows Firewall...")
        self.box_fw_blocked.hide()
        ip = self._selected_ip
        port = int(configreader.discovery_portu1)
        allow_bcast = getattr(self, "_security_level", "medium") != "high"
        if not allow_bcast:
            self.lbl_net_detail.setText("Inspecting Windows Firewall (UDP broadcast skipped for High security)...")

        def _probe():
            return firewall.probe_network_broadcast(ip, port, send_broadcast=allow_bcast)

        def _ok(res):
            self._net_probe_busy = False
            self.btn_recheck_net.setEnabled(True)
            if res["accepted"] and not res["blocked"]:
                self.lbl_net_badge.setStyleSheet(f"color: {theme.status.delivered}; background: transparent;")
                self.lbl_net_badge.setText("Accepted — Network ready")
                self.box_fw_blocked.hide()
            else:
                self.lbl_net_badge.setStyleSheet(f"color: {theme.status.failed}; background: transparent;")
                self.lbl_net_badge.setText("Blocked / Denied — Firewall or port issue detected")
                self.box_fw_blocked.show()
                self.btn_clear_fw.setEnabled(bool(res["is_frozen"]))
                if not res["is_frozen"]:
                    self.btn_clear_fw.setToolTip("Clear firewall only applies to compiled ginkgoapp.exe builds.")

            details = [res.get("fw_detail", "")]
            if res.get("error"):
                details.append(res["error"])
            self.lbl_net_detail.setText("\n".join(d for d in details if d))

        def _err(exc):
            self._net_probe_busy = False
            self.btn_recheck_net.setEnabled(True)
            self.lbl_net_badge.setStyleSheet(f"color: {theme.status.failed}; background: transparent;")
            self.lbl_net_badge.setText("Check failed")
            self.lbl_net_detail.setText(str(exc))

        self._run_bg(_probe, _ok, _err)

    def _on_clear_firewall(self):
        ok = firewall.request_firewall_fix()
        if not ok:
            QMessageBox.information(
                self, "Clear firewall",
                "Could not update firewall rules (UAC prompt was cancelled, or app is running from Python source).",
            )
            return
        self.lbl_net_detail.setText("Firewall fix requested. Re-checking in a moment...")
        QTimer.singleShot(1800, self, self._run_network_probe)

    # ------------------------------------------------------------------
    # Page 5: Personalisasi (Theme, UNC, Quick Reply, Notification)
    def _build_personalize_page(self) -> QWidget:
        scroll, col = self._wrap_scroll(540)
        col.addStretch(1)
        col.addWidget(self._title("Personalization"))
        col.addWidget(self._subtitle("Customize appearance, UNC paths, Quick Reply, and notifications."))

        # Theme
        theme_card = make_android_card()
        tlay = QVBoxLayout(theme_card)
        tlay.setContentsMargins(16, 12, 16, 12)
        tlay.setSpacing(8)
        t_lbl = QLabel("Theme")
        t_lbl.setFont(qfont("SemiBold", 10))
        tlay.addWidget(t_lbl)
        t_row = QHBoxLayout()
        t_row.setSpacing(18)
        rb_style = (
            f"QRadioButton {{ background: transparent; color: {theme.text.primary}; spacing: 8px; }}"
            f"QRadioButton::indicator {{ width: 16px; height: 16px; border-radius: 9px;"
            f" border: 2px solid {theme.dialog.input_border}; background-color: transparent; }}"
            f"QRadioButton::indicator:hover {{ border-color: {theme.dialog.input_focus}; }}"
            f"QRadioButton::indicator:checked {{ border: 5px solid {theme.dialog.input_focus};"
            f" background-color: #ffffff; }}"
        )
        self.rb_theme_dark = QRadioButton("Dark mode")
        self.rb_theme_white = QRadioButton("Light (White)")
        self.rb_theme_dark.setFont(qfont("Regular", 10))
        self.rb_theme_white.setFont(qfont("Regular", 10))
        self.rb_theme_dark.setStyleSheet(rb_style)
        self.rb_theme_white.setStyleSheet(rb_style)
        self.rb_theme_dark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.rb_theme_white.setCursor(Qt.CursorShape.PointingHandCursor)
        if configreader.current_theme == "white":
            self.rb_theme_white.setChecked(True)
        else:
            self.rb_theme_dark.setChecked(True)
        t_row.addWidget(self.rb_theme_dark)
        t_row.addWidget(self.rb_theme_white)
        t_row.addStretch(1)
        tlay.addLayout(t_row)
        col.addWidget(theme_card)

        # UNC
        unc_card = make_android_card()
        ulay = QVBoxLayout(unc_card)
        ulay.setContentsMargins(16, 12, 16, 12)
        ulay.setSpacing(8)
        u_lbl = QLabel("UNC Path Settings")
        u_lbl.setFont(qfont("SemiBold", 10))
        ulay.addWidget(u_lbl)
        u_row = QHBoxLayout()
        u_row.addWidget(QLabel("UNC paste mode:"))
        self.combo_unc_mode = QComboBox()
        cur_unc = configreader.get_unc_paste_mode()
        for idx, (lbl, val) in enumerate(UNC_MODES):
            self.combo_unc_mode.addItem(lbl, val)
            if val == cur_unc:
                self.combo_unc_mode.setCurrentIndex(idx)
        u_row.addWidget(self.combo_unc_mode, stretch=1)
        ulay.addLayout(u_row)

        u_adv_row = QHBoxLayout()
        u_adv_row.addWidget(QLabel("Advanced UNC detection"))
        u_adv_row.addStretch(1)
        self.sw_unc_adv = ToggleSwitch()
        self.sw_unc_adv.setChecked(configreader.get_unc_advanced_detection())
        u_adv_row.addWidget(self.sw_unc_adv)
        ulay.addLayout(u_adv_row)
        col.addWidget(unc_card)

        # Quick Reply
        qr_card = make_android_card()
        qlay = QVBoxLayout(qr_card)
        qlay.setContentsMargins(16, 12, 16, 12)
        qlay.setSpacing(8)
        q_lbl = QLabel("Quick Reply")
        q_lbl.setFont(qfont("SemiBold", 10))
        qlay.addWidget(q_lbl)
        q_row = QHBoxLayout()
        q_row.addWidget(QLabel("Quick Reply mode:"))
        self.combo_qr_mode = QComboBox()
        cur_qr = configreader.DEFAULT_QUICK_REPLY_MODE
        for idx, (lbl, val) in enumerate(QUICK_REPLY_MODES):
            self.combo_qr_mode.addItem(lbl, val)
            if val == cur_qr:
                self.combo_qr_mode.setCurrentIndex(idx)
        q_row.addWidget(self.combo_qr_mode, stretch=1)
        qlay.addLayout(q_row)
        col.addWidget(qr_card)

        # Notification
        nt_card = make_android_card()
        nlay = QVBoxLayout(nt_card)
        nlay.setContentsMargins(16, 12, 16, 12)
        nlay.setSpacing(8)
        n_lbl = QLabel("Notifications")
        n_lbl.setFont(qfont("SemiBold", 10))
        nlay.addWidget(n_lbl)

        n1 = QHBoxLayout()
        n1.addWidget(QLabel("Enable notifications"))
        n1.addStretch(1)
        self.sw_notif_enabled = ToggleSwitch()
        self.sw_notif_enabled.setChecked(configreader.get_notification_enabled())
        n1.addWidget(self.sw_notif_enabled)
        nlay.addLayout(n1)

        n2 = QHBoxLayout()
        n2.addWidget(QLabel("Notification sound"))
        n2.addStretch(1)
        self.sw_notif_sound = ToggleSwitch()
        self.sw_notif_sound.setChecked(configreader.get_notification_sound_enabled())
        n2.addWidget(self.sw_notif_sound)
        nlay.addLayout(n2)
        col.addWidget(nt_card)

        nav, _, _ = self._nav_bar(
            on_back=lambda: self._stack.setCurrentIndex(self.PAGE_NETWORK),
            next_text="Continue",
            on_next=self._enter_finish_page,
        )
        col.addLayout(nav)
        col.addStretch(1)
        return scroll

    # ------------------------------------------------------------------
    # Page 6: Selesai
    def _build_finish_page(self) -> QWidget:
        scroll, col = self._wrap_scroll(500)
        col.addStretch(1)

        logo_lbl = QLabel()
        logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo_path = resource_path("assets/icons/icon_logo.png")
        if os.path.exists(logo_path):
            pix = QPixmap(logo_path).scaled(
                72, 72, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            logo_lbl.setPixmap(pix)
            col.addWidget(logo_lbl)

        title = QLabel("You're All Set!")
        title.setFont(qfont("Bold", 18))
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        col.addWidget(title)

        sub = self._subtitle(
            "Ginkgo will save your settings, generate your encrypted identity, and restart so all settings "
            "take effect cleanly."
        )
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        col.addWidget(sub)

        card = make_android_card()
        clay = QVBoxLayout(card)
        clay.setContentsMargins(18, 14, 18, 14)
        clay.setSpacing(4)
        self.lbl_summary = QLabel("")
        self.lbl_summary.setFont(qfont("Bold", 10))
        self.lbl_summary.setTextFormat(Qt.TextFormat.RichText)
        self.lbl_summary.setWordWrap(True)
        clay.addWidget(self.lbl_summary)
        col.addWidget(card)

        nav, _, self.btn_finish = self._nav_bar(
            on_back=lambda: self._stack.setCurrentIndex(self.PAGE_PERSONALIZE),
            next_text="Finish & Restart",
            on_next=self._commit_and_restart,
        )
        col.addLayout(nav)
        col.addStretch(1)
        return scroll

    def _enter_finish_page(self):
        uname = self.edit_username.text().strip() or configreader.username
        sec_title = SECURITY_PRESETS[self._security_level]["title"]
        ip_text = self._selected_ip or "Automatic"
        theme_text = "Light (White)" if self.rb_theme_white.isChecked() else "Dark mode"
        unc_text = self.combo_unc_mode.currentText()
        qr_text = self.combo_qr_mode.currentText()
        notif_text = "ON" if self.sw_notif_enabled.isChecked() else "OFF"
        rows = [
            ("Username", uname),
            ("Security Level", sec_title),
            ("Primary IP", ip_text),
            ("Theme", theme_text),
            ("UNC Paste", unc_text),
            ("Quick Reply", qr_text),
            ("Notifications", notif_text),
        ]
        html_lines = "".join(
            f"<p style='margin: 0 0 4px 0; line-height: 135%;'>"
            f"<span style='color: {theme.text.secondary}; font-weight: 600;'>{html.escape(k)}:</span>&nbsp;&nbsp;"
            f"<span style='color: {theme.text.primary}; font-weight: 700;'>{html.escape(v)}</span></p>"
            for k, v in rows
        )
        self.lbl_summary.setText(html_lines)
        self._stack.setCurrentIndex(self.PAGE_FINISH)

    def _apply_security_preset(self, level: str):
        apply_setup_config(security_level=level)

    def _commit_and_restart(self):
        self.btn_finish.setEnabled(False)
        try:
            # 0. Ensure any previously staged import is discarded and data dirs exist
            self._discard_staged_import()
            userdata.ensure_dirs()

            # 1. Save cropped avatar file first (before touching config.conf)
            pp_path = None
            if self._cropped_avatar is not None and not self._cropped_avatar.isNull():
                os.makedirs(userdata.MY_PROFILE_DIR, exist_ok=True)
                pp_path = os.path.join(userdata.MY_PROFILE_DIR, "my_profile.png")
                tmp_path = pp_path + ".tmp.png"
                if not self._cropped_avatar.save(tmp_path, "PNG"):
                    raise OSError(f"Could not save profile photo to {pp_path}")
                userdata.replace_file(tmp_path, pp_path)

            # 2. Apply all setup configuration in a single atomic config.conf write
            apply_setup_config(
                username=self.edit_username.text().strip(),
                pp_path=pp_path,
                security_level=self._security_level,
                preferred_ip=self._selected_ip,
                theme_name="white" if self.rb_theme_white.isChecked() else "dark",
                unc_mode=self.combo_unc_mode.currentData() or "ask",
                unc_advanced=self.sw_unc_adv.isChecked(),
                quick_reply_mode=self.combo_qr_mode.currentData() or configreader.DEFAULT_QUICK_REPLY_MODE,
                notif_enabled=self.sw_notif_enabled.isChecked(),
                notif_sound_enabled=self.sw_notif_sound.isChecked(),
            )

            # 3. Create secrets.dat now that setup is complete
            configreader.ensure_identity_secrets()
        except Exception as exc:
            self.btn_finish.setEnabled(True)
            QMessageBox.critical(self, "Setup Failed", f"Could not save setup settings:\n{exc}")
            return

        QTimer.singleShot(250, self, self._finish_and_restart)


def apply_setup_config(
    *,
    username: str | None = None,
    pp_path: str | None = None,
    security_level: str | None = None,
    preferred_ip: str | None = None,
    theme_name: str | None = None,
    unc_mode: str | None = None,
    unc_advanced: bool | None = None,
    quick_reply_mode: str | None = None,
    notif_enabled: bool | None = None,
    notif_sound_enabled: bool | None = None,
):
    """Terapkan seluruh pengaturan setup wizard di bawah _config_lock lalu simpan config.conf SEKALI."""
    cfg = configreader.config

    def _set(section: str, key: str, value: str):
        if not cfg.has_section(section):
            cfg.add_section(section)
        cfg.set(section, key, value)

    with configreader._config_lock:
        if username:
            _set("rootacc", "username", username)
        if pp_path:
            _set("rootacc", "pp_path", pp_path)
        if security_level is not None:
            if security_level == "low":
                sec_vals = (True, False, True, True, True, True, False, False)
            elif security_level == "high":
                sec_vals = (False, True, False, False, False, False, True, True)
            else:  # medium
                sec_vals = (False, True, True, True, True, True, False, False)
            ignore_kc, req_sig, auto_safe, ip_roam, udp_bcast, allow_bcast, fs, open_unc_confirm = sec_vals
            _set("security", "ignore_key_change", "true" if ignore_kc else "false")
            _set("security", "require_signed_discovery", "true" if req_sig else "false")
            _set("transfer", "auto_accept_safe_files", "true" if auto_safe else "false")
            _set("security", "allow_ip_roaming", "true" if ip_roam else "false")
            _set("network", "udp_broadcast_enabled", "true" if udp_bcast else "false")
            _set("security", "allow_broadcast_discovery", "true" if allow_bcast else "false")
            _set("security", "forward_secrecy", "true" if fs else "false")
            _set("security", "open_unc_confirmation", "true" if open_unc_confirm else "false")
        if preferred_ip is not None:
            _set("network", "preferred_ip", (preferred_ip or "").strip())
        if theme_name is not None:
            theme_val = "white" if theme_name.strip().lower() == "white" else "dark"
            _set("theme", "current_theme", theme_val)
        if unc_mode is not None:
            _set("paste", "unc_mode", unc_mode)
        if unc_advanced is not None:
            _set("paste", "unc_advanced", "true" if unc_advanced else "false")
        if quick_reply_mode is not None:
            _set("quick_reply", "mode", quick_reply_mode)
        if notif_enabled is not None:
            _set("notification", "windows_notification_enabled", "true" if notif_enabled else "false")
        if notif_sound_enabled is not None:
            _set("notification", "sound_enabled", "true" if notif_sound_enabled else "false")

    configreader.save_config()

    # Sinkronkan global modul setelah penulisan sukses
    if username:
        configreader.username = username
    if pp_path:
        configreader.my_pp_path = pp_path
    if theme_name is not None:
        configreader.current_theme = "white" if theme_name.strip().lower() == "white" else "dark"
    if unc_mode is not None:
        configreader.unc_paste_mode = unc_mode
    if unc_advanced is not None:
        configreader.unc_advanced_detection = bool(unc_advanced)
    if quick_reply_mode is not None:
        configreader.quick_reply_mode = quick_reply_mode
    if notif_enabled is not None:
        configreader.notification_enabled = bool(notif_enabled)
