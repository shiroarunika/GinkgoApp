from PySide6.QtWidgets import QMessageBox, QWidget

from config import reader as configreader
from networking.file_transfer import auto_accept_safe_files_enabled
from networking.shared import require_signed_discovery
from ui.pages.settings_widgets import (
    _begin_section, _hint_label, _switch_group, make_scroll_pane, page_title, sync_switches,
)


class PrivacySecurityTabMixin:
    def _build_privacy_page_lazy(self) -> QWidget:
        from ui.pages.security import LocalVaultCard, PeerIdentitiesPanel
        scroll, root = make_scroll_pane()
        root.addWidget(page_title("Privacy"))

        (self.sw_group_ask, self.sw_typing, self.sw_remove_stale_30d) = _switch_group(
            root,
            [
                "Ask me before joining a group",
                "Send typing status",
                "Remove peer not seen for 30 days",
            ],
            spacing=2,
            vpad=6,
        )
        self.sw_group_ask.toggled.connect(self._toggle_group_invite_mode)
        self.sw_typing.toggled.connect(self._toggle_typing_indicator)
        self.sw_remove_stale_30d.toggled.connect(self._toggle_remove_stale_30d)
        root.addWidget(_hint_label(
            "Peers not seen for 30 days (including chatted contacts) are removed at startup. "
            "Blocked peers always remain in the blocked list."
        ))

        sec_vault = _begin_section(root, "Local vault & identity")
        self.vault_card = LocalVaultCard()
        sec_vault.addWidget(self.vault_card)

        sec_peers = _begin_section(root, "Peer identities")
        self.peer_identities = PeerIdentitiesPanel(
            get_net=self._get_net,
            get_avatar=self._get_avatar,
            on_peer_changed=self._on_peer_changed,
        )
        sec_peers.addWidget(self.peer_identities)

        root.addStretch(1)
        return scroll

    def _build_security_page(self) -> QWidget:
        scroll, root = make_scroll_pane()
        root.addWidget(page_title("Security"))

        (self.sw_roaming, self.sw_signed, self.sw_warn_key_change, self.sw_auto_accept,
         self.sw_udp_broadcast, self.sw_allow_broadcast_search, self.sw_forward_secrecy,
         self.sw_open_unc_confirm, self.sw_block_capture) = _switch_group(
            root,
            [
                "Allow peer IP roaming",
                "Require Ed25519 signature",
                "Warn on peer identity key change",
                "Auto-accept safe files",
                "UDP broadcast",
                "Allow search my peer from broadcast",
                "Forward Secrecy",
                "Open UNC confirmation",
                "Block screenshots & screen capture",
            ],
            spacing=2,
            vpad=6,
        )
        self.sw_roaming.toggled.connect(self._set_roaming)
        self.sw_signed.toggled.connect(self._set_require_signed)
        self.sw_warn_key_change.toggled.connect(self._set_warn_key_change)
        self.sw_auto_accept.toggled.connect(self._set_auto_accept)
        self.sw_udp_broadcast.toggled.connect(self._set_udp_broadcast)
        self.sw_allow_broadcast_search.toggled.connect(self._set_allow_broadcast_search)
        self.sw_forward_secrecy.toggled.connect(self._set_forward_secrecy)
        self.sw_open_unc_confirm.toggled.connect(self._set_open_unc_confirmation)
        self.sw_block_capture.toggled.connect(self._set_block_screen_capture)
        root.addWidget(_hint_label(
            "When UDP broadcast is off, Ginkgo stops sending broadcast announcements and relies on direct unicast / invite tokens. "
            "Forward Secrecy is always used when both peers support it; turning this on strictly blocks peers without Forward Secrecy unless allowed per peer."
        ))

        root.addStretch(1)
        return scroll

    def _refresh_privacy_tab(self):
        sync_switches([
            (self.sw_group_ask, configreader.get_group_invite_mode() == "ask"),
            (self.sw_typing, configreader.get_typing_indicator_enabled()),
            (self.sw_remove_stale_30d, configreader.get_remove_stale_peers_30d()),
        ])
        self.vault_card.refresh()
        self.peer_identities.refresh()

    def _refresh_security_tab(self):
        sync_switches([
            (self.sw_roaming, configreader.get_allow_ip_roaming()),
            (self.sw_signed, require_signed_discovery()),
            (self.sw_warn_key_change, not configreader.get_ignore_key_change()),
            (self.sw_auto_accept, auto_accept_safe_files_enabled()),
            (self.sw_udp_broadcast, configreader.get_udp_broadcast_enabled()),
            (self.sw_allow_broadcast_search, configreader.get_allow_broadcast_discovery()),
            (self.sw_forward_secrecy, configreader.get_forward_secrecy_enabled()),
            (self.sw_open_unc_confirm, configreader.get_open_unc_confirmation()),
            (self.sw_block_capture, configreader.get_block_screen_capture()),
        ])

    def _toggle_typing_indicator(self, enabled: bool):
        try:
            self._run_config_setter("privacy", "send_typing_indicator",
                                    lambda: configreader.set_typing_indicator_enabled(enabled))
            configreader.typing_indicator_enabled = enabled
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the settings:\n{e}")

    def _toggle_group_invite_mode(self, ask: bool):
        mode = "ask" if ask else "auto"
        try:
            self._run_config_setter("groups", "invite_mode",
                                    lambda: configreader.set_group_invite_mode(mode))
            configreader.group_invite_mode = mode
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the group invitation setting:\n{e}")

    def _toggle_remove_stale_30d(self, enabled: bool):
        try:
            self._run_config_setter("privacy", "remove_stale_peers_30d",
                                    lambda: configreader.set_remove_stale_peers_30d(enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the privacy setting:\n{e}")

    def _set_roaming(self, enabled: bool):
        try:
            self._run_config_setter("security", "allow_ip_roaming",
                                    lambda: configreader.set_allow_ip_roaming(enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the security settings:\n{e}")

    def _set_require_signed(self, enabled: bool):
        self._save_flag("security", "require_signed_discovery", enabled)

    def _set_warn_key_change(self, enabled: bool):
        try:
            self._run_config_setter("security", "ignore_key_change",
                                    lambda: configreader.set_ignore_key_change(not enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the security settings:\n{e}")

    def _set_auto_accept(self, enabled: bool):
        self._save_flag("transfer", "auto_accept_safe_files", enabled)

    def _set_udp_broadcast(self, enabled: bool):
        try:
            self._run_config_setter("network", "udp_broadcast_enabled",
                                    lambda: configreader.set_udp_broadcast_enabled(enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the UDP broadcast setting:\n{e}")

    def _set_allow_broadcast_search(self, enabled: bool):
        try:
            self._run_config_setter("security", "allow_broadcast_discovery",
                                    lambda: configreader.set_allow_broadcast_discovery(enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the broadcast discovery setting:\n{e}")

    def _set_forward_secrecy(self, enabled: bool):
        try:
            self._run_config_setter("security", "forward_secrecy",
                                    lambda: configreader.set_forward_secrecy_enabled(enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the Forward Secrecy setting:\n{e}")

    def _set_open_unc_confirmation(self, enabled: bool):
        try:
            self._run_config_setter("security", "open_unc_confirmation",
                                    lambda: configreader.set_open_unc_confirmation(enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the Open UNC confirmation setting:\n{e}")

    def _set_block_screen_capture(self, enabled: bool):
        try:
            self._run_config_setter("security", "block_screen_capture",
                                    lambda: configreader.set_block_screen_capture(enabled))
            win = self.window()
            if win is not None and hasattr(win, "apply_screen_capture_protection"):
                win.apply_screen_capture_protection(enabled)
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the screen capture protection setting:\n{e}")
