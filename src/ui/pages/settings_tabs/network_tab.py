"""Network settings tab mixin (active IP/ports, Windows network profiles, port config, emergency presence)."""
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QRadioButton, QStackedWidget, QVBoxLayout, QWidget,
)

from appearance import qfont, theme
from config import reader as configreader
from core import network_profiles as network_profiles
from data import userdata
from networking import ip_reply_presence_enabled
from ui.pages.settings_widgets import (
    _NetJob, _begin_section, _hint_label, _section_title, _switch_divider, _switch_group,
    make_android_card, make_scroll_pane, page_title, restart_application, small_button, sync_switches,
)


class NetworkTabMixin:
    def _build_network_page(self) -> QWidget:
        self._net_stack = QStackedWidget()

        # --- Layer 0: Main Network view ---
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
        info_lay.addWidget(_switch_divider())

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

        # --- Layer 1: Network adapter profile & discovery sub-page ---
        scroll1, root1 = make_scroll_pane()
        sub_head = QHBoxLayout()
        self.btn_sub_back = small_button("← Back")
        self.btn_sub_back.clicked.connect(lambda: self._net_stack.setCurrentIndex(0))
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
        self.rb_net_private.clicked.connect(lambda: self._apply_net_category("Private"))
        self.rb_net_public.clicked.connect(lambda: self._apply_net_category("Public"))
        prof_lay.addWidget(self.rb_net_private)
        prof_lay.addWidget(self.rb_net_public)

        prof_lay.addWidget(_switch_divider())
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

        self._net_stack.addWidget(scroll0)
        self._net_stack.addWidget(scroll1)
        return self._net_stack

    def _refresh_network_tab(self):
        sync_switches([(self.sw_ip_reply, ip_reply_presence_enabled())])
        self._refresh_primary_ip_combo()
        cfg = configreader.config
        if hasattr(self, "entry_disc"):
            self.entry_disc.setText(cfg.get("network", "discovery_port", fallback=str(configreader.discovery_portu1)))
            self.entry_msg.setText(cfg.get("network", "message_port", fallback=str(configreader.message_portu1)))
            self.entry_file.setText(cfg.get("network", "file_port", fallback=str(configreader.file_portu1)))
        self._refresh_network_info()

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
        self._net_stack.setCurrentIndex(1)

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
