"""Halaman Security Settings. Saklar langsung disimpan dan berlaku saat diubah (tanpa restart).

Selain saklar, halaman ini memuat "Local Vault & Identity": sidik jari kunci identitas Ed25519
kita sendiri, status enkripsi vault.dat, dan daftar peer Trusted / Pending / Blocked (percayai
kunci atau IP baru, blokir, buka blokir)."""
from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                               QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

from config import reader as configreader
from core import vault as vault
from utils import icons as icons
from networking.file_transfer import auto_accept_safe_files_enabled
from networking.shared import (identity_available, identity_error, key_fingerprint,
                               my_public_key_b64, parse_invite_token, require_signed_discovery)
from ui.pages.settings import (_begin_section, _centered_scroll_page, _divider, _hint_label,
                               _section_title, _switch_group)
from appearance import qfont, scrollbar_stylesheet, theme
from appearance import styles as _styles
from ui.components.peer_list_box import PeerListBox
from ui.components.toggle_switch import ToggleSwitch
from ui.components.verify_key_dialog import VerifyKeyDialog

BUBBLE_RADIUS = 16
AVATAR_SIZE = 36


class SecurityUI(QWidget):
    def __init__(self, parent=None, get_net=None, get_avatar=None, on_peer_changed=None):
        """
        get_net         : () -> objek jaringan (LANMessenger) atau None kalau belum siap
        get_avatar      : (peer_id) -> QPixmap foto profil peer (opsional; tanpa ini dipakai inisial nama)
        on_peer_changed : (peer_id) -> None, dipanggil sesudah status peer diubah dari halaman ini
        """
        super().__init__(parent)
        self._get_net = get_net
        self._get_avatar = get_avatar
        self._on_peer_changed = on_peer_changed
        self._my_pk = ""
        self._last_token = ""      # token terakhir yang sudah dipakai connect (cegah kirim ganda saat paste)
        self.setStyleSheet(theme.stylesheet_for("settings_page"))
        self._build()

    # ------------------------------------------------------------------
    def _build(self):
        root = _centered_scroll_page(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(10)

        head = QHBoxLayout()
        self.btn_back = QPushButton()
        back_icon = icons.icon("exit_setting", 22)
        if back_icon is not None:
            self.btn_back.setIcon(back_icon)
            self.btn_back.setIconSize(QSize(22, 22))
        else:
            self.btn_back.setText("←")
        self.btn_back.setFixedSize(32, 32)
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.text.primary};"
            f" font-size: 16pt; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.settings_button.pressed}; border-radius: 16px; }}")
        head.addWidget(self.btn_back)
        title = QLabel("Security Settings")
        title.setFont(qfont("Bold", 14))
        head.addWidget(title)
        head.addStretch(1)
        root.addLayout(head)
        root.addWidget(_divider())

        self.sw_roaming, self.sw_signed, self.sw_auto_accept, self.sw_show_context = _switch_group(
            root,
            [
                "Allow Peer IP Roaming",
                "Require Signed Discovery",
                "Auto-Accept Safe Files",
                "Show context on notification",
            ],
            spacing=2,
            vpad=5,
        )
        self.sw_roaming.toggled.connect(self._set_roaming)
        self.sw_signed.toggled.connect(self._set_require_signed)
        self.sw_auto_accept.toggled.connect(self._set_auto_accept)
        self.sw_show_context.toggled.connect(self._set_show_context)

        # ---- Local Vault & Identity ----
        sec_vault = _begin_section(root, "Local Vault & Identity")
        self._build_identity_card(sec_vault)

        sec_invite = _begin_section(root, "Invite Token (VPN / Direct Connect)")
        self._build_invite_card(sec_invite)

        sec_peers = _begin_section(root, "Peer Identities")
        sec_peers.addWidget(_hint_label("Trusted peers keep a known key. Pending peers are waiting for your "
                                        "decision (new key or new IP). Blocked peers are ignored."))
        self.box_trusted = PeerListBox("Trusted Peers", "No trusted peers yet.")
        self.box_pending = PeerListBox("Pending Peers", "Nothing is waiting for your decision.")
        self.box_blocked = PeerListBox("Blocked Peers", "No peers are blocked.")
        sec_peers.addWidget(self.box_trusted)
        sec_peers.addWidget(self.box_pending)
        sec_peers.addWidget(self.box_blocked)

        root.addStretch(1)
        self._refresh()
        self._refresh_identity()
        self._refresh_peers()

    # ------------------------------------------------------------------
    def showEvent(self, event):
        super().showEvent(event)
        self._refresh()      # ikuti nilai config yang berlaku sekarang
        self._refresh_identity()
        self._refresh_peers()

    def _refresh(self):
        self.sw_roaming.setChecked(configreader.get_allow_ip_roaming())
        self.sw_signed.setChecked(require_signed_discovery())
        self.sw_auto_accept.setChecked(auto_accept_safe_files_enabled())
        self.sw_show_context.setChecked(configreader.get_show_notification_context())

    def _set_roaming(self, enabled: bool):
        try:
            configreader.set_allow_ip_roaming(enabled)
        except Exception as e:
            self._refresh()      # gagal disimpan: saklar kembali ke nilai yang berlaku
            QMessageBox.critical(self, "Error", f"Failed to save the security settings:\n{e}")

    def _set_require_signed(self, enabled: bool):
        self._save_flag("security", "require_signed_discovery", enabled)

    def _set_auto_accept(self, enabled: bool):
        self._save_flag("transfer", "auto_accept_safe_files", enabled)

    def _set_show_context(self, enabled: bool):
        self._save_flag("notification", "show_context", enabled)

    def _save_flag(self, section: str, key: str, enabled: bool):
        """Tulis true/false ke config. Networking membacanya tiap dipakai, jadi langsung berlaku."""
        cfg = configreader.config
        previous = cfg.get(section, key, fallback=None)
        try:
            if not cfg.has_section(section):
                cfg.add_section(section)
            cfg.set(section, key, "true" if enabled else "false")
            configreader.save_config()
        except Exception as e:
            if previous is not None:
                cfg.set(section, key, previous)
            elif cfg.has_section(section):
                cfg.remove_option(section, key)
            self._refresh()
            QMessageBox.critical(self, "Error", f"Failed to save the security settings:\n{e}")

    # ------------------------------------------------------------------
    # Local Vault & Identity
    def _card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("settingBubble")
        card.setStyleSheet(
            f"QFrame#settingBubble {{ background-color: {theme.popup.background};"
            f" border: 1px solid {theme.dialog.input_border}; border-radius: {BUBBLE_RADIUS}px; }}"
            " QLabel { background: transparent; }")
        return card

    def _caption(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setFont(qfont("Regular", 8))
        lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        return lbl

    def _small_button(self, text: str, kind: str = "normal") -> QPushButton:
        btn = QPushButton(text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(_styles.dialog_button(theme, kind, radius=8, padding="5px 12px"))
        return btn

    def _build_identity_card(self, root: QVBoxLayout):
        card = self._card()
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 10, 14, 12)
        lay.setSpacing(4)

        lay.addWidget(self._caption("Your identity key (Ed25519) fingerprint"))
        self.lbl_fingerprint = QLabel("")
        self.lbl_fingerprint.setFont(qfont("SemiBold", 10))
        self.lbl_fingerprint.setWordWrap(True)
        self.lbl_fingerprint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.lbl_fingerprint)
        lay.addWidget(self._caption("Other people see this fingerprint when your key is checked. "
                                    "Compare it with them if you suspect impersonation."))

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 4, 0, 4)
        self.btn_copy_fp = self._small_button("Copy fingerprint")
        self.btn_copy_fp.clicked.connect(lambda: self._copy(self.btn_copy_fp, self._fingerprint_text()))
        buttons.addWidget(self.btn_copy_fp)
        buttons.addStretch(1)
        lay.addLayout(buttons)

        lay.addWidget(_divider())
        lay.addWidget(self._caption("Local data vault (vault.dat)"))
        self.lbl_vault_status = QLabel("")
        self.lbl_vault_status.setFont(qfont("SemiBold", 10))
        self.lbl_vault_status.setWordWrap(True)
        lay.addWidget(self.lbl_vault_status)
        self.lbl_vault_detail = self._caption("")
        self.lbl_vault_detail.setWordWrap(True)
        lay.addWidget(self.lbl_vault_detail)
        root.addWidget(card)

    def _build_invite_card(self, root: QVBoxLayout):
        card = self._card()
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 10, 14, 12)
        lay.setSpacing(4)

        lay.addWidget(self._caption("Your address in the invite (use your VPN IP, e.g. 100.x.x.x, "
                                    "when connecting over a VPN)"))
        self.edit_invite_ip = QLineEdit()
        self.edit_invite_ip.setPlaceholderText("Your IP address")
        lay.addWidget(self.edit_invite_ip)
        row = QHBoxLayout()
        row.setContentsMargins(0, 2, 0, 2)
        self.btn_copy_token = self._small_button("Copy invite token")
        self.btn_copy_token.clicked.connect(self._copy_invite_token)
        row.addWidget(self.btn_copy_token)
        row.addStretch(1)
        lay.addLayout(row)
        self.lbl_invite_status = self._caption("The token holds your IP, your ID and your key fingerprint "
                                               "(nothing secret). Send it to your colleague.")
        self.lbl_invite_status.setWordWrap(True)
        lay.addWidget(self.lbl_invite_status)

        lay.addWidget(_divider())
        lay.addWidget(self._caption("Connect with a colleague's invite token"))
        token_row = QHBoxLayout()
        self.edit_token = QLineEdit()
        self.edit_token.setPlaceholderText("Paste ginkgo://… token")
        self.edit_token.textChanged.connect(self._on_token_text_changed)
        self.edit_token.returnPressed.connect(self._connect_with_token)
        token_row.addWidget(self.edit_token, stretch=1)
        self.btn_connect = self._small_button("Connect", "primary")
        self.btn_connect.clicked.connect(self._connect_with_token)
        token_row.addWidget(self.btn_connect)
        lay.addLayout(token_row)
        self.lbl_connect_status = self._caption("")
        self.lbl_connect_status.setWordWrap(True)
        lay.addWidget(self.lbl_connect_status)
        root.addWidget(card)

    def _copy_invite_token(self):
        net = self._net()
        token = net.make_invite_token(self.edit_invite_ip.text()) if net is not None else ""
        if not token:
            self.lbl_invite_status.setText("Enter a valid IPv4 address (not 127.x or 0.0.0.0). "
                                           "The identity key must also be available.")
            return
        self._copy(self.btn_copy_token, token)
        self.lbl_invite_status.setText("Token copied. Send it to your colleague; they paste it under "
                                       "\"Connect with a colleague's invite token\".")

    def _on_token_text_changed(self, text: str):
        """Otomatis: begitu tempelan berupa token yang sah, langsung connect (sekali per token)."""
        self.lbl_connect_status.setText("")
        if parse_invite_token(text) is not None and text.strip() != self._last_token:
            self._connect_with_token()

    def _connect_with_token(self):
        net = self._net()
        text = self.edit_token.text().strip()
        if net is None:
            return
        self._last_token = text
        status, detail = net.connect_with_token(text)
        self.lbl_connect_status.setText({
            "sent": (f"Connecting to {detail}… The expected key fingerprint is registered, so a different "
                     "key claiming this ID is rejected from the first packet. The peer appears in your "
                     "contact list once it answers."),
            "invalid": "Not a valid invite token. It looks like ginkgo://<ip>|<id>|<fingerprint>.",
            "self": "That is your own invite token.",
            "no_identity": "Your identity key is not available, so no secure connection can be made.",
            "blocked": f"\"{detail}\" is blocked. Unblock the peer first.",
            "fingerprint_conflict": (f"The fingerprint in this token differs from the key you already trust "
                                     f"for \"{detail}\". Nothing was sent. Check with your colleague."),
        }.get(status, "Unexpected result."))

    def _fingerprint_text(self) -> str:
        return key_fingerprint(self._my_pk) if self._my_pk else ""

    def _copy(self, button: QPushButton, text: str):
        if not text:
            return
        QApplication.clipboard().setText(text)
        original = button.text()
        button.setText("Copied ✓")
        QTimer.singleShot(1500, lambda b=button, t=original: b.setText(t))

    def _refresh_identity(self):
        if identity_available():
            self._my_pk = my_public_key_b64()
            self.lbl_fingerprint.setText(key_fingerprint(self._my_pk))
        else:
            self._my_pk = ""
            self.lbl_fingerprint.setText("Not available: " + (identity_error() or "no identity key"))
        self.btn_copy_fp.setEnabled(bool(self._my_pk))
        self.btn_copy_token.setEnabled(bool(self._my_pk))
        net = self._net()
        if net is not None and not self.edit_invite_ip.text().strip():
            self.edit_invite_ip.setText(net.local_ip)      # tebakan awal; user mengganti dengan IP VPN

        status = vault.protection_status()
        headline, detail = {
            "dpapi": ("Encrypted - protected by Windows DPAPI",
                      "Only this Windows account on this PC can open vault.dat. Chat history, the peer list "
                      "and your identity key are encrypted with the key stored in it. There is no backup of "
                      "that key."),
            "plain": ("Not protected by DPAPI",
                      "This is not Windows, so the data key is stored without DPAPI protection "
                      "(development use only)."),
            "missing": ("vault.dat not found",
                        "It is created automatically the next time the app needs it."),
            "unreadable": ("vault.dat cannot be read right now",
                           "It may be locked by another program (antivirus / indexer). Your data is not affected."),
        }.get(status, ("vault.dat has an unknown format", "The file was not created by this app version."))
        self.lbl_vault_status.setText(headline)
        self.lbl_vault_detail.setText(detail)

    # ------------------------------------------------------------------
    # Daftar peer: Trusted / Pending / Blocked
    def _net(self):
        return self._get_net() if self._get_net else None

    def _refresh_peers(self):
        net = self._net()
        entries = net.get_identity_peers() if net is not None else []
        groups = {"trusted": [], "pending": [], "blocked": []}
        for entry in sorted(entries, key=lambda e: e["name"].lower()):
            groups[entry["category"]].append(entry)
        self.box_trusted.set_rows([self._make_peer_row(e) for e in groups["trusted"]])
        self.box_pending.set_rows([self._make_peer_row(e) for e in groups["pending"]])
        self.box_blocked.set_rows([self._make_peer_row(e) for e in groups["blocked"]])

    @staticmethod
    def _short_fp(fingerprint: str) -> str:
        parts = fingerprint.split()
        return " ".join(parts[:2]) + "…" if len(parts) > 2 else fingerprint

    def _make_peer_row(self, entry: dict) -> QWidget:
        category = entry["category"]
        if category == "pending" and entry["pending_fingerprint"]:
            subtitle = f"New key {self._short_fp(entry['pending_fingerprint'])}"
            tooltip = (f"Old key (trusted): {entry['fingerprint'] or '-'}\n"
                       f"New key (not trusted): {entry['pending_fingerprint']}")
            actions = [("Trust new key", "primary", lambda e=entry: self._act_trust_key(e)),
                       ("Block", "danger", lambda e=entry: self._act_block(e))]
        elif category == "pending" and entry.get("pending_fs_downgrade"):
            subtitle = "Forward Secrecy missing (possible downgrade)"
            tooltip = "This peer previously used Forward Secrecy (epk) but now appeared without it."
            actions = [("Allow without FS", "primary", lambda e=entry: self._act_allow_fs_downgrade(e)),
                       ("Block", "danger", lambda e=entry: self._act_block(e))]
        elif category == "pending":
            subtitle = f"New IP {entry['pending_ip']} (was {entry['ip'] or '-'})"
            tooltip = subtitle
            actions = [("Accept new IP", "primary", lambda e=entry: self._act_trust_ip(e)),
                       ("Block", "danger", lambda e=entry: self._act_block(e))]
        elif category == "blocked":
            subtitle = entry["ip"] or "-"
            tooltip = subtitle
            actions = [("Unblock", "normal", lambda e=entry: self._act_unblock(e))]
        else:
            subtitle = (f"{'✓ verified  ·  ' if entry['verified'] else ''}"
                        f"{entry['ip'] or '-'}  ·  {self._short_fp(entry['fingerprint'])}")
            tooltip = f"Key fingerprint: {entry['fingerprint'] or '-'}"
            actions = []
            if entry.get("fs_bypass") or not entry.get("has_fs"):
                actions.append(("Verify Secrecy", "normal", lambda e=entry: self._act_verify_secrecy(e)))
            actions.append(("Block", "danger", lambda e=entry: self._act_block(e)))

        row = QWidget()
        row.setObjectName("peerListRow")
        row.setStyleSheet("QWidget#peerListRow { background: transparent; }")
        row.setToolTip(tooltip)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(8)
        lay.addWidget(self._make_avatar(entry))

        texts = QVBoxLayout()
        texts.setSpacing(0)
        name = QLabel(entry["name"])
        name.setTextFormat(Qt.TextFormat.PlainText)       # nama berasal dari jaringan
        name.setFont(qfont("SemiBold", 10))
        sub = QLabel(subtitle)
        sub.setTextFormat(Qt.TextFormat.PlainText)
        sub.setFont(qfont("Regular", 8))
        sub.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        for lbl in (name, sub):   # teks panjang dipotong, bukan melebarkan halaman
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            lbl.setMinimumWidth(0)
            texts.addWidget(lbl)
        lay.addLayout(texts, stretch=1)

        # Verify Key: tombol paling kanan di SEMUA baris (Trusted, Pending, Blocked).
        actions.append(("Verify Key", "normal", lambda e=entry: self._act_verify_key(e)))
        for text, kind, callback in actions:
            btn = self._small_button(text, kind)
            btn.clicked.connect(lambda _checked=False, cb=callback: cb())
            lay.addWidget(btn)
        return row

    def _make_avatar(self, entry: dict) -> QLabel:
        lbl = QLabel()
        lbl.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        pixmap = None
        if self._get_avatar is not None:
            try:
                pixmap = self._get_avatar(entry["id"])
            except Exception:
                pixmap = None
        if pixmap is not None and not pixmap.isNull():
            lbl.setPixmap(pixmap)
        else:
            lbl.setText((entry["name"] or "?")[:1].upper())
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setFont(qfont("SemiBold", 11))
            lbl.setStyleSheet(f"background-color: {theme.settings_button.pressed}; color: {theme.text.primary};"
                              f" border-radius: {AVATAR_SIZE // 2}px;")
        return lbl

    def _after_peer_change(self, peer_id: str):
        self._refresh_peers()
        if self._on_peer_changed is not None:
            self._on_peer_changed(peer_id)

    def _act_verify_key(self, entry: dict):
        net = self._net()
        if net is None:
            return
        details = []
        if entry["fingerprint"]:
            details.append(("Current key" if entry["category"] != "pending" else "Trusted key",
                            entry["fingerprint"]))
        if entry["pending_fingerprint"]:
            details.append(("Pending key", entry["pending_fingerprint"]))
        dialog = VerifyKeyDialog(self, entry["name"],
                                 lambda text, pid=entry["id"]: net.verify_peer_key(pid, text), details)
        dialog.exec()
        if dialog.changed:
            self._after_peer_change(entry["id"])

    def _act_block(self, entry: dict):
        net = self._net()
        if net is not None and net.block_peer(entry["id"]):
            self._after_peer_change(entry["id"])

    def _act_unblock(self, entry: dict):
        net = self._net()
        if net is not None and net.unblock_peer(entry["id"]):
            self._after_peer_change(entry["id"])

    def _act_verify_secrecy(self, entry: dict):
        net = self._net()
        if net is None or not hasattr(net, "verify_peer_secrecy"):
            return
        ok = net.verify_peer_secrecy(entry["id"])
        self._after_peer_change(entry["id"])
        if ok:
            QMessageBox.information(self, "Verify Secrecy",
                                    f"Forward Secrecy and Ed25519 verified for \"{entry['name']}\".")
        else:
            QMessageBox.warning(self, "Verify Secrecy",
                                f"Could not verify Forward Secrecy for \"{entry['name']}\". "
                                "Make sure the peer is online and updated.")

    def _confirm(self, title: str, text: str, accept_text: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)        # isi berasal dari jaringan
        box.setText(text)
        btn_accept = box.addButton(accept_text, QMessageBox.ButtonRole.AcceptRole)
        btn_cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.setEscapeButton(btn_cancel)
        box.exec()
        return box.clickedButton() is btn_accept

    def _act_trust_key(self, entry: dict):
        net = self._net()
        if net is None:
            return
        fingerprint = entry["pending_fingerprint"]    # yang DITAMPILKAN = yang dipercaya
        if not self._confirm(
                "Trust new key",
                f"Trust the new identity key for \"{entry['name']}\"?\n\n"
                f"Old key (trusted):\n{entry['fingerprint'] or '-'}\n\n"
                f"New key (not trusted):\n{fingerprint}\n\n"
                "Only continue if you know the peer reinstalled the app or reset its data.",
                "Trust new key"):
            return
        if not net.trust_new_key(entry["id"], fingerprint):
            QMessageBox.information(self, "Key not trusted",
                                    "The pending key changed or disappeared, so nothing was trusted.")
        self._after_peer_change(entry["id"])

    def _act_trust_ip(self, entry: dict):
        net = self._net()
        if net is None:
            return
        if not self._confirm(
                "Accept new IP",
                f"Accept the new IP address for \"{entry['name']}\"?\n\n"
                f"Old IP (trusted): {entry['ip'] or '-'}\n"
                f"New IP (not trusted): {entry['pending_ip']}",
                "Accept new IP"):
            return
        if not net.trust_new_ip(entry["id"], entry["pending_ip"]):
            QMessageBox.information(self, "IP not accepted",
                                    "The pending IP changed or disappeared, so nothing was accepted.")
        self._after_peer_change(entry["id"])

    def _act_allow_fs_downgrade(self, entry: dict):
        net = self._net()
        if net is None or not hasattr(net, "allow_fs_downgrade"):
            return
        if not self._confirm(
                "Allow without Forward Secrecy",
                f"Allow \"{entry['name']}\" without Forward Secrecy?\n\n"
                "This peer previously used Forward Secrecy (epk) and now appeared without it.",
                "Allow without FS"):
            return
        net.allow_fs_downgrade(entry["id"])
        self._after_peer_change(entry["id"])


class LocalVaultCard(QFrame):
    """Android One style Local Vault & Identity card for Settings > Privacy."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._my_pk = ""
        self.setObjectName("settingBubble")
        self.setStyleSheet(
            f"QFrame#settingBubble {{ background-color: {theme.popup.background};"
            f" border: 1px solid {theme.dialog.input_border}; border-radius: {BUBBLE_RADIUS}px; }}"
            " QLabel { background: transparent; }"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(6)

        cap_fp = QLabel("Identity key fingerprint (Ed25519)")
        cap_fp.setFont(qfont("Regular", 8))
        cap_fp.setStyleSheet(f"color: {theme.text.muted};")
        lay.addWidget(cap_fp)

        self.lbl_fingerprint = QLabel("")
        self.lbl_fingerprint.setFont(qfont("SemiBold", 10))
        self.lbl_fingerprint.setWordWrap(True)
        self.lbl_fingerprint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.lbl_fingerprint)

        cap_desc = QLabel(
            "Peers see this fingerprint when verifying your identity. Compare it with them if you suspect impersonation."
        )
        cap_desc.setFont(qfont("Regular", 8))
        cap_desc.setStyleSheet(f"color: {theme.text.muted};")
        cap_desc.setWordWrap(True)
        lay.addWidget(cap_desc)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 4, 0, 4)
        self.btn_copy_fp = QPushButton("Copy fingerprint")
        self.btn_copy_fp.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_copy_fp.setStyleSheet(_styles.dialog_button(theme, "normal", radius=8, padding="5px 12px"))
        self.btn_copy_fp.clicked.connect(self._copy_fp)
        btn_row.addWidget(self.btn_copy_fp)
        btn_row.addStretch(1)
        lay.addLayout(btn_row)

        lay.addWidget(_divider())

        cap_vault = QLabel("Encrypted local storage (vault.dat)")
        cap_vault.setFont(qfont("Regular", 8))
        cap_vault.setStyleSheet(f"color: {theme.text.muted};")
        lay.addWidget(cap_vault)

        self.lbl_vault_status = QLabel("")
        self.lbl_vault_status.setFont(qfont("SemiBold", 10))
        self.lbl_vault_status.setWordWrap(True)
        lay.addWidget(self.lbl_vault_status)

        self.lbl_vault_detail = QLabel("")
        self.lbl_vault_detail.setFont(qfont("Regular", 8))
        self.lbl_vault_detail.setStyleSheet(f"color: {theme.text.muted};")
        self.lbl_vault_detail.setWordWrap(True)
        lay.addWidget(self.lbl_vault_detail)
        self.refresh()

    def _copy_fp(self):
        if not self._my_pk:
            return
        QApplication.clipboard().setText(key_fingerprint(self._my_pk))
        orig = self.btn_copy_fp.text()
        self.btn_copy_fp.setText("Copied ✓")
        QTimer.singleShot(1500, lambda b=self.btn_copy_fp, t=orig: b.setText(t))

    def refresh(self):
        if identity_available():
            self._my_pk = my_public_key_b64()
            self.lbl_fingerprint.setText(key_fingerprint(self._my_pk))
        else:
            self._my_pk = ""
            self.lbl_fingerprint.setText("Not available: " + (identity_error() or "no identity key"))
        self.btn_copy_fp.setEnabled(bool(self._my_pk))

        status = vault.protection_status()
        headline, detail = {
            "dpapi": (
                "Protected by Windows DPAPI",
                "Only your Windows account on this PC can decrypt vault.dat (chat history, peers, and identity key).",
            ),
            "plain": (
                "Not protected by DPAPI",
                "Non-Windows environment: the local key is stored without DPAPI protection (development only).",
            ),
            "missing": (
                "vault.dat not created yet",
                "It will be created automatically the next time the app saves encrypted data.",
            ),
            "unreadable": (
                "vault.dat is currently locked",
                "Another program (such as antivirus or indexing) may be locking it. Your data is safe.",
            ),
        }.get(status, ("Unknown vault.dat format", "This file was not created by the current app version."))
        self.lbl_vault_status.setText(headline)
        self.lbl_vault_detail.setText(detail)


class PeerIdentitiesPanel(QWidget):
    """Reusable Trusted / Pending / Blocked peer identities section for Settings > Privacy."""

    def __init__(self, get_net=None, get_avatar=None, on_peer_changed=None, parent=None):
        super().__init__(parent)
        self._get_net = get_net
        self._get_avatar = get_avatar
        self._on_peer_changed = on_peer_changed

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        lay.addWidget(_hint_label(
            "Trusted peers keep a known key. Pending peers are waiting for your decision (new key or new IP). "
            "Blocked peers are ignored."
        ))
        self.box_trusted = PeerListBox("Trusted Peers", "No trusted peers yet.")
        self.box_pending = PeerListBox("Pending Peers", "Nothing is waiting for your decision.")
        self.box_blocked = PeerListBox("Blocked Peers", "No peers are blocked.")
        lay.addWidget(self.box_trusted)
        lay.addWidget(self.box_pending)
        lay.addWidget(self.box_blocked)
        self.refresh()

    def _net(self):
        return self._get_net() if callable(self._get_net) else None

    @staticmethod
    def _short_fp(fingerprint: str) -> str:
        parts = fingerprint.split()
        return " ".join(parts[:2]) + "…" if len(parts) > 2 else fingerprint

    def _small_button(self, text: str, kind: str = "normal") -> QPushButton:
        btn = QPushButton(text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(_styles.dialog_button(theme, kind, radius=8, padding="5px 12px"))
        return btn

    def refresh(self):
        net = self._net()
        entries = net.get_identity_peers() if net is not None else []
        groups = {"trusted": [], "pending": [], "blocked": []}
        for entry in sorted(entries, key=lambda e: e["name"].lower()):
            groups[entry["category"]].append(entry)
        self.box_trusted.set_rows([self._make_peer_row(e) for e in groups["trusted"]])
        self.box_pending.set_rows([self._make_peer_row(e) for e in groups["pending"]])
        self.box_blocked.set_rows([self._make_peer_row(e) for e in groups["blocked"]])

    def _make_peer_row(self, entry: dict) -> QWidget:
        category = entry["category"]
        if category == "pending" and entry["pending_fingerprint"]:
            subtitle = f"New key {self._short_fp(entry['pending_fingerprint'])}"
            tooltip = (f"Old key (trusted): {entry['fingerprint'] or '-'}\n"
                       f"New key (not trusted): {entry['pending_fingerprint']}")
            actions = [("Trust new key", "primary", lambda e=entry: self._act_trust_key(e)),
                       ("Block", "danger", lambda e=entry: self._act_block(e))]
        elif category == "pending" and entry.get("pending_fs_downgrade"):
            subtitle = "Forward Secrecy missing (possible downgrade)"
            tooltip = "This peer previously used Forward Secrecy (epk) but now appeared without it."
            actions = [("Allow without FS", "primary", lambda e=entry: self._act_allow_fs_downgrade(e)),
                       ("Block", "danger", lambda e=entry: self._act_block(e))]
        elif category == "pending":
            subtitle = f"New IP {entry['pending_ip']} (was {entry['ip'] or '-'})"
            tooltip = subtitle
            actions = [("Accept new IP", "primary", lambda e=entry: self._act_trust_ip(e)),
                       ("Block", "danger", lambda e=entry: self._act_block(e))]
        elif category == "blocked":
            subtitle = entry["ip"] or "-"
            tooltip = subtitle
            actions = [("Unblock", "normal", lambda e=entry: self._act_unblock(e))]
        else:
            subtitle = (f"{'✓ verified  ·  ' if entry['verified'] else ''}"
                        f"{entry['ip'] or '-'}  ·  {self._short_fp(entry['fingerprint'])}")
            tooltip = f"Key fingerprint: {entry['fingerprint'] or '-'}"
            actions = []
            if entry.get("fs_bypass") or not entry.get("has_fs"):
                actions.append(("Verify Secrecy", "normal", lambda e=entry: self._act_verify_secrecy(e)))
            actions.append(("Block", "danger", lambda e=entry: self._act_block(e)))

        row = QWidget()
        row.setObjectName("peerListRow")
        row.setStyleSheet("QWidget#peerListRow { background: transparent; }")
        row.setToolTip(tooltip)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(8)
        lay.addWidget(self._make_avatar(entry))

        texts = QVBoxLayout()
        texts.setSpacing(0)
        name = QLabel(entry["name"])
        name.setTextFormat(Qt.TextFormat.PlainText)
        name.setFont(qfont("SemiBold", 10))
        sub = QLabel(subtitle)
        sub.setTextFormat(Qt.TextFormat.PlainText)
        sub.setFont(qfont("Regular", 8))
        sub.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        for lbl in (name, sub):
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            lbl.setMinimumWidth(0)
            texts.addWidget(lbl)
        lay.addLayout(texts, stretch=1)

        actions.append(("Verify Key", "normal", lambda e=entry: self._act_verify_key(e)))
        for text, kind, callback in actions:
            btn = self._small_button(text, kind)
            btn.clicked.connect(lambda _checked=False, cb=callback: cb())
            lay.addWidget(btn)
        return row

    def _make_avatar(self, entry: dict) -> QLabel:
        lbl = QLabel()
        lbl.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        pixmap = None
        if self._get_avatar is not None:
            try:
                pixmap = self._get_avatar(entry["id"])
            except Exception:
                pixmap = None
        if pixmap is not None and not pixmap.isNull():
            lbl.setPixmap(pixmap)
        else:
            lbl.setText((entry["name"] or "?")[:1].upper())
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setFont(qfont("SemiBold", 11))
            lbl.setStyleSheet(
                f"background-color: {theme.settings_button.pressed}; color: {theme.text.primary};"
                f" border-radius: {AVATAR_SIZE // 2}px;"
            )
        return lbl

    def _after_peer_change(self, peer_id: str):
        self.refresh()
        if self._on_peer_changed is not None:
            self._on_peer_changed(peer_id)

    def _act_verify_key(self, entry: dict):
        net = self._net()
        if net is None:
            return
        details = []
        if entry["fingerprint"]:
            details.append(("Current key" if entry["category"] != "pending" else "Trusted key", entry["fingerprint"]))
        if entry["pending_fingerprint"]:
            details.append(("Pending key", entry["pending_fingerprint"]))
        dialog = VerifyKeyDialog(
            self, entry["name"], lambda text, pid=entry["id"]: net.verify_peer_key(pid, text), details
        )
        dialog.exec()
        if dialog.changed:
            self._after_peer_change(entry["id"])

    def _act_block(self, entry: dict):
        net = self._net()
        if net is not None and net.block_peer(entry["id"]):
            self._after_peer_change(entry["id"])

    def _act_unblock(self, entry: dict):
        net = self._net()
        if net is not None and net.unblock_peer(entry["id"]):
            self._after_peer_change(entry["id"])

    def _act_verify_secrecy(self, entry: dict):
        net = self._net()
        if net is None or not hasattr(net, "verify_peer_secrecy"):
            return
        ok = net.verify_peer_secrecy(entry["id"])
        self._after_peer_change(entry["id"])
        if ok:
            QMessageBox.information(self, "Verify Secrecy",
                                    f"Forward Secrecy and Ed25519 verified for \"{entry['name']}\".")
        else:
            QMessageBox.warning(self, "Verify Secrecy",
                                f"Could not verify Forward Secrecy for \"{entry['name']}\". "
                                "Make sure the peer is online and updated.")

    def _confirm(self, title: str, text: str, accept_text: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        btn_accept = box.addButton(accept_text, QMessageBox.ButtonRole.AcceptRole)
        btn_cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.setEscapeButton(btn_cancel)
        box.exec()
        return box.clickedButton() is btn_accept

    def _act_trust_key(self, entry: dict):
        net = self._net()
        if net is None:
            return
        fingerprint = entry["pending_fingerprint"]
        if not self._confirm(
            "Trust new key",
            f"Trust the new identity key for \"{entry['name']}\"?\n\n"
            f"Old key (trusted):\n{entry['fingerprint'] or '-'}\n\n"
            f"New key (not trusted):\n{fingerprint}\n\n"
            "Only continue if you know the peer reinstalled the app or reset its data.",
            "Trust new key",
        ):
            return
        if not net.trust_new_key(entry["id"], fingerprint):
            QMessageBox.information(
                self, "Key not trusted", "The pending key changed or disappeared, so nothing was trusted."
            )
        self._after_peer_change(entry["id"])

    def _act_trust_ip(self, entry: dict):
        net = self._net()
        if net is None:
            return
        if not self._confirm(
            "Accept new IP",
            f"Accept the new IP address for \"{entry['name']}\"?\n\n"
            f"Old IP (trusted): {entry['ip'] or '-'}\n"
            f"New IP (not trusted): {entry['pending_ip']}",
            "Accept new IP",
        ):
            return
        if not net.trust_new_ip(entry["id"], entry["pending_ip"]):
            QMessageBox.information(
                self, "IP not accepted", "The pending IP changed or disappeared, so nothing was accepted."
            )
        self._after_peer_change(entry["id"])

    def _act_allow_fs_downgrade(self, entry: dict):
        net = self._net()
        if net is None or not hasattr(net, "allow_fs_downgrade"):
            return
        if not self._confirm(
            "Allow without Forward Secrecy",
            f"Allow \"{entry['name']}\" without Forward Secrecy?\n\n"
            "This peer previously used Forward Secrecy (epk) and now appeared without it.",
            "Allow without FS",
        ):
            return
        net.allow_fs_downgrade(entry["id"])
        self._after_peer_change(entry["id"])

