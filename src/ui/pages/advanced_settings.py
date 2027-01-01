"""Secret window: start:advancedsettings — Advanced RAM, Security, Adapters, and Chat Handling."""
from __future__ import annotations

import ipaddress
import os
import sys
import time

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from appearance import qfont, theme
from config import reader as configreader
from core import security_events, vault, vault_lock
from data import userdata
from networking.shared import (
    get_bound_adapter_info, get_local_ip, list_local_ipv4_interfaces,
)
from ui.components.custom_window import CustomTitleBarWindow
from ui.components.lock_dialog import SetupAppLockDialog
from ui.components.toggle_switch import ToggleSwitch
from ui.pages.settings_widgets import (
    _begin_section, _divider, _hint_label, _section_title, make_scroll_pane,
)

_CARD_WIDTH = 204
_CARD_HEIGHT = 128
_VPN_KEYWORDS = (
    "vpn", "tailscale", "zerotier", "wireguard", "hamachi",
    "wintun", "openvpn", "radmin", "nebula", "nordlynx", "cloudflare", "warp",
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_vpn_iface(name: str, desc: str, ip: str) -> bool:
    low = f"{name} {desc}".lower()
    if any(kw in low for kw in _VPN_KEYWORDS):
        return True
    try:
        return ipaddress.ip_address(ip) in _CGNAT_NET
    except ValueError:
        return False


def _process_working_set_mib() -> float:
    if sys.platform != "win32":
        return 0.0
    try:
        import ctypes
        from ctypes import wintypes

        class _PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return pmc.WorkingSetSize / (1024.0 * 1024.0)
    except Exception:
        pass
    return 0.0


class _TextNavButton(QPushButton):
    """Settings-style sidebar button strictly without icons (text only)."""

    def __init__(self, label: str, parent=None):
        super().__init__(parent)
        self._label = label
        self._hovered = False
        self._pressed = False
        self.setCheckable(True)
        self.setFixedHeight(40)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(qfont("SemiBold", 10))
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paint_content(self, p: QPainter, active: bool):
        fg = QColor(theme.dialog_button.primary_text if active else theme.text.primary)
        p.setFont(self.font())
        p.setPen(fg)
        p.drawText(
            QRectF(18, 0, max(0, self.width() - 30), self.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self._label,
        )

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing)
        if not self.isChecked() and (self._pressed or self._hovered):
            bg = QColor(theme.popup.item_press if self._pressed else theme.popup.item_hover)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(self.rect()), 20, 20)
        self.paint_content(p, active=False)


class _TextNavPill(QWidget):

    def __init__(self, buttons: list[_TextNavButton], parent=None):
        super().__init__(parent)
        self._buttons = buttons
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), 20, 20)
        p.setClipPath(clip)
        p.fillRect(self.rect(), QColor(theme.dialog_button.primary_background))
        pill_geo = self.geometry()
        for btn in self._buttons:
            if not btn.isVisible() or not btn.geometry().intersects(pill_geo):
                continue
            p.save()
            p.translate(btn.x() - self.x(), btn.y() - self.y())
            btn.paint_content(p, active=True)
            p.restore()


class _HorizontalCardScroll(QScrollArea):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setStyleSheet(
            f"QScrollArea {{ background: transparent; border: none; }}"
            f"QScrollBar:horizontal {{ border: 0px; background: transparent; height: 8px; margin: 2px 0 0 0; }}"
            f"QScrollBar::handle:horizontal {{ background-color: {theme.scrollbar.handle}; border-radius: 4px; min-width: 36px; }}"
            f"QScrollBar::handle:horizontal:hover {{ background-color: {theme.scrollbar.handle_hover}; }}"
            f"QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0px; height: 0px; border: none; }}"
            f"QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: none; }}"
        )
        self.viewport().setStyleSheet("QWidget#qt_scrollarea_viewport { background: transparent; }")
        self.setFixedHeight(_CARD_HEIGHT + 18)

    def wheelEvent(self, event):
        bar = self.horizontalScrollBar()
        if bar is not None and bar.maximum() > 0:
            delta = event.angleDelta().y() or event.angleDelta().x()
            if delta:
                bar.setValue(bar.value() - delta)
                event.accept()
                return
        super().wheelEvent(event)


class _AdapterCard(QPushButton):
    """Discovery-style adapter card shown in the top horizontal strip."""

    def __init__(self, info: dict, selected: bool, bound: bool, on_pick, parent=None):
        super().__init__(parent)
        self._info = dict(info)
        self._selected = selected
        self._bound = bound
        self.setFixedSize(_CARD_WIDTH, _CARD_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._apply_style()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(3)

        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        lbl_name = QLabel(info.get("name") or "Interface")
        lbl_name.setFont(qfont("SemiBold", 9.5))
        lbl_name.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        lbl_name.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        top_row.addWidget(lbl_name, stretch=1)

        if bound:
            pill = QLabel("BOUND")
            pill.setFont(qfont("Bold", 7))
            pill.setStyleSheet(
                f"color: {theme.dialog_button.primary_text};"
                f" background-color: {theme.dialog_button.primary_background};"
                f" border-radius: 6px; padding: 1px 6px;"
            )
            pill.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            top_row.addWidget(pill)
        lay.addLayout(top_row)

        ip_text = info.get("ip") or "All local IPv4 interfaces"
        lbl_ip = QLabel(ip_text)
        lbl_ip.setFont(qfont("Medium", 9))
        lbl_ip.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        lbl_ip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(lbl_ip)

        lay.addSpacing(6)

        sub1 = info.get("kind_label") or ""
        lbl_kind = QLabel(sub1)
        lbl_kind.setFont(qfont("Regular", 8))
        lbl_kind.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        lbl_kind.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(lbl_kind)

        sub2 = info.get("cidr") or info.get("desc") or ""
        lbl_sub2 = QLabel(sub2)
        lbl_sub2.setFont(qfont("Regular", 8))
        lbl_sub2.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        lbl_sub2.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(lbl_sub2)

        lay.addStretch(1)
        self.clicked.connect(lambda _=False: on_pick(self._info))

    def _apply_style(self):
        border_col = theme.dialog_button.primary_background if self._selected else theme.border.divider
        border_w = 2 if self._selected else 1
        self.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.popup.background};
                border: {border_w}px solid {border_col};
                border-radius: 14px;
                text-align: left;
            }}
            QPushButton:hover {{
                background-color: {theme.popup.item_hover};
            }}
            QPushButton:pressed {{
                background-color: {theme.popup.item_press};
            }}
        """)


class AdvancedSettingsWindow(CustomTitleBarWindow):
    """Secret window triggered by typing `start:advancedsettings` in chat (or Ctrl+Shift+A)."""

    TAB_RAM = 0
    TAB_SECURITY = 1
    TAB_ADAPTERS = 2
    TAB_CHAT = 3

    def __init__(
        self,
        *,
        get_net=None,
        get_history=None,
        on_screen_capture_changed=None,
        on_strict_ram_changed=None,
        on_adapter_bound=None,
        on_close_history=None,
        on_reopen_history=None,
        on_security_changed=None,
        parent=None,
    ):
        super().__init__("Ginkgo App — Advanced Settings", width=940, height=660, min_size=(760, 520), parent=parent)
        self._get_net = get_net
        self._get_history = get_history
        self._on_screen_capture_changed = on_screen_capture_changed
        self._on_strict_ram_changed = on_strict_ram_changed
        self._on_adapter_bound = on_adapter_bound
        self._on_close_history = on_close_history
        self._on_reopen_history = on_reopen_history
        self._on_security_changed = on_security_changed

        self._nav_buttons: list[_TextNavButton] = []
        self._pill_anim = None
        self._adapters_list: list[dict] = []
        self._selected_adapter: dict | None = None
        self._syncing = False

        self._build_ui()
        self.refresh_all()

    def _notify_security_changed(self):
        if callable(self._on_security_changed):
            try:
                self._on_security_changed()
            except Exception:
                pass

    def _make_switch_row(self, parent_layout: QVBoxLayout, title: str, hint: str = "") -> tuple[ToggleSwitch, QLabel | None]:
        wrap = QWidget()
        wrap.setStyleSheet("background: transparent;")
        col = QVBoxLayout(wrap)
        col.setContentsMargins(4, 6, 4, 6)
        col.setSpacing(3)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        lbl = _section_title(title)
        lbl.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        lbl.setWordWrap(True)
        row.addWidget(lbl, stretch=1)
        sw = ToggleSwitch()
        row.addWidget(sw)
        col.addLayout(row)

        hint_lbl = None
        if hint:
            hint_lbl = _hint_label(hint)
            hint_lbl.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
            col.addWidget(hint_lbl)

        parent_layout.addWidget(wrap)
        return sw, hint_lbl

    def _card_frame(self) -> QFrame:
        card = QFrame()
        card.setStyleSheet(
            f"QFrame {{ background-color: {theme.popup.background};"
            f" border: 1px solid {theme.border.divider}; border-radius: 14px; }}"
        )
        return card

    def _action_btn(self, label: str, primary: bool = False) -> QPushButton:
        btn = QPushButton(label)
        btn.setFont(qfont("SemiBold" if primary else "Medium", 9))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(34)
        if primary:
            btn.setStyleSheet(
                f"QPushButton {{ background-color: {theme.dialog_button.primary_background};"
                f" color: {theme.dialog_button.primary_text}; border: none; border-radius: 8px; padding: 0 16px; }}"
                f"QPushButton:hover {{ background-color: {theme.dialog_button.primary_hover}; }}"
                f"QPushButton:disabled {{ opacity: 0.45; }}"
            )
        else:
            btn.setStyleSheet(
                f"QPushButton {{ background-color: {theme.dialog_button.background}; color: {theme.text.primary};"
                f" border: 1px solid {theme.dialog.input_border}; border-radius: 8px; padding: 0 14px; }}"
                f"QPushButton:hover {{ background-color: {theme.topbar.hover}; }}"
            )
        return btn

    def _build_ui(self):
        root_w = QWidget()
        root_w.setStyleSheet(theme.stylesheet_for("settings_page"))
        hbox = QHBoxLayout(root_w)
        hbox.setContentsMargins(0, 0, 0, 0)
        hbox.setSpacing(0)

        # ---- Left Sidebar (TEXT ONLY — NO ICONS) ----
        sidebar = QFrame()
        sidebar.setFixedWidth(244)
        sidebar.setStyleSheet(
            f"QFrame {{ background-color: {theme.topbar.background};"
            f" border-right: 1px solid {theme.border.default}; }}"
        )
        sb_lay = QVBoxLayout(sidebar)
        sb_lay.setContentsMargins(14, 18, 14, 16)
        sb_lay.setSpacing(6)

        header = QLabel("Advanced Settings")
        header.setFont(qfont("Bold", 12))
        header.setStyleSheet(f"color: {theme.text.primary}; background: transparent; padding-left: 10px;")
        sb_lay.addWidget(header)

        sub = QLabel("Power-user security & runtime controls")
        sub.setFont(qfont("Regular", 8))
        sub.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; padding-left: 10px;")
        sb_lay.addWidget(sub)
        sb_lay.addSpacing(10)

        nav_host = QWidget()
        nav_host.setStyleSheet("background: transparent;")
        nav_lay = QVBoxLayout(nav_host)
        nav_lay.setContentsMargins(0, 0, 0, 0)
        nav_lay.setSpacing(6)

        categories = [
            "RAM Management",
            "Security",
            "Adapters",
            "Chat Handling",
        ]
        for idx, title in enumerate(categories):
            btn = _TextNavButton(title, nav_host)
            btn.clicked.connect(lambda _c=False, i=idx: self._select_tab(i))
            nav_lay.addWidget(btn)
            self._nav_buttons.append(btn)

        self._nav_pill = _TextNavPill(self._nav_buttons, nav_host)
        self._nav_pill.hide()
        sb_lay.addWidget(nav_host)
        sb_lay.addStretch(1)

        footer = QLabel("start:advancedsettings")
        footer.setFont(qfont("Regular", 8))
        footer.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; padding-left: 10px;")
        sb_lay.addWidget(footer)

        hbox.addWidget(sidebar)

        # ---- Right Stacked Content ----
        self.stack = QStackedWidget()
        self.stack.setStyleSheet(f"QStackedWidget {{ background-color: {theme.window.background}; }}")
        self.stack.addWidget(self._build_ram_tab())
        self.stack.addWidget(self._build_security_tab())
        self.stack.addWidget(self._build_adapters_tab())
        self.stack.addWidget(self._build_chat_tab())
        hbox.addWidget(self.stack, stretch=1)

        self.set_body_widget(root_w)
        self._select_tab(self.TAB_RAM, animate=False)

    def _select_tab(self, index: int, animate: bool = True):
        index = max(0, min(len(self._nav_buttons) - 1, int(index)))
        self.stack.setCurrentIndex(index)
        for i, btn in enumerate(self._nav_buttons):
            btn.setChecked(i == index)
        target = self._nav_buttons[index].geometry()
        if target.width() <= 0:
            return
        self._nav_pill.raise_()
        if not self._nav_pill.isVisible() or not animate or configreader.remove_animations:
            self._nav_pill.setGeometry(target)
            self._nav_pill.show()
            return
        if self._pill_anim is not None:
            self._pill_anim.stop()
        anim = QPropertyAnimation(self._nav_pill, b"geometry", self)
        anim.setDuration(180)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(self._nav_pill.geometry())
        anim.setEndValue(target)
        anim.start()
        self._pill_anim = anim

    def showEvent(self, event):
        super().showEvent(event)
        idx = self.stack.currentIndex()
        if 0 <= idx < len(self._nav_buttons):
            geo = self._nav_buttons[idx].geometry()
            if geo.width() > 0:
                self._nav_pill.setGeometry(geo)
                self._nav_pill.show()
                self._nav_pill.raise_()

    # ------------------------------------------------------------------
    # Tab 1: RAM Management (NO Disable RAM encryption!)
    # ------------------------------------------------------------------
    def _build_ram_tab(self) -> QWidget:
        scroll, body = make_scroll_pane()
        title = QLabel("RAM Management")
        title.setFont(qfont("Bold", 15))
        title.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        body.addWidget(title)
        body.addSpacing(8)

        self.sw_strict_ram, _ = self._make_switch_row(
            body,
            "Strict RAM usage",
            "Aggressively cap in-memory caches (24 thumbnails, 32 avatars, 8 MiB history cache, 60s TTL) "
            "and immediately evict inactive conversations from RAM on chat switch. RAM encryption remains active.",
        )
        self.sw_strict_ram.toggled.connect(self._on_toggle_strict_ram)

        body.addSpacing(14)

        card = self._card_frame()
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(18, 16, 18, 16)
        c_lay.setSpacing(6)

        c_head = QLabel("Current Memory Footprint")
        c_head.setFont(qfont("SemiBold", 10.5))
        c_head.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        c_lay.addWidget(c_head)

        self._lbl_ram_stats = QLabel("Measuring...")
        self._lbl_ram_stats.setFont(qfont("Regular", 9))
        self._lbl_ram_stats.setWordWrap(True)
        self._lbl_ram_stats.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        c_lay.addWidget(self._lbl_ram_stats)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 6, 0, 0)
        btn_trim = self._action_btn("Evict Inactive Caches Now")
        btn_trim.clicked.connect(self._on_trim_ram_now)
        btn_refresh = self._action_btn("Refresh")
        btn_refresh.clicked.connect(self._refresh_ram_stats)
        btn_row.addWidget(btn_trim)
        btn_row.addWidget(btn_refresh)
        btn_row.addStretch(1)
        c_lay.addLayout(btn_row)

        body.addWidget(card)
        body.addStretch(1)
        return scroll

    def _on_toggle_strict_ram(self, checked: bool):
        if self._syncing:
            return
        configreader.set_strict_ram_usage(checked)
        security_events.emit("RAM", "strict_ram_toggled", f"Strict RAM usage set to {checked}")
        if callable(self._on_strict_ram_changed):
            self._on_strict_ram_changed(checked)
        self._refresh_ram_stats()
        self._notify_security_changed()

    def _on_trim_ram_now(self):
        from ui.chat import thumbnails
        thumbnails.clear_ram_cache()
        if callable(self._on_strict_ram_changed):
            self._on_strict_ram_changed(configreader.get_strict_ram_usage())
        security_events.emit("RAM", "manual_ram_trim", "Cleared RAM thumbnail cache and evicted inactive history")
        self._refresh_ram_stats()

    def _refresh_ram_stats(self):
        from ui.chat import thumbnails
        ws = _process_working_set_mib()
        t_mem, t_fast = thumbnails.ram_cache_stats()
        strict = configreader.get_strict_ram_usage()
        lines = [
            f"Process working set: {ws:.1f} MiB" if ws > 0 else "Process working set: N/A",
            f"Thumbnail RAM cache: {t_mem} / {thumbnails.MEM_CACHE_ITEMS} items (fast index: {t_fast})",
            f"RAM protection mode: Encrypted (always ON)  ·  Budget: {'Strict (8 MiB / 60s)' if strict else 'Standard (32 MiB / 300s)'}",
        ]
        self._lbl_ram_stats.setText("\n".join(lines))

    # ------------------------------------------------------------------
    # Tab 2: Security
    # ------------------------------------------------------------------
    def _build_security_tab(self) -> QWidget:
        scroll, body = make_scroll_pane()
        title = QLabel("Security")
        title.setFont(qfont("Bold", 15))
        title.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        body.addWidget(title)
        body.addSpacing(8)

        # 1. Block screenshots & screen capture (moved from main Settings)
        self.sw_screen_capture, _ = self._make_switch_row(
            body,
            "Block screenshots & screen capture",
            "Applies Windows WDA_EXCLUDEFROMCAPTURE to all Ginkgo windows so screen recorders and capture tools see a blank frame.",
        )
        self.sw_screen_capture.toggled.connect(self._on_toggle_screen_capture)

        body.addSpacing(8)

        # 2. Force TPM 2.0
        self.sw_force_tpm, self._hint_force_tpm = self._make_switch_row(
            body,
            "Force TPM 2.0",
            "Require verified hardware TPM 2.0 (deep TBS + Platform Crypto Provider + RSA-OAEP round-trip). "
            "If TPM 2.0 fails verification at startup, Ginkgo App refuses to open. Mutually exclusive with Force GVA1S.",
        )
        self.sw_force_tpm.toggled.connect(self._on_toggle_force_tpm)

        # 3. Force GVA1S
        self.sw_force_gva1s, self._hint_force_gva1s = self._make_switch_row(
            body,
            "Force GVA1S (DPAPI-only, bypass TPM 2.0)",
            "Downgrades the vault envelope from TPM 2.0 (GVA1T) to GinkgoVaultService DPAPI-only (GVA1S). "
            "Use only if your TPM hardware is unstable or being replaced. Mutually exclusive with Force TPM 2.0.",
        )
        self.sw_force_gva1s.toggled.connect(self._on_toggle_force_gva1s)

        body.addSpacing(8)

        # 4. Lock app at login (Argon2id)
        self.sw_app_lock, self._hint_app_lock = self._make_switch_row(
            body,
            "Lock app at login (Argon2id)",
            "Wraps vault.dat with Argon2id (64 MiB) + ChaCha20-Poly1305. Requires your passphrase at startup "
            "and after Windows session lock before any keys, chats, or network services load.",
        )
        self.sw_app_lock.toggled.connect(self._on_toggle_app_lock)

        lock_btn_row = QHBoxLayout()
        lock_btn_row.setContentsMargins(4, 0, 4, 6)
        self.btn_change_pw = self._action_btn("Change Passphrase")
        self.btn_change_pw.clicked.connect(self._on_change_passphrase)
        lock_btn_row.addWidget(self.btn_change_pw)
        lock_btn_row.addStretch(1)
        body.addLayout(lock_btn_row)

        body.addSpacing(8)

        # 5. Separate vault subkeys
        self.sw_subkeys, self._hint_subkeys = self._make_switch_row(
            body,
            "Separate vault subkeys (HKDF-SHA256)",
            "Derives isolated subkeys per domain: Identity (secrets.dat), History (history.db messages), "
            "Index (blind search hashes), Media (voicenotes, clipboard, avatars, default_avatars, thumbs), "
            "and State (peers.json, fixed_groups.json, peer_prefs.json, window_state.json, resume_state.json). "
            "Toggling performs an atomic migration with automatic pre-migration backup.",
        )
        self.sw_subkeys.toggled.connect(self._on_toggle_subkeys)

        body.addSpacing(8)

        # 6. Disable file encryption (media only)
        self.sw_disable_file_enc, _ = self._make_switch_row(
            body,
            "Disable file encryption (managed media only)",
            "Stores newly written voice notes, clipboard images, avatars, and thumbnails as plaintext on disk. "
            "Core vaults (vault.dat, secrets.dat, history.db) ALWAYS remain encrypted.",
        )
        self.sw_disable_file_enc.toggled.connect(self._on_toggle_disable_file_enc)

        # 7. Disable GinkgoVaultService
        self.sw_disable_vault_svc, self._hint_disable_svc = self._make_switch_row(
            body,
            "Disable GinkgoVaultService",
            "Locked in signed Release builds to prevent security downgrade. Available in Dev builds only.",
        )
        self.sw_disable_vault_svc.toggled.connect(self._on_toggle_disable_vault_svc)

        body.addSpacing(8)

        # 8. Force disable Ephemeral key
        self.sw_disable_ephemeral, self._hint_disable_ephemeral = self._make_switch_row(
            body,
            "Force disable Ephemeral key",
            "Disables X25519 ephemeral key generation, rotation, and Forward Secrecy negotiation. "
            "All chats and file transfers fall back to static X25519 identity keys only.",
        )
        self.sw_disable_ephemeral.toggled.connect(self._on_toggle_disable_ephemeral)

        body.addStretch(1)
        return scroll

    def _on_toggle_screen_capture(self, checked: bool):
        if self._syncing:
            return
        configreader.set_block_screen_capture(checked)
        self.apply_screen_capture_protection(checked)
        if callable(self._on_screen_capture_changed):
            self._on_screen_capture_changed(checked)
        security_events.emit("SECURITY", "screen_capture_toggled", f"Block screen capture set to {checked}")
        self._notify_security_changed()

    def _prompt_passphrase_if_locked(self) -> str | None:
        if not vault.is_app_locked():
            return ""
        dlg = SetupAppLockDialog("confirm", parent=self)
        if dlg.exec() != dlg.DialogCode.Accepted:
            return None
        return dlg.old_passphrase

    def _on_toggle_force_tpm(self, checked: bool):
        if self._syncing:
            return
        if checked:
            if userdata.BOUND_BUILD:
                ok, detail = vault.probe_tpm_deep()
                if not ok:
                    QMessageBox.warning(
                        self,
                        "Deep TPM 2.0 Verification Failed",
                        f"Cannot enable Force TPM 2.0 because deep TPM 2.0 verification failed:\n\n{detail}",
                    )
                    self._sync_switches()
                    return
                if vault.protection_status() != "bound_tpm":
                    ans = QMessageBox.question(
                        self,
                        "Migrate Vault to TPM 2.0 (GVA1T)?",
                        "Your vault currently uses GVA1S (DPAPI-only). Enabling Force TPM 2.0 requires migrating "
                        "vault.dat to GVA1T (TPM 2.0). Migrate now?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    )
                    if ans != QMessageBox.StandardButton.Yes:
                        self._sync_switches()
                        return
                    pw = self._prompt_passphrase_if_locked()
                    if pw is None:
                        self._sync_switches()
                        return
                    try:
                        vault.migrate_vault_mode("T", passphrase=pw or None)
                    except Exception as exc:
                        QMessageBox.critical(self, "Migration Failed", str(exc))
                        self._sync_switches()
                        return
            else:
                ok, detail = vault.probe_tpm_hardware_local()
                if not ok:
                    QMessageBox.warning(
                        self,
                        "TPM 2.0 Hardware Unavailable",
                        f"No working TPM 2.0 device was detected on this machine:\n\n{detail}",
                    )
                    self._sync_switches()
                    return
            configreader.set_force_gva1s(False)
            configreader.set_force_tpm(True)
            security_events.emit("VAULT", "force_tpm_enabled", "Enabled Force TPM 2.0 enforcement")
        else:
            configreader.set_force_tpm(False)
            security_events.emit("VAULT", "force_tpm_disabled", "Disabled Force TPM 2.0 enforcement", level="WARN")
        self._sync_switches()
        self._notify_security_changed()

    def _on_toggle_force_gva1s(self, checked: bool):
        if self._syncing:
            return
        if checked:
            if not userdata.BOUND_BUILD:
                QMessageBox.information(
                    self,
                    "Dev Build Profile",
                    "Force GVA1S applies to signed Release builds running with GinkgoVaultService. "
                    "Dev builds already use local Windows DPAPI without TPM sealing.",
                )
                self._sync_switches()
                return
            ans = QMessageBox.warning(
                self,
                "Downgrade Vault to GVA1S (DPAPI-only)?",
                "This will re-wrap vault.dat to GVA1S and stop sealing the master key with TPM 2.0.\n"
                "Force TPM 2.0 will also be disabled.\n\nContinue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                self._sync_switches()
                return
            pw = self._prompt_passphrase_if_locked()
            if pw is None:
                self._sync_switches()
                return
            try:
                vault.migrate_vault_mode("S", passphrase=pw or None)
            except Exception as exc:
                QMessageBox.critical(self, "Vault Migration Failed", str(exc))
                self._sync_switches()
                return
            configreader.set_force_tpm(False)
            configreader.set_force_gva1s(True)
        else:
            configreader.set_force_gva1s(False)
            if userdata.BOUND_BUILD:
                ok, _detail = vault.probe_tpm_deep()
                if ok:
                    ans = QMessageBox.question(
                        self,
                        "Upgrade Vault Back to TPM 2.0 (GVA1T)?",
                        "TPM 2.0 passed deep verification. Re-seal vault.dat with TPM 2.0 (GVA1T) now?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    )
                    if ans == QMessageBox.StandardButton.Yes:
                        pw = self._prompt_passphrase_if_locked()
                        if pw is not None:
                            try:
                                vault.migrate_vault_mode("T", passphrase=pw or None)
                            except Exception as exc:
                                QMessageBox.warning(self, "TPM Upgrade Failed", str(exc))
        self._sync_switches()
        self._notify_security_changed()

    def _on_toggle_app_lock(self, checked: bool):
        if self._syncing:
            return
        if checked:
            dlg = SetupAppLockDialog("enable", parent=self)
            if dlg.exec() != dlg.DialogCode.Accepted:
                self._sync_switches()
                return
            try:
                vault_lock.enable_app_lock(dlg.new_passphrase, vault.VAULT_FILE)
                QMessageBox.information(
                    self,
                    "App Lock Enabled",
                    "Argon2id App Lock is now active. You will need your passphrase on next launch and after Windows lock.",
                )
            except Exception as exc:
                QMessageBox.critical(self, "App Lock Failed", str(exc))
        else:
            dlg = SetupAppLockDialog("disable", parent=self)
            if dlg.exec() != dlg.DialogCode.Accepted:
                self._sync_switches()
                return
            try:
                vault_lock.disable_app_lock(dlg.old_passphrase, vault.VAULT_FILE)
            except Exception as exc:
                QMessageBox.critical(self, "Disable App Lock Failed", str(exc))
        self._sync_switches()
        self._notify_security_changed()

    def _on_change_passphrase(self):
        if not vault.is_app_locked():
            return
        dlg = SetupAppLockDialog("change", parent=self)
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        try:
            vault_lock.change_passphrase(dlg.old_passphrase, dlg.new_passphrase, vault.VAULT_FILE)
            QMessageBox.information(self, "Passphrase Updated", "Your Argon2id app lock passphrase has been updated.")
        except Exception as exc:
            QMessageBox.critical(self, "Update Failed", str(exc))
        self._notify_security_changed()

    def _on_toggle_subkeys(self, checked: bool):
        if self._syncing:
            return
        action = "Enable Separate Vault Subkeys (HKDF-SHA256)" if checked else "Merge Back to Unified Vault Key"
        ans = QMessageBox.question(
            self,
            action,
            "This will atomically re-encrypt all local data including:\n"
            "• secrets.dat (identity domain)\n"
            "• history.db messages & blind index (history & index domains)\n"
            "• peers.json, fixed_groups.json, peer_prefs.json, window_state.json, resume_state.json (state domain)\n"
            "• voicenotes/, clipboard/, profile/, peer_photos/, default_avatars/, thumbs/ (media domain)\n\n"
            "A full pre-migration backup will be created automatically before switching. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            self._sync_switches()
            return
        try:
            res = vault.migrate_subkeys(
                checked,
                on_close_history=self._on_close_history,
                on_reopen_history=self._on_reopen_history,
            )
            QMessageBox.information(
                self,
                "Vault Subkey Migration Complete",
                f"Mode: {'Separated HKDF-SHA256 subkeys (5 domains)' if checked else 'Unified master key'}\n"
                f"Files migrated: {res.get('migrated_files', 0)}\n"
                f"History DB rekeyed: {'Yes' if res.get('history_rekeyed') else 'Not present'}\n"
                f"Pre-migration backup saved in backups/",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Subkey Migration Failed", str(exc))
        self._sync_switches()
        self._notify_security_changed()

    def _on_toggle_disable_file_enc(self, checked: bool):
        if self._syncing:
            return
        if checked:
            ans = QMessageBox.warning(
                self,
                "Disable Managed Media Encryption?",
                "Newly saved voice notes, clipboard images, avatars, and thumbnails will be stored UNENCRYPTED on disk.\n"
                "(vault.dat, secrets.dat, and history.db will remain encrypted.)\n\nContinue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                self._sync_switches()
                return
        configreader.set_disable_file_encryption(checked)
        security_events.emit(
            "VAULT", "file_encryption_toggled",
            f"Managed media encryption {'DISABLED' if checked else 'ENABLED'}",
            level="WARN" if checked else "INFO",
        )
        self._notify_security_changed()

    def _on_toggle_disable_vault_svc(self, checked: bool):
        if self._syncing:
            return
        if userdata.BOUND_BUILD:
            self._sync_switches()
            return
        configreader.set_disable_vault_service(checked)
        security_events.emit(
            "VAULT", "vault_service_toggled",
            f"Disable GinkgoVaultService (Dev) set to {checked}",
            level="WARN" if checked else "INFO",
        )
        self._notify_security_changed()

    def _on_toggle_disable_ephemeral(self, checked: bool):
        if self._syncing:
            return
        if checked:
            ans = QMessageBox.warning(
                self,
                "Force Disable Ephemeral Key?",
                "This disables X25519 ephemeral keys and turns off Forward Secrecy for messages and file transfers.\n"
                "Connections will use static X25519 identity keys only.\n\nContinue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                self._sync_switches()
                return
        configreader.set_force_disable_ephemeral_key(checked)
        net = self._get_net() if callable(self._get_net) else None
        if net is not None and hasattr(net, "set_force_disable_ephemeral_key"):
            try:
                net.set_force_disable_ephemeral_key(checked)
            except Exception as exc:
                userdata.log_ignored("set_force_disable_ephemeral_key", exc)
        security_events.emit(
            "NETWORK", "force_disable_ephemeral_toggled",
            f"Force disable Ephemeral key {'ENABLED (Forward Secrecy OFF)' if checked else 'DISABLED (Forward Secrecy active)'}",
            level="WARN" if checked else "INFO",
        )
        self._notify_security_changed()

    # ------------------------------------------------------------------
    # Tab 3: Adapters (Discovery-style horizontal cards + detailed info panel)
    # ------------------------------------------------------------------
    def _build_adapters_tab(self) -> QWidget:
        scroll, body = make_scroll_pane()
        title = QLabel("Network Adapter Binding")
        title.setFont(qfont("Bold", 15))
        title.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        body.addWidget(title)

        sub = QLabel(
            "Bind all Ginkgo sockets (Discovery UDP, Message TCP, File Transfer TCP, Call UDP) "
            "to a specific network interface, or leave on Auto to listen on all local interfaces."
        )
        sub.setWordWrap(True)
        sub.setFont(qfont("Regular", 9))
        sub.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        body.addWidget(sub)
        body.addSpacing(10)

        # Horizontal card strip (Discovery-style)
        self._cards_scroll = _HorizontalCardScroll()
        self._cards_host = QWidget()
        self._cards_host.setStyleSheet("background: transparent;")
        self._cards_lay = QHBoxLayout(self._cards_host)
        self._cards_lay.setContentsMargins(0, 4, 0, 4)
        self._cards_lay.setSpacing(12)
        self._cards_lay.addStretch(1)
        self._cards_scroll.setWidget(self._cards_host)
        body.addWidget(self._cards_scroll)

        body.addSpacing(14)

        # Large Detailed Network Information Panel
        info_card = self._card_frame()
        ic_lay = QVBoxLayout(info_card)
        ic_lay.setContentsMargins(20, 18, 20, 18)
        ic_lay.setSpacing(10)

        top_bar = QHBoxLayout()
        self._lbl_ad_title = QLabel("Select a Network Adapter")
        self._lbl_ad_title.setFont(qfont("Bold", 12))
        self._lbl_ad_title.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        top_bar.addWidget(self._lbl_ad_title, stretch=1)

        self._lbl_ad_badge = QLabel("")
        self._lbl_ad_badge.setFont(qfont("Bold", 8))
        top_bar.addWidget(self._lbl_ad_badge)
        ic_lay.addLayout(top_bar)

        self._lbl_ad_desc = QLabel("")
        self._lbl_ad_desc.setFont(qfont("Regular", 9))
        self._lbl_ad_desc.setWordWrap(True)
        self._lbl_ad_desc.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        ic_lay.addWidget(self._lbl_ad_desc)

        ic_lay.addWidget(_divider())

        self._ad_detail_labels: dict[str, QLabel] = {}
        detail_rows = [
            ("ipv4", "IPv4 Address"),
            ("subnet", "Subnet / Prefix"),
            ("broadcast", "Broadcast Address"),
            ("kind", "Interface Type"),
            ("ports", "Bound Ports"),
            ("active_bind", "Active Binding Policy"),
        ]
        for key, label_text in detail_rows:
            r = QHBoxLayout()
            r.setSpacing(12)
            k_lbl = QLabel(label_text)
            k_lbl.setFixedWidth(160)
            k_lbl.setFont(qfont("SemiBold", 9))
            k_lbl.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
            v_lbl = QLabel("-")
            v_lbl.setFont(qfont("Regular", 9.5))
            v_lbl.setWordWrap(True)
            v_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            v_lbl.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
            r.addWidget(k_lbl)
            r.addWidget(v_lbl, stretch=1)
            ic_lay.addLayout(r)
            self._ad_detail_labels[key] = v_lbl

        ic_lay.addSpacing(8)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.btn_bind_adapter = self._action_btn("Bind to Selected Adapter", primary=True)
        self.btn_bind_adapter.clicked.connect(self._on_bind_selected_adapter)
        self.btn_reset_adapter = self._action_btn("Reset to Auto")
        self.btn_reset_adapter.clicked.connect(self._on_reset_adapter)
        self.btn_refresh_adapters = self._action_btn("Refresh")
        self.btn_refresh_adapters.clicked.connect(self._refresh_adapters)
        btn_row.addWidget(self.btn_bind_adapter)
        btn_row.addWidget(self.btn_reset_adapter)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_refresh_adapters)
        ic_lay.addLayout(btn_row)

        body.addWidget(info_card)
        body.addStretch(1)
        return scroll

    def _refresh_adapters(self):
        bound_name, bound_ip = configreader.get_bound_adapter()
        primary_ip = get_local_ip()
        raw_ifaces = list_local_ipv4_interfaces()

        items: list[dict] = [
            {
                "is_auto": True,
                "name": "Auto (All Interfaces)",
                "desc": "Default multi-interface mode — listens on 0.0.0.0 and discovers across all active LAN/VPN adapters.",
                "ip": "",
                "prefix": 0,
                "cidr": "0.0.0.0/0",
                "broadcast": "All active subnets",
                "kind_label": "Automatic",
            }
        ]
        for iface in raw_ifaces:
            ip = iface.get("ip") or ""
            mask = iface.get("mask") or "255.255.255.0"
            name = iface.get("iface") or iface.get("name") or ip
            desc = iface.get("desc") or ""
            try:
                if iface.get("prefix") is not None:
                    net = ipaddress.IPv4Network(f"{ip}/{int(iface['prefix'])}", strict=False)
                else:
                    net = ipaddress.IPv4Network(f"{ip}/{mask}", strict=False)
                prefix = net.prefixlen
                cidr = str(net)
                bcast = str(net.broadcast_address)
            except ValueError:
                prefix = 24
                cidr = f"{ip}/24"
                bcast = "255.255.255.255"
            is_vpn = _is_vpn_iface(name, desc, ip)
            kind = "VPN / Tunnel" if is_vpn else ("Primary LAN" if ip == primary_ip else "LAN Interface")
            items.append({
                "is_auto": False,
                "name": name,
                "desc": desc or name,
                "ip": ip,
                "mask": mask,
                "prefix": prefix,
                "cidr": cidr,
                "broadcast": bcast,
                "kind_label": kind,
            })

        self._adapters_list = items
        # Keep previous selection or highlight currently bound adapter
        chosen = None
        prev_ip = (self._selected_adapter or {}).get("ip") if self._selected_adapter else None
        prev_name = (self._selected_adapter or {}).get("name") if self._selected_adapter else None
        if prev_name:
            for it in items:
                if it["name"] == prev_name and it["ip"] == prev_ip:
                    chosen = it
                    break
        if chosen is None:
            if bound_name or bound_ip:
                for it in items:
                    if not it["is_auto"] and (it["ip"] == bound_ip or it["name"] == bound_name):
                        chosen = it
                        break
            if chosen is None:
                chosen = items[0]
        self._selected_adapter = chosen
        self._rebuild_adapter_cards()
        self._render_selected_adapter()

    def _rebuild_adapter_cards(self):
        while self._cards_lay.count():
            it = self._cards_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()

        bound_name, bound_ip = configreader.get_bound_adapter()
        for info in self._adapters_list:
            if info["is_auto"]:
                is_bound = not (bound_name or bound_ip)
            else:
                is_bound = bool((bound_ip and info["ip"] == bound_ip) or (bound_name and info["name"] == bound_name))
            is_sel = (
                self._selected_adapter is not None
                and info["name"] == self._selected_adapter["name"]
                and info["ip"] == self._selected_adapter["ip"]
            )
            card = _AdapterCard(info, selected=is_sel, bound=is_bound, on_pick=self._on_pick_adapter)
            self._cards_lay.addWidget(card)
        self._cards_lay.addStretch(1)

    def _on_pick_adapter(self, info: dict):
        self._selected_adapter = dict(info)
        self._rebuild_adapter_cards()
        self._render_selected_adapter()

    def _render_selected_adapter(self):
        info = self._selected_adapter or {"is_auto": True, "name": "Auto (All Interfaces)", "ip": ""}
        bound_name, bound_ip = configreader.get_bound_adapter()
        live_bound = get_bound_adapter_info()

        self._lbl_ad_title.setText(info.get("name") or "Interface")
        self._lbl_ad_desc.setText(info.get("desc") or "")

        is_bound = (
            (not (bound_name or bound_ip)) if info.get("is_auto")
            else bool((bound_ip and info.get("ip") == bound_ip) or (bound_name and info.get("name") == bound_name))
        )
        if is_bound:
            self._lbl_ad_badge.setText("ACTIVE BINDING")
            self._lbl_ad_badge.setStyleSheet(
                "color: #2E9E6B; background-color: rgba(46,158,107,0.16);"
                " border: 1px solid rgba(46,158,107,0.45); border-radius: 8px; padding: 2px 10px;"
            )
        else:
            self._lbl_ad_badge.setText("NOT BOUND")
            self._lbl_ad_badge.setStyleSheet(
                f"color: {theme.text.secondary}; background: transparent;"
                f" border: 1px solid {theme.border.divider}; border-radius: 8px; padding: 2px 10px;"
            )

        self._ad_detail_labels["ipv4"].setText(info.get("ip") or "0.0.0.0 (All local IPv4 addresses)")
        self._ad_detail_labels["subnet"].setText(info.get("cidr") or "All local subnets")
        self._ad_detail_labels["broadcast"].setText(info.get("broadcast") or "-")
        self._ad_detail_labels["kind"].setText(info.get("kind_label") or "-")
        self._ad_detail_labels["ports"].setText(
            f"Discovery UDP {configreader.discovery_portu1}  ·  "
            f"Message TCP {configreader.message_portu1}  ·  "
            f"File TCP {configreader.file_portu1}  ·  "
            f"Call UDP Ephemeral"
        )
        if bound_name or bound_ip:
            if live_bound is not None and live_bound.get("active", True):
                live_name = live_bound.get("iface") or live_bound.get("name") or bound_name or live_bound.get("ip", "")
                policy = f"Bound to {live_name} ({live_bound.get('ip', '')}) — online"
            else:
                policy = f"Bound to {bound_name or bound_ip} — adapter currently offline/missing"
        else:
            policy = "Auto (all active interfaces)"
        self._ad_detail_labels["active_bind"].setText(policy)

        self.btn_bind_adapter.setText("Apply Auto Mode" if info.get("is_auto") else "Bind to Selected Adapter")
        self.btn_bind_adapter.setEnabled(not is_bound)
        self.btn_reset_adapter.setEnabled(bool(bound_name or bound_ip))

    def _on_bind_selected_adapter(self):
        info = self._selected_adapter
        if not info:
            return
        if info.get("is_auto"):
            self._on_reset_adapter()
            return
        name = info.get("name") or ""
        ip = info.get("ip") or ""
        try:
            configreader.set_bound_adapter(name, ip)
            if callable(self._on_adapter_bound):
                self._on_adapter_bound()
            security_events.emit("NET", "adapter_bound", f"Bound network sockets to {name} ({ip})")
            self._refresh_adapters()
            self._notify_security_changed()
        except Exception as exc:
            QMessageBox.warning(self, "Adapter Binding Failed", f"Could not bind to {name} ({ip}):\n\n{exc}")

    def _on_reset_adapter(self):
        try:
            configreader.set_bound_adapter("", "")
            if callable(self._on_adapter_bound):
                self._on_adapter_bound()
            security_events.emit("NET", "adapter_unbound", "Reset network adapter binding to Auto (all interfaces)")
            self._refresh_adapters()
            self._notify_security_changed()
        except Exception as exc:
            QMessageBox.warning(self, "Reset Adapter Failed", f"Could not reset adapter binding:\n\n{exc}")

    # ------------------------------------------------------------------
    # Tab 4: Chat Handling
    # ------------------------------------------------------------------
    def _build_chat_tab(self) -> QWidget:
        scroll, body = make_scroll_pane()
        title = QLabel("Chat Handling")
        title.setFont(qfont("Bold", 15))
        title.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        body.addWidget(title)
        body.addSpacing(8)

        self.sw_clear_inactive, _ = self._make_switch_row(
            body,
            "Clear inactive chat immediately",
            "Automatically deletes a peer's conversation from history.db and RAM as soon as the peer goes offline "
            "(after the selected grace period to ignore brief Wi-Fi drops).",
        )
        self.sw_clear_inactive.toggled.connect(self._on_toggle_clear_inactive)

        grace_row = QHBoxLayout()
        grace_row.setContentsMargins(4, 2, 4, 10)
        grace_lbl = QLabel("Offline grace period")
        grace_lbl.setFont(qfont("Medium", 9.5))
        grace_lbl.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        self.cmb_grace = QComboBox()
        self.cmb_grace.setFixedWidth(200)
        self.cmb_grace.addItem("Immediate (0 seconds)", 0)
        self.cmb_grace.addItem("30 seconds (Recommended)", 30)
        self.cmb_grace.addItem("60 seconds", 60)
        self.cmb_grace.currentIndexChanged.connect(self._on_grace_changed)
        grace_row.addWidget(grace_lbl)
        grace_row.addStretch(1)
        grace_row.addWidget(self.cmb_grace)
        body.addLayout(grace_row)

        body.addSpacing(10)

        # Deferred Message Deletion (history.db)
        self._defer_card = self._card_frame()
        dc_lay = QVBoxLayout(self._defer_card)
        dc_lay.setContentsMargins(18, 16, 18, 16)
        dc_lay.setSpacing(8)

        self._lbl_defer_title = QLabel("Deferred Message Deletion (history.db)")
        self._lbl_defer_title.setFont(qfont("SemiBold", 10.5))
        self._lbl_defer_title.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        dc_lay.addWidget(self._lbl_defer_title)

        self._lbl_defer_decl = QLabel("")
        self._lbl_defer_decl.setWordWrap(True)
        self._lbl_defer_decl.setFont(qfont("Regular", 9))
        self._lbl_defer_decl.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        dc_lay.addWidget(self._lbl_defer_decl)

        self._lbl_defer_stats = QLabel("")
        self._lbl_defer_stats.setWordWrap(True)
        self._lbl_defer_stats.setFont(qfont("Medium", 8.5))
        self._lbl_defer_stats.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        dc_lay.addWidget(self._lbl_defer_stats)

        ret_row = QHBoxLayout()
        ret_row.setContentsMargins(0, 4, 0, 2)
        self._lbl_defer_ret = QLabel("Keep deleted messages in history.db for")
        self._lbl_defer_ret.setFont(qfont("Medium", 9.5))
        self._lbl_defer_ret.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        self.cmb_deleted_retention = QComboBox()
        self.cmb_deleted_retention.setFixedWidth(220)
        self.cmb_deleted_retention.addItem("Immediate — 0 days (Default)", 0)
        self.cmb_deleted_retention.addItem("7 days", 7)
        self.cmb_deleted_retention.addItem("2 weeks (14 days)", 14)
        self.cmb_deleted_retention.addItem("1 month (30 days)", 30)
        self.cmb_deleted_retention.currentIndexChanged.connect(self._on_deleted_retention_changed)
        ret_row.addWidget(self._lbl_defer_ret)
        ret_row.addStretch(1)
        ret_row.addWidget(self.cmb_deleted_retention)
        dc_lay.addLayout(ret_row)

        purge_row = QHBoxLayout()
        purge_row.setContentsMargins(0, 4, 0, 0)
        self.btn_purge_deferred = self._action_btn("Purge Deferred Messages Now")
        self.btn_purge_deferred.clicked.connect(self._on_purge_deferred_now)
        purge_row.addWidget(self.btn_purge_deferred)
        purge_row.addStretch(1)
        dc_lay.addLayout(purge_row)

        body.addWidget(self._defer_card)
        body.addSpacing(10)

        self.sw_block_exe, _ = self._make_switch_row(
            body,
            "Block executable files",
            "Rejects executable and script extensions (.exe, .msi, .bat, .cmd, .ps1, .vbs, .js, .scr, .dll, .lnk, .hta, .jar, etc.) "
            "as well as disguised PE (MZ) and ELF binaries on incoming offers, received payloads, outgoing attachments, and local open.",
        )
        self.sw_block_exe.toggled.connect(self._on_toggle_block_exe)

        body.addStretch(1)
        return scroll

    def _history(self):
        return self._get_history() if callable(self._get_history) else None

    def _deferred_stats(self) -> dict:
        hist = self._history()
        if hist is not None and hasattr(hist, "deferred_deleted_stats"):
            try:
                return hist.deferred_deleted_stats()
            except Exception:
                pass
        try:
            from data.history_store import HistoryStore
            st = HistoryStore(userdata.HISTORY_DIR)
            try:
                return st.deferred_deleted_stats()
            finally:
                st.close()
        except Exception:
            return {"count": 0, "oldest_deleted_at": 0.0, "next_purge_at": 0.0}

    @staticmethod
    def _retention_label(days: int) -> str:
        return {
            0: "0 days (immediate permanent removal)",
            7: "7 days",
            14: "2 weeks (14 days)",
            30: "1 month (30 days)",
        }.get(int(days), f"{days} days")

    def _refresh_deferred_deletion_ui(self):
        clear_on = configreader.get_clear_inactive_chat()
        days = configreader.get_deleted_msg_retention_days()
        stats = self._deferred_stats()
        count = int(stats.get("count") or 0)
        next_purge = float(stats.get("next_purge_at") or 0.0)

        if clear_on:
            self._lbl_defer_decl.setText(
                "Unavailable while 'Clear inactive chat immediately' is active — offline conversations are "
                "permanently deleted immediately from history.db and RAM."
            )
        elif days == 0:
            self._lbl_defer_decl.setText(
                "Declaration: Messages deleted from the UI are permanently removed from history.db immediately (0 days)."
            )
        else:
            self._lbl_defer_decl.setText(
                f"Declaration: Messages deleted from the UI are kept encrypted in history.db for {self._retention_label(days)} "
                "before automatic permanent deletion. They remain hidden in chat, but are included in data exports "
                "explicitly tagged as deleted."
            )

        if count > 0:
            next_str = (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(next_purge))
                if next_purge > 0 else "scheduled"
            )
            self._lbl_defer_stats.setText(
                f"Pending deferred deleted messages in history.db: {count}  ·  Next auto-purge: {next_str}"
            )
        else:
            self._lbl_defer_stats.setText("Pending deferred deleted messages in history.db: 0")

        # Gray out deferred deletion controls when Clear Inactive Chat is ON
        self.cmb_deleted_retention.setEnabled(not clear_on)
        self._lbl_defer_title.setEnabled(not clear_on)
        self._lbl_defer_ret.setEnabled(not clear_on)
        self.btn_purge_deferred.setEnabled(count > 0)
        if clear_on:
            self._defer_card.setStyleSheet(
                f"QFrame {{ background-color: {theme.popup.background};"
                f" border: 1px solid {theme.border.divider}; border-radius: 14px; color: {theme.text.secondary}; }}"
            )
        else:
            self._defer_card.setStyleSheet(
                f"QFrame {{ background-color: {theme.popup.background};"
                f" border: 1px solid {theme.border.divider}; border-radius: 14px; }}"
            )

    def _on_deleted_retention_changed(self, idx: int):
        if self._syncing or idx < 0:
            return
        new_days = int(self.cmb_deleted_retention.itemData(idx) or 0)
        old_days = configreader.get_deleted_msg_retention_days()
        if new_days == old_days:
            return

        stats = self._deferred_stats()
        pending = int(stats.get("count") or 0)
        purge_now_if_zero = True

        if new_days == 0 and pending > 0:
            ans = QMessageBox.question(
                self,
                "Switch to Immediate Deletion (0 days)?",
                f"There are currently {pending} deferred deleted message(s) stored in history.db.\n\n"
                "Do you want to permanently purge those existing deferred messages right now?\n"
                "• Yes: Permanently purge all existing deferred messages now.\n"
                "• No: Keep existing deferred messages until their previous expiration; new deletions will be immediate.\n"
                "• Cancel: Keep the previous retention setting.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if ans == QMessageBox.StandardButton.Cancel:
                self._sync_switches()
                return
            purge_now_if_zero = (ans == QMessageBox.StandardButton.Yes)

        configreader.set_deleted_msg_retention_days(new_days)
        purged = 0
        hist = self._history()
        if hist is not None and hasattr(hist, "update_deleted_retention"):
            purged = hist.update_deleted_retention(new_days, purge_now_if_zero=purge_now_if_zero)
        elif pending > 0 and (new_days > 0 or purge_now_if_zero):
            from data.history_store import HistoryStore
            st = HistoryStore(userdata.HISTORY_DIR)
            try:
                purged, _dropped = st.update_deleted_retention(new_days, time.time())
            finally:
                st.close()

        security_events.emit(
            "CHAT", "deleted_msg_retention_changed",
            f"Deferred deleted message retention set to {new_days} day(s) (purged={purged})",
        )
        self._refresh_deferred_deletion_ui()
        self._notify_security_changed()

    def _on_purge_deferred_now(self):
        stats = self._deferred_stats()
        pending = int(stats.get("count") or 0)
        if pending <= 0:
            self._refresh_deferred_deletion_ui()
            return
        ans = QMessageBox.warning(
            self,
            "Purge Deferred Deleted Messages?",
            f"This will permanently delete all {pending} deferred deleted message(s) from history.db, "
            "remove their stored voice/clipboard attachments, and run VACUUM.\n\n"
            "They will no longer appear in future data exports. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        purged = 0
        hist = self._history()
        if hist is not None and hasattr(hist, "purge_all_deleted"):
            purged = hist.purge_all_deleted()
        else:
            from data.history_store import HistoryStore
            st = HistoryStore(userdata.HISTORY_DIR)
            try:
                purged, _dropped = st.purge_all_deleted()
            finally:
                st.close()
        security_events.emit(
            "CHAT", "deferred_deleted_purged",
            f"Manually purged {purged} deferred deleted message(s) from history.db",
        )
        QMessageBox.information(
            self,
            "Purge Complete",
            f"Permanently removed {purged} deferred deleted message(s) from history.db.",
        )
        self._refresh_deferred_deletion_ui()
        self._notify_security_changed()

    def _on_toggle_clear_inactive(self, checked: bool):
        if self._syncing:
            return
        configreader.set_clear_inactive_chat(checked)
        self.cmb_grace.setEnabled(checked)
        self._refresh_deferred_deletion_ui()
        security_events.emit(
            "CHAT", "clear_inactive_toggled",
            f"Clear inactive chat immediately set to {checked} (grace={configreader.get_clear_inactive_grace_sec()}s)",
        )
        self._notify_security_changed()

    def _on_grace_changed(self, idx: int):
        if self._syncing or idx < 0:
            return
        sec = int(self.cmb_grace.itemData(idx) or 0)
        configreader.set_clear_inactive_grace_sec(sec)
        security_events.emit("CHAT", "clear_inactive_grace_changed", f"Clear inactive chat grace period set to {sec}s")
        self._notify_security_changed()

    def _on_toggle_block_exe(self, checked: bool):
        if self._syncing:
            return
        configreader.set_block_executable_files(checked)
        security_events.emit("CHAT", "block_executables_toggled", f"Block executable files set to {checked}")
        self._notify_security_changed()

    # ------------------------------------------------------------------
    # State Sync
    # ------------------------------------------------------------------
    def _sync_switches(self):
        self._syncing = True
        try:
            self.sw_strict_ram.setChecked(configreader.get_strict_ram_usage())
            self.sw_screen_capture.setChecked(configreader.get_block_screen_capture())
            self.sw_force_tpm.setChecked(configreader.get_force_tpm())
            self.sw_force_gva1s.setChecked(configreader.get_force_gva1s())
            if not userdata.BOUND_BUILD:
                self.sw_force_gva1s.setEnabled(False)
            locked = vault.is_app_locked()
            self.sw_app_lock.setChecked(locked)
            self.btn_change_pw.setEnabled(locked)
            if locked:
                params = vault_lock.get_lock_params(vault.VAULT_FILE) or {}
                self._hint_app_lock.setText(
                    f"Active — {params.get('kdf', 'Argon2id')} "
                    f"({params.get('memory_kib', 65536) // 1024} MiB, {params.get('iterations', 3)} iter, "
                    f"{params.get('lanes', 4)} lanes) + {params.get('cipher', 'ChaCha20-Poly1305')}."
                )
            self.sw_subkeys.setChecked(vault.subkeys_enabled())
            self.sw_disable_file_enc.setChecked(configreader.get_disable_file_encryption())
            if userdata.BOUND_BUILD:
                self.sw_disable_vault_svc.setChecked(False)
                self.sw_disable_vault_svc.setEnabled(False)
            else:
                self.sw_disable_vault_svc.setEnabled(True)
                self.sw_disable_vault_svc.setChecked(configreader.get_disable_vault_service())
            self.sw_disable_ephemeral.setChecked(configreader.get_force_disable_ephemeral_key())

            clear_on = configreader.get_clear_inactive_chat()
            self.sw_clear_inactive.setChecked(clear_on)
            self.cmb_grace.setEnabled(clear_on)
            grace = configreader.get_clear_inactive_grace_sec()
            matched_idx = 1
            for i in range(self.cmb_grace.count()):
                if int(self.cmb_grace.itemData(i)) == grace:
                    matched_idx = i
                    break
            self.cmb_grace.setCurrentIndex(matched_idx)

            ret_days = configreader.get_deleted_msg_retention_days()
            ret_idx = 0
            for i in range(self.cmb_deleted_retention.count()):
                if int(self.cmb_deleted_retention.itemData(i)) == ret_days:
                    ret_idx = i
                    break
            self.cmb_deleted_retention.setCurrentIndex(ret_idx)
            self.sw_block_exe.setChecked(configreader.get_block_executable_files())
        finally:
            self._syncing = False

    def refresh_all(self):
        self._sync_switches()
        self._refresh_ram_stats()
        self._refresh_adapters()
        self._refresh_deferred_deletion_ui()
