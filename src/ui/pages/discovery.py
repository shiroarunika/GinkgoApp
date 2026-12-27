import ipaddress
import time

from PySide6.QtCore import (
    QEasingCurve, QParallelAnimationGroup, QPoint, QPropertyAnimation,
    QSequentialAnimationGroup, QSize, Qt, QTimer,
)
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from data.handled_log import log_handled as _log_handled

from appearance import qfont, theme
from appearance import styles as _styles
from config import reader as configreader
from core import network_profiles as network_profiles
from networking.shared import (
    get_local_ip, identity_available, is_usable_ip, list_local_ipv4_interfaces,
    my_public_key_b64, parse_invite_token,
)
from ui.pages.settings_widgets import _NetJob, _configure_scroll_area, _switch_divider
from utils import icons as icons

_CARD_WIDTH = 198
_CARD_HEIGHT = 152
_CARD_SPACING = 14
_PROFILE_CACHE_TTL = 10.0
_VPN_KEYWORDS = (
    "vpn", "tailscale", "zerotier", "wireguard", "hamachi",
    "wintun", "openvpn", "radmin", "nebula", "nordlynx", "cloudflare", "warp",
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _horizontal_scrollbar_qss() -> str:
    return f"""
    QScrollBar:horizontal {{
        border: 0px;
        background: transparent;
        height: 8px;
        margin: 2px 0px 0px 0px;
    }}
    QScrollBar::handle:horizontal {{
        background-color: {theme.scrollbar.handle};
        border-radius: 4px;
        min-width: 36px;
    }}
    QScrollBar::handle:horizontal:hover {{
        background-color: {theme.scrollbar.handle_hover};
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
        width: 0px;
        height: 0px;
        border: none;
    }}
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
        background: none;
    }}
    """


def _is_vpn_interface(name: str, desc: str, ip: str) -> bool:
    low = f"{name} {desc}".lower()
    if any(kw in low for kw in _VPN_KEYWORDS):
        return True
    try:
        return ipaddress.ip_address(ip) in _CGNAT_NET
    except ValueError:
        return False


def _format_profile_category(cat: str) -> str:
    raw = (cat or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("domain"):
        return "Domain"
    return raw


def _populate_network_labels(
    lbl_name: QLabel,
    lbl_sub: QLabel,
    lbl_role: QLabel,
    lbl_disc: QLabel,
    lbl_msg: QLabel,
    lbl_file: QLabel,
    info: dict,
):
    name = info.get("name") or "Network"
    ip = info.get("ip") or "-"
    tag = info.get("tag") or ""
    sub = f"{ip}  ·  {tag}" if tag else ip
    role = "Primary IP" if info.get("is_primary") else "Secondary IP"
    disc_val = str(info.get("disc_port")) if info.get("disc_enabled") else "Disabled"
    msg_val = str(info.get("msg_port", configreader.message_portu1))
    file_val = str(info.get("file_port", configreader.file_portu1))

    lbl_name.setText(name)
    lbl_sub.setText(sub)
    lbl_role.setText(role)
    lbl_disc.setText(f"Discovery UDP: {disc_val}")
    lbl_msg.setText(f"Message TCP: {msg_val}")
    lbl_file.setText(f"File transfer TCP: {file_val}")


def _make_network_info_layout(parent_widget: QWidget, margins: tuple[int, int, int, int]):
    lay = QVBoxLayout(parent_widget)
    lay.setContentsMargins(*margins)
    lay.setSpacing(2)

    lbl_name = QLabel()
    lbl_name.setTextFormat(Qt.TextFormat.PlainText)
    lbl_name.setFont(qfont("SemiBold", 10))
    lbl_name.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
    lay.addWidget(lbl_name)

    lbl_sub = QLabel()
    lbl_sub.setTextFormat(Qt.TextFormat.PlainText)
    lbl_sub.setFont(qfont("Regular", 8.5))
    lbl_sub.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
    lay.addWidget(lbl_sub)

    lay.addSpacing(10)

    lbl_role = QLabel()
    lbl_role.setTextFormat(Qt.TextFormat.PlainText)
    lbl_role.setFont(qfont("SemiBold", 10))
    lbl_role.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
    lay.addWidget(lbl_role)

    lbl_disc = QLabel()
    lbl_msg = QLabel()
    lbl_file = QLabel()
    for lbl in (lbl_disc, lbl_msg, lbl_file):
        lbl.setTextFormat(Qt.TextFormat.PlainText)
        lbl.setFont(qfont("Regular", 8))
        lbl.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        lay.addWidget(lbl)

    lay.addStretch(1)
    return lbl_name, lbl_sub, lbl_role, lbl_disc, lbl_msg, lbl_file


class _HorizontalCardScroll(QScrollArea):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }" + _horizontal_scrollbar_qss()
        )
        self.viewport().setStyleSheet("QWidget#qt_scrollarea_viewport { background: transparent; }")
        self.setFixedHeight(_CARD_HEIGHT + 16)

    def wheelEvent(self, event):
        bar = self.horizontalScrollBar()
        if bar is not None and bar.maximum() > 0:
            delta = event.angleDelta().y() or event.angleDelta().x()
            if delta:
                bar.setValue(bar.value() - delta)
                event.accept()
                return
        super().wheelEvent(event)


class _NetworkCardButton(QPushButton):

    def __init__(self, info: dict, on_pick, parent=None):
        super().__init__(parent)
        self._info = dict(info)
        self.setObjectName("netSelectCard")
        self.setFixedSize(_CARD_WIDTH, _CARD_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(f"""
            QPushButton#netSelectCard {{
                background-color: {theme.popup.background};
                border: 1px solid {theme.border.divider};
                border-radius: 14px;
                text-align: left;
            }}
            QPushButton#netSelectCard:hover {{
                background-color: {theme.popup.item_hover};
            }}
            QPushButton#netSelectCard:pressed {{
                background-color: {theme.popup.item_press};
            }}
        """)
        labels = _make_network_info_layout(self, (16, 14, 16, 14))
        for lbl in labels:
            lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._labels = labels
        _populate_network_labels(*labels, self._info)
        self.clicked.connect(lambda _=False: on_pick(self._info))

    def update_info(self, info: dict):
        self._info = dict(info)
        _populate_network_labels(*self._labels, self._info)


class DiscoveryUI(QWidget):

    def __init__(self, parent=None, get_net=None):
        super().__init__(parent)
        self._get_net = get_net
        self._my_pk = ""
        self._last_token = ""
        self._networks: list[dict] = []
        self._selected_ip: str = ""
        self._profile_map: dict[str, str] = {}
        self._profile_cached_at = 0.0
        self._profile_scanning = False
        self._jobs: set[_NetJob] = set()
        self._closing = False
        self._page_anim = None
        self._page_anim_targets = []
        self._page_anim_faded = []
        self._page_anim_pending = False
        self.setStyleSheet(theme.stylesheet_for("settings_page"))
        self._build()

    def _net(self):
        return self._get_net() if callable(self._get_net) else None

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        top_wrap = QWidget()
        self._top_wrap = top_wrap
        top_wrap.setStyleSheet("background: transparent;")
        top_lay = QHBoxLayout(top_wrap)
        top_lay.setContentsMargins(16, 12, 20, 12)
        top_lay.setSpacing(10)

        self.btn_back = QPushButton()
        _back = icons.icon("exit_setting", 22, tint=theme.text.primary)
        if _back is not None:
            self.btn_back.setIcon(_back)
            self.btn_back.setIconSize(QSize(22, 22))
        else:
            self.btn_back.setText("←")
        self.btn_back.setFixedSize(34, 34)
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                color: {theme.text.primary}; font-size: 16pt; font-weight: bold;
                border-radius: 17px;
            }}
            QPushButton:hover {{ background-color: {theme.settings_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.settings_button.pressed}; }}
        """)
        top_lay.addWidget(self.btn_back)

        header = QLabel("Discovery")
        header.setFont(qfont("Bold", 14))
        top_lay.addWidget(header)
        top_lay.addStretch(1)
        outer.addWidget(top_wrap)
        self._top_divider = _switch_divider()
        outer.addWidget(self._top_divider)

        scroll = QScrollArea()
        self._scroll = scroll
        _configure_scroll_area(scroll)
        content = QWidget()
        content.setObjectName("discoveryScrollContent")
        content.setStyleSheet("QWidget#discoveryScrollContent { background: transparent; }")
        c_outer = QHBoxLayout(content)
        c_outer.setContentsMargins(28, 32, 28, 28)
        c_outer.setSpacing(0)

        body = QWidget()
        self._body = body
        body.setObjectName("discoveryBody")
        body.setStyleSheet("QWidget#discoveryBody { background: transparent; }")
        body.setMaximumWidth(860)
        body.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        c_outer.addStretch(1)
        c_outer.addWidget(body, stretch=100)
        c_outer.addStretch(1)

        root = QVBoxLayout(body)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(18)

        self._cards_scroll = _HorizontalCardScroll()
        cards_wrap = QWidget()
        cards_wrap.setStyleSheet("background: transparent;")
        self._cards_row = QHBoxLayout(cards_wrap)
        self._cards_row.setContentsMargins(0, 0, 0, 4)
        self._cards_row.setSpacing(_CARD_SPACING)
        self._cards_row.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._cards_scroll.setWidget(cards_wrap)
        root.addWidget(self._cards_scroll)

        container = QFrame()
        container.setObjectName("inviteContainer")
        container.setStyleSheet(
            f"QFrame#inviteContainer {{ background-color: {theme.popup.background};"
            f" border: 1px solid {theme.border.divider}; border-radius: 14px; }}"
        )
        cont_lay = QHBoxLayout(container)
        cont_lay.setContentsMargins(20, 18, 20, 18)
        cont_lay.setSpacing(20)

        input_qss = (
            f"QLineEdit {{ background-color: {theme.dialog.input_background};"
            f" color: {theme.text.primary}; border: 1px solid {theme.dialog.input_border};"
            f" border-radius: 8px; padding: 6px 10px; }}"
            f"QLineEdit:focus {{ border: 1px solid {theme.dialog.input_focus}; }}"
        )
        btn_primary_qss = _styles.dialog_button(theme, "primary", radius=8, padding="6px 14px")

        left_col = QVBoxLayout()
        left_col.setContentsMargins(0, 2, 0, 2)
        left_col.setSpacing(6)

        lbl_invite = QLabel("Invite token")
        lbl_invite.setFont(qfont("SemiBold", 11))
        lbl_invite.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        left_col.addWidget(lbl_invite)

        lbl_addr = QLabel("Your address invite token, use for VPN or High level security")
        lbl_addr.setFont(qfont("Regular", 8.5))
        lbl_addr.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        lbl_addr.setWordWrap(True)
        left_col.addWidget(lbl_addr)

        invite_row = QHBoxLayout()
        invite_row.setContentsMargins(0, 2, 0, 0)
        invite_row.setSpacing(10)

        self.edit_invite_token = QLineEdit()
        self.edit_invite_token.setReadOnly(True)
        self.edit_invite_token.setPlaceholderText("Select a network above to generate an invite token")
        self.edit_invite_token.setStyleSheet(input_qss)
        invite_row.addWidget(self.edit_invite_token, stretch=1)

        self.btn_copy_token = QPushButton("Copy token")
        self.btn_copy_token.setFixedWidth(104)
        self.btn_copy_token.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_copy_token.setStyleSheet(btn_primary_qss)
        self.btn_copy_token.clicked.connect(self._copy_invite_token)
        invite_row.addWidget(self.btn_copy_token)
        left_col.addLayout(invite_row)

        self.lbl_invite_status = QLabel("")
        self.lbl_invite_status.setFont(qfont("Regular", 8))
        self.lbl_invite_status.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        self.lbl_invite_status.setWordWrap(True)
        self.lbl_invite_status.hide()
        left_col.addWidget(self.lbl_invite_status)

        left_col.addSpacing(10)

        lbl_paste = QLabel("Connect with a colleague's invite token")
        lbl_paste.setFont(qfont("SemiBold", 11))
        lbl_paste.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        left_col.addWidget(lbl_paste)

        token_row = QHBoxLayout()
        token_row.setContentsMargins(0, 2, 0, 0)
        token_row.setSpacing(10)

        self.edit_token = QLineEdit()
        self.edit_token.setPlaceholderText("Paste ginkgo://… token")
        self.edit_token.setStyleSheet(input_qss)
        self.edit_token.textChanged.connect(self._on_token_text_changed)
        self.edit_token.returnPressed.connect(self._connect_with_token)
        token_row.addWidget(self.edit_token, stretch=1)

        self.btn_connect = QPushButton("Connect")
        self.btn_connect.setFixedWidth(104)
        self.btn_connect.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_connect.setStyleSheet(btn_primary_qss)
        self.btn_connect.clicked.connect(self._connect_with_token)
        token_row.addWidget(self.btn_connect)
        left_col.addLayout(token_row)

        self.lbl_connect_status = QLabel("")
        self.lbl_connect_status.setFont(qfont("Regular", 8))
        self.lbl_connect_status.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        self.lbl_connect_status.setWordWrap(True)
        self.lbl_connect_status.hide()
        left_col.addWidget(self.lbl_connect_status)
        left_col.addStretch(1)

        cont_lay.addLayout(left_col, stretch=1)

        self._selected_card = QFrame()
        self._selected_card.setObjectName("selectedNetCard")
        self._selected_card.setFixedWidth(216)
        self._selected_card.setMinimumHeight(_CARD_HEIGHT)
        self._selected_card.setStyleSheet(
            f"QFrame#selectedNetCard {{ background-color: {theme.dialog.input_background};"
            f" border: 1px solid {theme.border.divider}; border-radius: 12px; }}"
        )
        self._selected_labels = _make_network_info_layout(self._selected_card, (16, 14, 16, 14))
        cont_lay.addWidget(self._selected_card, 0, Qt.AlignmentFlag.AlignTop)

        root.addWidget(container)
        root.addStretch(1)

        scroll.setWidget(content)
        outer.addWidget(scroll, stretch=1)

        self._refresh_identity()

    def _collect_networks(self) -> list[dict]:
        net = self._net()
        active_ip = getattr(net, "local_ip", "") if net is not None else ""
        if not active_ip:
            try:
                cand = get_local_ip()
                if is_usable_ip(cand):
                    active_ip = cand
            except Exception:
                active_ip = ""

        try:
            ifaces = list_local_ipv4_interfaces(check_static=False)
        except Exception:
            ifaces = []

        allow_disc = configreader.get_allow_broadcast_discovery()
        disc_port = configreader.discovery_portu1
        msg_port = configreader.message_portu1
        file_port = configreader.file_portu1

        entries = []
        seen_ips = set()
        for item in ifaces:
            ip = item.get("ip") or ""
            if not ip or ip in seen_ips:
                continue
            seen_ips.add(ip)
            iface = item.get("iface") or "Network"
            desc = item.get("desc") or ""
            is_virtual = bool(item.get("is_virtual"))
            is_primary = bool(active_ip and ip == active_ip)
            tag = self._profile_map.get(ip) or self._profile_map.get(f"name:{iface.lower()}") or ""
            if not tag:
                if _is_vpn_interface(iface, desc, ip):
                    tag = "VPN"
                elif is_virtual:
                    tag = "Virtual"
            entries.append({
                "name": iface,
                "ip": ip,
                "tag": tag,
                "is_primary": is_primary,
                "disc_enabled": bool(is_primary and allow_disc),
                "disc_port": disc_port,
                "msg_port": msg_port,
                "file_port": file_port,
            })

        if active_ip and active_ip not in seen_ips:
            tag = self._profile_map.get(active_ip) or ("VPN" if _is_vpn_interface("", "", active_ip) else "")
            entries.insert(0, {
                "name": "Primary Network",
                "ip": active_ip,
                "tag": tag,
                "is_primary": True,
                "disc_enabled": bool(allow_disc),
                "disc_port": disc_port,
                "msg_port": msg_port,
                "file_port": file_port,
            })

        entries.sort(key=lambda e: (not e["is_primary"],))
        return entries

    def _clear_cards(self):
        while self._cards_row.count():
            item = self._cards_row.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _render_network_cards(self):
        self._clear_cards()
        self._networks = self._collect_networks()
        if not self._networks:
            empty = QLabel("No active network adapters found.")
            empty.setFont(qfont("Regular", 9))
            empty.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
            self._cards_row.addWidget(empty)
            self._selected_ip = ""
            _populate_network_labels(*self._selected_labels, {
                "name": "No network",
                "ip": "-",
                "tag": "",
                "is_primary": False,
                "disc_enabled": False,
                "disc_port": configreader.discovery_portu1,
                "msg_port": configreader.message_portu1,
                "file_port": configreader.file_portu1,
            })
            self._update_invite_token()
            return

        for info in self._networks:
            card = _NetworkCardButton(info, self._select_network)
            self._cards_row.addWidget(card)

        chosen = next((n for n in self._networks if n["ip"] == self._selected_ip), self._networks[0])
        self._select_network(chosen)

    def _select_network(self, info: dict):
        self._selected_ip = info.get("ip") or ""
        _populate_network_labels(*self._selected_labels, info)
        self._update_invite_token()

    def _update_invite_token(self):
        net = self._net()
        token = ""
        if net is not None and self._selected_ip:
            token = net.make_invite_token(self._selected_ip)
        self.edit_invite_token.setText(token)
        self.edit_invite_token.setCursorPosition(0)
        self.btn_copy_token.setEnabled(bool(token and self._my_pk))

    def _request_profile_scan(self):
        if self._closing or self._profile_scanning or not network_profiles.supported():
            return
        now = time.monotonic()
        if self._profile_map and (now - self._profile_cached_at) < _PROFILE_CACHE_TTL:
            return
        self._profile_scanning = True
        job = _NetJob(network_profiles.list_networks, self)
        self._jobs.add(job)

        def _done(networks, _err):
            self._profile_scanning = False
            if self._closing:
                return
            if isinstance(networks, list):
                pmap: dict[str, str] = {}
                for entry in networks:
                    cat = _format_profile_category(entry.get("category", ""))
                    if not cat:
                        continue
                    ip = (entry.get("ip") or "").strip()
                    adapter = (entry.get("adapter_name") or "").strip().lower()
                    if ip:
                        pmap[ip] = cat
                    if adapter:
                        pmap[f"name:{adapter}"] = cat
                self._profile_map = pmap
                self._profile_cached_at = time.monotonic()
                self._render_network_cards()

        job.done.connect(_done)
        job.finished.connect(lambda j=job: self._jobs.discard(j))
        job.finished.connect(job.deleteLater)
        job.start()

    _PAGE_FADE_MS = 90

    def _stop_page_animation(self):
        self._page_anim_pending = False
        anim, self._page_anim = self._page_anim, None
        if anim is not None:
            try:
                anim.stop()
                anim.deleteLater()
            except RuntimeError:
                _log_handled("[DISCOVERY] _stop_page_animation | Could not stop page animation")
        targets, self._page_anim_targets = self._page_anim_targets, []
        for widget, pos in targets:
            try:
                widget.move(pos)
            except RuntimeError:
                _log_handled("[DISCOVERY] _stop_page_animation | Could not restore widget position")
        faded, self._page_anim_faded = self._page_anim_faded, []
        for w in (*faded, self, self._top_wrap, self._top_divider, self._body):
            if w is not None:
                try:
                    if w.graphicsEffect() is not None:
                        w.setGraphicsEffect(None)
                except RuntimeError:
                    _log_handled("[DISCOVERY] _stop_page_animation | Could not clear widget effect")

    def _play_open_animation(self):
        if not self._page_anim_pending or self._closing or not self.isVisible() or configreader.remove_animations:
            self._stop_page_animation()
            return
        self._page_anim_pending = False
        if self.layout() is not None:
            self.layout().activate()
        if self._scroll.widget() is not None and self._scroll.widget().layout() is not None:
            self._scroll.widget().layout().activate()

        group = QParallelAnimationGroup(self)
        targets = []
        faded = []

        for widget in (self._top_wrap, self._top_divider):
            if widget is None:
                continue
            end_pos = widget.pos()
            start_pos = QPoint(end_pos.x() - 20, end_pos.y())
            widget.move(start_pos)
            targets.append((widget, end_pos))

            pos_anim = QPropertyAnimation(widget, b"pos", group)
            pos_anim.setDuration(100)
            pos_anim.setStartValue(start_pos)
            pos_anim.setEndValue(end_pos)
            pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(pos_anim)

            eff = widget.graphicsEffect()
            if not isinstance(eff, QGraphicsOpacityEffect):
                eff = QGraphicsOpacityEffect(widget)
                eff.setOpacity(0.0)
                widget.setGraphicsEffect(eff)
            faded.append(widget)
            fade = QPropertyAnimation(eff, b"opacity", group)
            fade.setDuration(self._PAGE_FADE_MS)
            fade.setStartValue(0.0)
            fade.setEndValue(1.0)
            fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(fade)

        body = self._body
        if body is not None:
            h = max(self._scroll.height(), 240)
            offset = max(16, int(round(h * 0.05)))
            end_pos = body.pos()
            start_pos = QPoint(end_pos.x(), end_pos.y() + offset)
            body.move(start_pos)
            targets.append((body, end_pos))

            pos_anim = QPropertyAnimation(body, b"pos", group)
            pos_anim.setDuration(240)
            pos_anim.setStartValue(start_pos)
            pos_anim.setEndValue(end_pos)
            pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(pos_anim)

            eff = body.graphicsEffect()
            if not isinstance(eff, QGraphicsOpacityEffect):
                eff = QGraphicsOpacityEffect(body)
                eff.setOpacity(0.0)
                body.setGraphicsEffect(eff)
            faded.append(body)
            fade_seq = QSequentialAnimationGroup(group)
            fade_seq.addPause(30)
            fade = QPropertyAnimation(eff, b"opacity", fade_seq)
            fade.setDuration(260)
            fade.setStartValue(0.0)
            fade.setEndValue(1.0)
            fade.setEasingCurve(QEasingCurve.Type.OutQuad)
            fade_seq.addAnimation(fade)
            group.addAnimation(fade_seq)

        self._page_anim = group
        self._page_anim_targets = targets
        self._page_anim_faded = faded

        def _cleanup():
            if self._page_anim is not group:
                return
            self._page_anim = None
            saved, self._page_anim_targets = self._page_anim_targets, []
            saved_faded, self._page_anim_faded = self._page_anim_faded, []
            for w, pos in saved:
                try:
                    w.move(pos)
                except RuntimeError:
                    _log_handled("[DISCOVERY] _play_open_animation | Could not restore widget position")
            for w in saved_faded:
                try:
                    w.setGraphicsEffect(None)
                except RuntimeError:
                    _log_handled("[DISCOVERY] _play_open_animation | Could not clear widget effect")
            group.deleteLater()

        group.finished.connect(_cleanup)
        group.start()

    def play_close_animation(self, on_finished=None):
        self._stop_page_animation()
        if self._closing or not self.isVisible() or configreader.remove_animations:
            if callable(on_finished):
                on_finished()
            return
        if self.layout() is not None:
            self.layout().activate()

        effect = QGraphicsOpacityEffect(self)
        effect.setOpacity(1.0)
        self.setGraphicsEffect(effect)

        group = QParallelAnimationGroup(self)

        fade_seq = QSequentialAnimationGroup(group)
        fade_seq.addPause(80)
        fade_anim = QPropertyAnimation(effect, b"opacity", fade_seq)
        fade_anim.setDuration(self._PAGE_FADE_MS)
        fade_anim.setStartValue(1.0)
        fade_anim.setEndValue(0.0)
        fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        fade_seq.addAnimation(fade_anim)
        group.addAnimation(fade_seq)

        targets = []
        for widget in (self._top_wrap, self._top_divider, self._scroll):
            if widget is None:
                continue
            rest_pos = widget.pos()
            out_pos = QPoint(rest_pos.x() - 20, rest_pos.y())
            targets.append((widget, rest_pos))

            seq = QSequentialAnimationGroup(group)
            seq.addPause(60)
            anim = QPropertyAnimation(widget, b"pos", seq)
            anim.setDuration(100)
            anim.setStartValue(rest_pos)
            anim.setEndValue(out_pos)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            seq.addAnimation(anim)
            group.addAnimation(seq)

        self._page_anim = group
        self._page_anim_targets = targets
        self._page_anim_faded = [self]

        def _cleanup():
            if self._page_anim is not group:
                return
            self._page_anim = None
            saved, self._page_anim_targets = self._page_anim_targets, []
            self._page_anim_faded = []
            for w, pos in saved:
                try:
                    w.move(pos)
                except RuntimeError:
                    _log_handled("[DISCOVERY] play_close_animation | Could not restore widget position")
            try:
                self.setGraphicsEffect(None)
            except RuntimeError:
                _log_handled("[DISCOVERY] play_close_animation | Could not clear page effect")
            group.deleteLater()
            if callable(on_finished):
                on_finished()

        group.finished.connect(_cleanup)
        group.start()

    def resizeEvent(self, event):
        if self._page_anim is not None or self._page_anim_pending:
            self._stop_page_animation()
        super().resizeEvent(event)

    def hideEvent(self, event):
        self._stop_page_animation()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_identity()
        self._request_profile_scan()
        if not event.spontaneous() and not self._closing:
            self._stop_page_animation()
            if configreader.remove_animations:
                return
            pre_faded = []
            for w in (self._top_wrap, self._top_divider, self._body):
                if w is not None:
                    eff = QGraphicsOpacityEffect(w)
                    eff.setOpacity(0.0)
                    w.setGraphicsEffect(eff)
                    pre_faded.append(w)
            self._page_anim_faded = pre_faded
            self._page_anim_pending = True
            QTimer.singleShot(0, self._play_open_animation)

    def _refresh_identity(self):
        self._my_pk = my_public_key_b64() if identity_available() else ""
        self._render_network_cards()

    def _copy_invite_token(self):
        token = self.edit_invite_token.text().strip()
        if not token:
            net = self._net()
            token = net.make_invite_token(self._selected_ip) if (net is not None and self._selected_ip) else ""
        if not token:
            self.lbl_invite_status.setText(
                "No valid IPv4 address or identity key is available to generate an invite token."
            )
            self.lbl_invite_status.show()
            return
        QApplication.clipboard().setText(token)
        original = self.btn_copy_token.property("orig_text")
        if not original:
            original = self.btn_copy_token.text()
            self.btn_copy_token.setProperty("orig_text", original)
        self.btn_copy_token.setText("Copied ✓")
        QTimer.singleShot(1500, self.btn_copy_token, lambda b=self.btn_copy_token, t=original: b.setText(t))
        self.lbl_invite_status.setText(
            "Token copied. Send it to your colleague so they can connect directly."
        )
        self.lbl_invite_status.show()

    def _on_token_text_changed(self, text: str):
        self.lbl_connect_status.setText("")
        self.lbl_connect_status.hide()
        if parse_invite_token(text) is not None and text.strip() != self._last_token:
            self._connect_with_token()

    def _connect_with_token(self):
        net = self._net()
        text = self.edit_token.text().strip()
        if net is None:
            return
        self._last_token = text
        status, detail = net.connect_with_token(text)
        msg = {
            "sent": (
                f"Connecting to {detail}… The expected key fingerprint is registered, so a different "
                "key claiming this ID is rejected from the first packet. The peer appears in your "
                "contact list once it answers."
            ),
            "invalid": "Not a valid invite token. It looks like ginkgo://<ip>|<id>|<fingerprint>.",
            "self": "That is your own invite token.",
            "no_identity": "Your identity key is not available, so no secure connection can be made.",
            "blocked": f"\"{detail}\" is blocked. Unblock the peer first.",
            "fingerprint_conflict": (
                f"The fingerprint in this token differs from the key you already trust "
                f"for \"{detail}\". Nothing was sent. Check with your colleague."
            ),
        }.get(status, "Unexpected result.")
        self.lbl_connect_status.setText(msg)
        self.lbl_connect_status.show()

    def stop_background_jobs(self, timeout_ms: int = 5000):
        self._closing = True
        self._stop_page_animation()
        for job in list(self._jobs):
            try:
                if job.isRunning():
                    job.wait(timeout_ms)
            except RuntimeError:
                _log_handled("[DISCOVERY] stop_background_jobs | Could not wait for discovery job")
        self._jobs.clear()

    def closeEvent(self, event):
        self.stop_background_jobs()
        super().closeEvent(event)
