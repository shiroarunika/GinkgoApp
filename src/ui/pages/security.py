from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from data.handled_log import log_handled as _log_handled

from core import vault as vault
from networking.shared import (
    identity_available, identity_error, key_fingerprint, my_public_key_b64,
)
from ui.pages.settings_widgets import _hint_label
from appearance import qfont, theme
from appearance import styles as _styles
from ui.components.peer_list_box import PeerListBox
from ui.components.verify_key_dialog import VerifyKeyDialog

BUBBLE_RADIUS = 16
AVATAR_SIZE = 36


class _SecrecyVerifyWorker(QThread):
    done = Signal(bool)

    def __init__(self, net, peer_id: str, parent=None):
        super().__init__(parent)
        self._net = net
        self._peer_id = peer_id

    def run(self):
        ok = False
        try:
            ok = bool(self._net.verify_peer_secrecy(self._peer_id))
        except Exception:
            ok = False
        self.done.emit(ok)


class LocalVaultCard(QFrame):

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
        lay.addSpacing(6)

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
        orig = self.btn_copy_fp.property("orig_text")
        if not orig:
            orig = self.btn_copy_fp.text()
            self.btn_copy_fp.setProperty("orig_text", orig)
        self.btn_copy_fp.setText("Copied ✓")
        QTimer.singleShot(1500, self.btn_copy_fp, lambda b=self.btn_copy_fp, t=orig: b.setText(t))

    def refresh(self):
        if identity_available():
            self._my_pk = my_public_key_b64()
            self.lbl_fingerprint.setText(key_fingerprint(self._my_pk))
        else:
            self._my_pk = ""
            self.lbl_fingerprint.setText("Not available: " + (identity_error() or "no identity key"))
        self.btn_copy_fp.setEnabled(bool(self._my_pk))

        status = vault.protection_status()
        health = vault.service_health()
        headline, detail = {
            "bound_tpm": ("App-bound vault with TPM 2.0",
                          "The signed Ginkgo service and this device protect your data key."),
            "bound": ("App-bound vault",
                      "Protected by the signed Ginkgo service and Windows DPAPI without TPM."),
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
        if status in ("bound_tpm", "bound") and health == "disconnected":
            headline = f"{headline} (service unavailable)"
            detail = (
                "GinkgoVault service is currently unreachable or stopped. "
                "Your existing key and encrypted history are preserved; restart the GinkgoVault service to unlock."
            )
        else:
            try:
                from core import process_hardening
                ph = process_hardening.status()
                if ph.get("dacl") and ph.get("mitigations"):
                    detail += " Process memory and RAM cache protection active."
            except Exception:
                pass
        self.lbl_vault_status.setText(headline)
        self.lbl_vault_detail.setText(detail)


class PeerIdentitiesPanel(QWidget):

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
            bucket = groups.get(entry.get("category"))
            if bucket is not None:
                bucket.append(entry)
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
        elif category == "pending" and entry.get("pending_id_change"):
            pid_new = entry["pending_id_change"].get("new_id") or ""
            ip_new = entry["pending_id_change"].get("ip") or ""
            subtitle = f"New ID {pid_new[:8]}… · Ed25519 unchanged ({ip_new or '-'})"
            tooltip = (f"Old ID: {entry['id']}\nNew ID: {pid_new}\n"
                       f"Ed25519 (Unchanged): {entry['fingerprint'] or '-'}\nIP: {ip_new or '-'}")
            actions = [
                ("Update Identity", "primary", lambda e=entry: self._act_update_id(e)),
                ("Keep Separate", "normal", lambda e=entry: self._act_separate_id(e)),
                ("Block", "danger", lambda e=entry: self._act_block(e)),
            ]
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
                pixmap = self._get_avatar(entry["id"], entry.get("name"))
            except TypeError:
                try:
                    pixmap = self._get_avatar(entry["id"])
                except Exception:
                    pixmap = None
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
        if getattr(self, "_closing", False):
            return
        net = self._net()
        if net is None or not hasattr(net, "verify_peer_secrecy"):
            return
        if not hasattr(self, "_secrecy_workers"):
            self._secrecy_workers = set()
        if not hasattr(self, "_secrecy_inflight"):
            self._secrecy_inflight = set()
        peer_id = entry["id"]
        if peer_id in self._secrecy_inflight:
            return
        peer_name = entry["name"]
        self._secrecy_inflight.add(peer_id)
        worker = _SecrecyVerifyWorker(net, peer_id, self)
        self._secrecy_workers.add(worker)

        def _on_done(ok: bool):
            self._secrecy_inflight.discard(peer_id)
            if getattr(self, "_closing", False):
                return
            self._after_peer_change(peer_id)
            if ok:
                self._alert(QMessageBox.Icon.Information, "Verify Secrecy",
                            f"Forward Secrecy and Ed25519 verified for \"{peer_name}\".")
            else:
                self._alert(QMessageBox.Icon.Warning, "Verify Secrecy",
                            f"Could not verify Forward Secrecy for \"{peer_name}\". "
                            "Make sure the peer is online and updated.")

        worker.done.connect(_on_done)
        worker.finished.connect(lambda w=worker, pid=peer_id: (self._secrecy_workers.discard(w), self._secrecy_inflight.discard(pid)))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def stop_workers(self, timeout_ms: int = 4000):
        self._closing = True
        for w in list(getattr(self, "_secrecy_workers", ())):
            try:
                if w.isRunning():
                    w.wait(timeout_ms)
            except RuntimeError:
                _log_handled("[SECURITY] stop_workers | Could not wait for security worker")
        if hasattr(self, "_secrecy_workers"):
            self._secrecy_workers.clear()
        if hasattr(self, "_secrecy_inflight"):
            self._secrecy_inflight.clear()

    def _act_update_id(self, entry: dict):
        net = self._net()
        pending = entry.get("pending_id_change") or {}
        new_id = pending.get("new_id") or ""
        if net is None or not new_id:
            return
        chat_app = getattr(self.window(), "chat_app", None)
        if chat_app is not None and hasattr(chat_app, "_apply_id_change_update"):
            ok = chat_app._apply_id_change_update(entry["id"], new_id)
        else:
            ok = net.update_peer_identity(entry["id"], new_id)
        if ok:
            self._after_peer_change(new_id)

    def _act_separate_id(self, entry: dict):
        net = self._net()
        pending = entry.get("pending_id_change") or {}
        new_id = pending.get("new_id") or ""
        if net is None or not new_id:
            return
        if net.keep_peer_identity_separate(entry["id"], new_id):
            self._after_peer_change(new_id)

    def _alert(self, icon, title: str, text: str):
        box = QMessageBox(self)
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        box.exec()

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
