import time

from PySide6.QtCore import (
    QEasingCurve, QParallelAnimationGroup, QPoint, QPropertyAnimation, QSize, Qt,
)
from PySide6.QtWidgets import (
    QComboBox, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QRadioButton, QStackedWidget, QVBoxLayout, QWidget,
)

from appearance import qfont, theme
from config import reader as configreader
from core import firewall as firewall
from core import network_profiles as network_profiles
from data import userdata
from networking import ip_reply_presence_enabled
from utils import icons as icons
from ui.pages.settings_widgets import (
    _NetJob, _begin_section, _hint_label, _section_title, _switch_group,
    make_android_card, make_scroll_pane, page_title, restart_application, small_button, sync_switches,
)


class NetworkTabMixin:
    def _build_network_page(self) -> QWidget:
        self._net_stack = QStackedWidget()

        scroll0, root0 = make_scroll_pane()
        root0.addWidget(page_title("Network"))

        sec_running = _begin_section(root0, "Running connection", add_divider=False)
        info_card = make_android_card()
        info_lay = QVBoxLayout(info_card)
        info_lay.setContentsMargins(16, 12, 16, 12)
        info_lay.setSpacing(4)
        self.lbl_running_ip = QLabel("Local / Cable IP: -")
        self.lbl_running_ip.setFont(qfont("SemiBold", 10))
        self.lbl_running_ports = QLabel("")
        self.lbl_running_ports.setFont(qfont("Regular", 9))
        self.lbl_running_ports.setStyleSheet(f"color: {theme.text.secondary};")
        self.lbl_running_ports.setWordWrap(True)
        info_lay.addWidget(self.lbl_running_ip)
        info_lay.addWidget(self.lbl_running_ports)
        info_lay.addSpacing(4)

        ip_row = QHBoxLayout()
        ip_row.setSpacing(8)
        lbl_pref = QLabel("Primary IP:")
        lbl_pref.setFont(qfont("SemiBold", 9))
        ip_row.addWidget(lbl_pref)
        self.combo_primary_ip = QComboBox()
        self.combo_primary_ip.setMinimumWidth(220)
        self.combo_primary_ip.currentIndexChanged.connect(self._on_primary_ip_changed)
        ip_row.addWidget(self.combo_primary_ip, stretch=1)
        info_lay.addLayout(ip_row)
        info_lay.addWidget(_hint_label(
            "Choose which local IP address Ginkgo uses as its primary address (Automatic picks the default LAN adapter)."
        ))
        sec_running.addWidget(info_card)

        sec_fw = _begin_section(root0, "Network status")
        fw_card = make_android_card()
        fw_lay = QVBoxLayout(fw_card)
        fw_lay.setContentsMargins(16, 14, 16, 14)
        fw_lay.setSpacing(8)

        fw_head = QHBoxLayout()
        lbl_fw_title = QLabel("Firewall & broadcast check")
        lbl_fw_title.setFont(qfont("SemiBold", 10))
        fw_head.addWidget(lbl_fw_title)
        fw_head.addStretch(1)
        self.btn_net_recheck_fw = small_button("Check again")
        self.btn_net_recheck_fw.clicked.connect(self._run_settings_firewall_probe)
        fw_head.addWidget(self.btn_net_recheck_fw)
        fw_lay.addLayout(fw_head)

        self.lbl_net_fw_badge = QLabel("Checking network...")
        self.lbl_net_fw_badge.setFont(qfont("Bold", 11))
        fw_lay.addWidget(self.lbl_net_fw_badge)

        self.lbl_net_fw_detail = _hint_label("")
        fw_lay.addWidget(self.lbl_net_fw_detail)

        self.box_net_fw_blocked = QWidget()
        self.box_net_fw_blocked.setStyleSheet("background: transparent;")
        blk_lay = QVBoxLayout(self.box_net_fw_blocked)
        blk_lay.setContentsMargins(0, 6, 0, 0)
        blk_lay.setSpacing(8)
        self.lbl_net_fw_warn = QLabel(
            "Windows Firewall appears to be blocking Ginkgo. Other peers on your LAN may not be able to "
            "discover or message you. Click \"Clear firewall\" to remove Inbound Block rules and add an Allow rule."
        )
        self.lbl_net_fw_warn.setFont(qfont("Regular", 9))
        self.lbl_net_fw_warn.setWordWrap(True)
        self.lbl_net_fw_warn.setStyleSheet(f"color: {theme.status.failed}; background: transparent;")
        blk_lay.addWidget(self.lbl_net_fw_warn)

        fw_btn_row = QHBoxLayout()
        self.btn_net_clear_fw = small_button("Clear firewall", "primary")
        self.btn_net_clear_fw.clicked.connect(self._on_settings_clear_firewall)
        fw_btn_row.addWidget(self.btn_net_clear_fw)
        fw_btn_row.addStretch(1)
        blk_lay.addLayout(fw_btn_row)
        self.box_net_fw_blocked.hide()
        fw_lay.addWidget(self.box_net_fw_blocked)
        sec_fw.addWidget(fw_card)

        sec_disc = _begin_section(root0, "Network discovery")
        disc_head = QHBoxLayout()
        disc_head.addWidget(_hint_label(
            "Select a network adapter to manage its Windows profile (Private / Public) and Network Discovery."
        ), stretch=1)
        self.btn_refresh_nets = small_button("Refresh")
        self.btn_refresh_nets.clicked.connect(lambda: self._request_network_scan(force=True))
        disc_head.addWidget(self.btn_refresh_nets)
        sec_disc.addLayout(disc_head)
        self.net_list_box = QVBoxLayout()
        self.net_list_box.setContentsMargins(0, 0, 0, 0)
        self.net_list_box.setSpacing(6)
        sec_disc.addLayout(self.net_list_box)

        sec_ports = _begin_section(root0, "Network configuration (Ports)")
        port_grid = QGridLayout()
        port_grid.setHorizontalSpacing(12)
        port_grid.setVerticalSpacing(6)
        port_grid.setColumnStretch(1, 1)
        self.entry_disc = self._add_grid_input(port_grid, 0, "Discovery Port:", configreader.discovery_portu1)
        self.entry_msg = self._add_grid_input(port_grid, 1, "Message Port:", configreader.message_portu1)
        self.entry_file = self._add_grid_input(port_grid, 2, "File TCP Port:", configreader.file_portu1)
        sec_ports.addLayout(port_grid)
        self.btn_save_ports = small_button("Save Ports")
        self.btn_save_ports.clicked.connect(self._save_ports_action)
        sec_ports.addWidget(self.btn_save_ports, alignment=Qt.AlignmentFlag.AlignLeft)

        sec_emerg = _begin_section(root0, "Emergency online status")
        (self.sw_ip_reply,) = _switch_group(
            sec_emerg, ["Treat a peer as online if its IP replies (TCP)"], spacing=2, vpad=4
        )
        self.sw_ip_reply.toggled.connect(self._toggle_ip_reply_presence)
        sec_emerg.addWidget(_hint_label(
            "Use this temporarily if Discovery (UDP) cannot pass through your network. "
            "Takes effect immediately without a restart."
        ))
        root0.addStretch(1)

        scroll1, root1 = make_scroll_pane()
        scroll1.viewport().setStyleSheet(f"background-color: {theme.window.background};")
        sub_head = QHBoxLayout()
        sub_head.setSpacing(10)
        self.btn_sub_back = QPushButton()
        _back = icons.icon("exit_setting", 22, tint=theme.text.primary)
        if _back is not None:
            self.btn_sub_back.setIcon(_back)
            self.btn_sub_back.setIconSize(QSize(22, 22))
        else:
            self.btn_sub_back.setText("←")
        self.btn_sub_back.setFixedSize(34, 34)
        self.btn_sub_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sub_back.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                color: {theme.text.primary}; font-size: 16pt; font-weight: bold;
                border-radius: 17px;
            }}
            QPushButton:hover {{ background-color: {theme.settings_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.settings_button.pressed}; }}
        """)
        self.btn_sub_back.clicked.connect(self._close_network_detail)
        sub_head.addWidget(self.btn_sub_back)
        self.lbl_net_detail_title = page_title("Network profile")
        sub_head.addWidget(self.lbl_net_detail_title)
        sub_head.addStretch(1)
        root1.addLayout(sub_head)

        self.lbl_net_detail_sub = _hint_label("")
        root1.addWidget(self.lbl_net_detail_sub)

        prof_card = make_android_card()
        prof_lay = QVBoxLayout(prof_card)
        prof_lay.setContentsMargins(16, 14, 16, 14)
        prof_lay.setSpacing(10)
        prof_lay.addWidget(_section_title("Network profile type"))
        self.rb_net_private = QRadioButton("Private network (trusted; allows local peer discovery)")
        self.rb_net_public = QRadioButton("Public network (untrusted; restricts incoming connections)")
        for rb in (self.rb_net_private, self.rb_net_public):
            rb.setCursor(Qt.CursorShape.PointingHandCursor)
        self.rb_net_private.clicked.connect(lambda: self._apply_net_category("Private"))
        self.rb_net_public.clicked.connect(lambda: self._apply_net_category("Public"))
        prof_lay.addWidget(self.rb_net_private)
        prof_lay.addWidget(self.rb_net_public)

        prof_lay.addSpacing(4)
        prof_lay.addWidget(_section_title("Windows Network Discovery"))
        disc_btns = QHBoxLayout()
        disc_btns.setSpacing(10)
        self.btn_net_disc_on = small_button("Turn on", "primary")
        self.btn_net_disc_off = small_button("Turn off", "danger")
        self.btn_net_disc_on.clicked.connect(lambda: self._apply_net_discovery(True))
        self.btn_net_disc_off.clicked.connect(lambda: self._apply_net_discovery(False))
        disc_btns.addWidget(self.btn_net_disc_on)
        disc_btns.addWidget(self.btn_net_disc_off)
        disc_btns.addStretch(1)
        prof_lay.addLayout(disc_btns)

        self.lbl_net_action_status = _hint_label("")
        prof_lay.addWidget(self.lbl_net_action_status)
        root1.addWidget(prof_card)
        root1.addStretch(1)

        self._net_detail_anim = None
        self._net_main_page = scroll0
        self._net_detail_page = scroll1

        self._net_stack.addWidget(scroll0)
        self._net_stack.addWidget(scroll1)
        return self._net_stack

    def _stop_net_detail_anim(self):
        anim = getattr(self, "_net_detail_anim", None)
        if anim is not None:
            self._net_detail_anim = None
            try:
                anim.stop()
                anim.deleteLater()
            except RuntimeError:
                pass

    def _close_network_detail(self):
        self._animate_network_detail(entering=False)

    def _animate_network_detail(self, entering: bool):
        self._stop_net_detail_anim()
        stack = self._net_stack
        main_page = self._net_main_page
        detail_page = self._net_detail_page
        target_idx = 1 if entering else 0

        if bool(getattr(configreader, "remove_animations", False)) or not stack.isVisible():
            detail_page.setGraphicsEffect(None)
            detail_page.move(0, 0)
            stack.setCurrentIndex(target_idx)
            return

        rect = stack.rect()
        offset = max(36, min(72, rect.width() // 8))
        main_page.setGeometry(rect)
        main_page.show()
        detail_page.setGeometry(rect)
        detail_page.show()
        detail_page.raise_()

        effect = QGraphicsOpacityEffect(detail_page)
        detail_page.setGraphicsEffect(effect)

        pos_anim = QPropertyAnimation(detail_page, b"pos", self)
        pos_anim.setDuration(100)
        op_anim = QPropertyAnimation(effect, b"opacity", self)
        op_anim.setDuration(100)

        if entering:
            detail_page.move(offset, 0)
            effect.setOpacity(0.0)
            pos_anim.setStartValue(QPoint(offset, 0))
            pos_anim.setEndValue(QPoint(0, 0))
            pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            op_anim.setStartValue(0.0)
            op_anim.setEndValue(1.0)
            op_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        else:
            detail_page.move(0, 0)
            effect.setOpacity(1.0)
            pos_anim.setStartValue(QPoint(0, 0))
            pos_anim.setEndValue(QPoint(offset, 0))
            pos_anim.setEasingCurve(QEasingCurve.Type.InCubic)
            op_anim.setStartValue(1.0)
            op_anim.setEndValue(0.0)
            op_anim.setEasingCurve(QEasingCurve.Type.InCubic)

        group = QParallelAnimationGroup(self)
        group.addAnimation(pos_anim)
        group.addAnimation(op_anim)

        def _done():
            if self._net_detail_anim is group:
                self._net_detail_anim = None
            detail_page.setGraphicsEffect(None)
            detail_page.move(0, 0)
            stack.setCurrentIndex(target_idx)
            group.deleteLater()

        group.finished.connect(_done)
        self._net_detail_anim = group
        group.start()

    def _refresh_network_tab(self):
        sync_switches([(self.sw_ip_reply, ip_reply_presence_enabled())])
        self._refresh_primary_ip_combo()
        cfg = configreader.config
        if hasattr(self, "entry_disc"):
            self.entry_disc.setText(cfg.get("network", "discovery_port", fallback=str(configreader.discovery_portu1)))
            self.entry_msg.setText(cfg.get("network", "message_port", fallback=str(configreader.message_portu1)))
            self.entry_file.setText(cfg.get("network", "file_port", fallback=str(configreader.file_portu1)))
        self._refresh_network_info()
        self._run_settings_firewall_probe()

    def _refresh_primary_ip_combo(self):
        combo = getattr(self, "combo_primary_ip", None)
        if combo is None:
            return
        from networking.shared import list_local_ipv4_interfaces
        ifaces = list_local_ipv4_interfaces(check_static=False)
        saved = configreader.get_preferred_ip()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("Automatic (default)", "")
        selected_idx = 0
        for item in ifaces:
            ip = item["ip"]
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
            label = f"{ip}  —  {name}{tag_str}"
            combo.addItem(label, ip)
            if saved and ip == saved:
                selected_idx = combo.count() - 1
        if saved and selected_idx == 0:
            combo.addItem(f"{saved}  —  (offline / saved)", saved)
            selected_idx = combo.count() - 1
        combo.setCurrentIndex(selected_idx)
        combo.blockSignals(False)

    def _on_primary_ip_changed(self, _index: int):
        combo = getattr(self, "combo_primary_ip", None)
        if combo is None:
            return
        ip = combo.currentData() or ""
        try:
            self._run_config_setter("network", "preferred_ip", lambda: configreader.set_preferred_ip(ip))
        except Exception as e:
            self._refresh_primary_ip_combo()
            QMessageBox.critical(self, "Error", f"Failed to save the primary IP setting:\n{e}")
            return
        net = self._net()
        if net is not None and hasattr(net, "refresh_network"):
            try:
                net.refresh_network()
            except Exception as exc:
                userdata.log_ignored("_on_primary_ip_changed.refresh_network", exc)
        self._refresh_network_info()
        self._run_settings_firewall_probe()

    def _run_settings_firewall_probe(self):
        if getattr(self, "_fw_probe_busy", False) or not hasattr(self, "lbl_net_fw_badge"):
            return
        self._fw_probe_busy = True
        self.btn_net_recheck_fw.setEnabled(False)
        self.lbl_net_fw_badge.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        self.lbl_net_fw_badge.setText("Checking network...")
        self.box_net_fw_blocked.hide()

        ip = configreader.get_preferred_ip()
        port = int(configreader.discovery_portu1)
        allow_bcast = configreader.get_allow_broadcast_discovery()
        net_running = self._net() is not None
        if allow_bcast:
            self.lbl_net_fw_detail.setText("Sending UDP broadcast and inspecting Windows Firewall...")
        else:
            self.lbl_net_fw_detail.setText("Inspecting Windows Firewall (UDP broadcast disabled in settings)...")

        def _probe():
            return firewall.probe_network_broadcast(
                ip, port, send_broadcast=allow_bcast, bind_rx=not net_running
            )

        def _done(res, err):
            self._fw_probe_busy = False
            self.btn_net_recheck_fw.setEnabled(True)
            if err or not isinstance(res, dict):
                self.lbl_net_fw_badge.setStyleSheet(f"color: {theme.status.failed}; background: transparent;")
                self.lbl_net_fw_badge.setText("Check failed")
                self.lbl_net_fw_detail.setText(str(err or "Could not check network status."))
                return
            if res["accepted"] and not res["blocked"]:
                self.lbl_net_fw_badge.setStyleSheet(f"color: {theme.status.delivered}; background: transparent;")
                self.lbl_net_fw_badge.setText("Accepted — Network ready")
                self.box_net_fw_blocked.hide()
            else:
                self.lbl_net_fw_badge.setStyleSheet(f"color: {theme.status.failed}; background: transparent;")
                self.lbl_net_fw_badge.setText("Blocked / Denied — Firewall or port issue detected")
                self.box_net_fw_blocked.show()
                self.btn_net_clear_fw.setEnabled(bool(res["is_frozen"]))
                if not res["is_frozen"]:
                    self.btn_net_clear_fw.setToolTip("Clear firewall only applies to compiled ginkgoapp.exe builds.")

            details = [res.get("fw_detail", "")]
            if res.get("error"):
                details.append(res["error"])
            self.lbl_net_fw_detail.setText("\n".join(d for d in details if d))

        self._run_net_job(_probe, _done)

    def _on_settings_clear_firewall(self):
        if getattr(self, "_fw_probe_busy", False):
            return
        self.btn_net_clear_fw.setEnabled(False)
        self.btn_net_recheck_fw.setEnabled(False)
        self.lbl_net_fw_detail.setText("Waiting for Administrator permission and clearing firewall rules...")

        def _done(ok, err):
            if err or not ok:
                self.btn_net_clear_fw.setEnabled(True)
                self.btn_net_recheck_fw.setEnabled(True)
                msg = (
                    f"Could not update firewall rules: {err}"
                    if err else
                    "Could not update firewall rules (UAC prompt was cancelled, or app is running from Python source)."
                )
                QMessageBox.information(self, "Clear firewall", msg)
                return
            self.lbl_net_fw_detail.setText("Firewall rules updated. Re-checking network status...")
            self._run_settings_firewall_probe()

        self._run_net_job(lambda: firewall.request_firewall_fix(wait=True), _done)

    def _run_net_job(self, fn, on_done):
        job = _NetJob(fn, self)
        self._net_jobs.add(job)

        def _finished(res, err):
            if not getattr(self, "_closing", False):
                on_done(res, err)

        job.done.connect(_finished)
        job.finished.connect(lambda j=job: self._net_jobs.discard(j))
        job.finished.connect(job.deleteLater)
        job.start()

    def _refresh_network_info(self):
        net = self._net()
        local_ip = getattr(net, "local_ip", "") if net is not None else ""
        if not local_ip:
            try:
                from networking.shared import get_local_ip
                local_ip = get_local_ip()
            except Exception:
                local_ip = "-"
        self.lbl_running_ip.setText(f"Active IP: {local_ip or '-'}")
        self.lbl_running_ports.setText(
            f"Discovery UDP: {configreader.discovery_portu1}   ·   "
            f"Message TCP: {configreader.message_portu1}   ·   "
            f"File TCP: {configreader.file_portu1}"
        )
        self._request_network_scan(force=False)

    def _clear_net_list(self):
        while self.net_list_box.count():
            item = self.net_list_box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _request_network_scan(self, force: bool = False):
        if not hasattr(self, "net_list_box"):
            return
        if not network_profiles.supported():
            self._clear_net_list()
            self.net_list_box.addWidget(_hint_label("Windows Network Discovery management is only available on Windows."))
            return
        now = time.monotonic()
        if not force and self._net_cache and (now - self._net_cached_at) < 10.0:
            self._render_network_list(self._net_cache)
            return
        if self._net_scanning:
            return
        self._net_scanning = True
        if hasattr(self, "btn_refresh_nets"):
            self.btn_refresh_nets.setEnabled(False)
        if not self._net_cache:
            self._clear_net_list()
            self.net_list_box.addWidget(_hint_label("Loading network adapters…"))

        def _on_done(networks, _err):
            self._net_scanning = False
            if hasattr(self, "btn_refresh_nets"):
                self.btn_refresh_nets.setEnabled(True)
            self._net_cache = networks if isinstance(networks, list) else []
            self._net_cached_at = time.monotonic()
            self._render_network_list(self._net_cache)

        self._run_net_job(network_profiles.list_networks, _on_done)

    def _render_network_list(self, networks: list):
        self._clear_net_list()
        if not networks:
            self.net_list_box.addWidget(_hint_label("No active network adapters found."))
            return
        for entry in networks:
            btn = QPushButton()
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            ip_txt = entry.get("ip") or "No IPv4"
            cat = entry.get("category") or "Unknown"
            disc = "Discovery On" if entry.get("discovery_enabled") else "Discovery Off"
            btn.setText(f"{entry.get('adapter_name', 'Adapter')}  ({entry.get('network_name', '')})\n{ip_txt}  ·  {cat}  ·  {disc}")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {theme.popup.background};
                    color: {theme.text.primary};
                    border: 1px solid {theme.border.divider};
                    border-radius: 12px;
                    text-align: left;
                    padding: 10px 14px;
                }}
                QPushButton:hover {{ background-color: {theme.popup.item_hover}; }}
                QPushButton:pressed {{ background-color: {theme.popup.item_press}; }}
            """)
            btn.clicked.connect(lambda _c=False, e=entry: self._open_network_detail(e))
            self.net_list_box.addWidget(btn)

    def _set_category_radios(self, cat):
        for rb in (self.rb_net_private, self.rb_net_public):
            rb.setAutoExclusive(False)
        self.rb_net_private.setChecked(cat == "Private")
        self.rb_net_public.setChecked(cat == "Public")
        for rb in (self.rb_net_private, self.rb_net_public):
            rb.setAutoExclusive(True)

    def _open_network_detail(self, entry: dict):
        self._net_detail_seq = getattr(self, "_net_detail_seq", 0) + 1
        self._selected_net = dict(entry)
        self.lbl_net_detail_title.setText(entry.get("adapter_name") or "Network")
        ip_txt = entry.get("ip") or "No IPv4"
        self.lbl_net_detail_sub.setText(f"{entry.get('network_name', '')}  ·  {ip_txt}")
        cat = entry.get("category")
        self._set_category_radios(cat)
        disc_on = bool(entry.get("discovery_enabled"))
        self.lbl_net_action_status.setText(
            f"Current profile: {cat or 'Unknown'}  ·  Network Discovery: {'On' if disc_on else 'Off'}"
        )
        self._set_net_detail_busy(False)
        self._animate_network_detail(entering=True)

    def _set_net_detail_busy(self, busy: bool):
        widgets = [self.rb_net_private, self.rb_net_public, self.btn_net_disc_on, self.btn_net_disc_off]
        if hasattr(self, "btn_sub_back"):
            widgets.append(self.btn_sub_back)
        for w in widgets:
            w.setEnabled(not busy)

    def _apply_net_category(self, category: str):
        if not self._selected_net:
            return
        idx = self._selected_net.get("interface_index")
        seq = getattr(self, "_net_detail_seq", 0)
        self._set_net_detail_busy(True)
        self.lbl_net_action_status.setText(f"Updating profile to {category}…")

        def _done(res, exc_err):
            if getattr(self, "_net_detail_seq", 0) != seq:
                return
            self._set_net_detail_busy(False)
            ok, err = res if isinstance(res, tuple) else (False, exc_err or "Failed to update profile.")
            if ok:
                self._selected_net["category"] = category
                self.lbl_net_action_status.setText(f"Profile updated to {category}.")
                self._request_network_scan(force=True)
            else:
                self.lbl_net_action_status.setText(err)
                self._set_category_radios(self._selected_net.get("category"))

        self._run_net_job(lambda: network_profiles.set_network_category(idx, category), _done)

    def _apply_net_discovery(self, enabled: bool):
        if not self._selected_net:
            return
        cat = self._selected_net.get("category") or "Private"
        seq = getattr(self, "_net_detail_seq", 0)
        self._set_net_detail_busy(True)
        self.lbl_net_action_status.setText(f"Turning Network Discovery {'on' if enabled else 'off'}…")

        def _done(res, exc_err):
            if getattr(self, "_net_detail_seq", 0) != seq:
                return
            self._set_net_detail_busy(False)
            ok, err = res if isinstance(res, tuple) else (False, exc_err or "Failed to update Network Discovery.")
            if ok:
                self._selected_net["discovery_enabled"] = enabled
                self.lbl_net_action_status.setText(
                    f"Network Discovery turned {'on' if enabled else 'off'} for {cat} profile."
                )
                self._request_network_scan(force=True)
            else:
                self.lbl_net_action_status.setText(err)

        self._run_net_job(lambda: network_profiles.set_network_discovery(cat, enabled), _done)

    def _add_grid_input(self, grid: QGridLayout, row: int, label_text: str, default_val) -> QLineEdit:
        lbl = QLabel(label_text)
        lbl.setFont(qfont("Regular", 9))
        entry = QLineEdit(str(default_val))
        entry.setFixedWidth(150)
        grid.addWidget(lbl, row, 0)
        grid.addWidget(entry, row, 1, alignment=Qt.AlignmentFlag.AlignLeft)
        return entry

    def _toggle_ip_reply_presence(self, enabled: bool):
        cfg = configreader.config
        had_sec = cfg.has_section("network")
        previous = cfg.get("network", "ip_reply_presence", fallback=None)
        try:
            with configreader._config_lock:
                if not cfg.has_section("network"):
                    cfg.add_section("network")
                cfg.set("network", "ip_reply_presence", "true" if enabled else "false")
            configreader.save_config()
            configreader.ip_reply_presence = enabled
        except Exception as e:
            with configreader._config_lock:
                if previous is not None:
                    cfg.set("network", "ip_reply_presence", previous)
                elif had_sec and cfg.has_section("network"):
                    cfg.remove_option("network", "ip_reply_presence")
                elif not had_sec and cfg.has_section("network") and not cfg.options("network"):
                    cfg.remove_section("network")
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the emergency mode setting:\n{e}")

    def _save_ports_action(self):
        PORT_MIN = 49152
        PORT_MAX = 65535
        disc = self.entry_disc.text().strip()
        msg = self.entry_msg.text().strip()
        file_port = self.entry_file.text().strip()
        ports = [disc, msg, file_port]

        if not all(p.isascii() and p.isdigit() for p in ports):
            QMessageBox.critical(self, "Error", "All ports must be numbers.")
            return
        port_values = [int(p) for p in ports]
        if not all(PORT_MIN <= p <= PORT_MAX for p in port_values):
            QMessageBox.critical(self, "Error", f"All ports must be within the range {PORT_MIN}-{PORT_MAX}.")
            return
        if len(set(port_values)) != len(port_values):
            QMessageBox.critical(self, "Error", "Each port must be different from the others.")
            return

        try:
            configreader.update_network_ports(disc, msg, file_port)
            answer = QMessageBox.question(
                self,
                "Success",
                "Network ports saved successfully.\n\nThe application must be restarted to use the new ports.\n\nRestart now?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Yes:
                restart_application()
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save to config.conf:\n{e}")
