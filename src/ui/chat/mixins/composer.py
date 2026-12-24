"""Kirim pesan teks dan aksi bar input lainnya."""
import time
import uuid

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QMessageBox

from config import reader as configreader
from data.fixed_groups import SLOW_MODE_COOLDOWN
from utils import unc_detect as unc_detect
from utils import unc_paths as unc_paths
from networking.sanitize import MAX_TEXT_LEN

from ..dialogs import ChoiceDialog
from ..helpers import classify_target, safe_message_box
from ..constants import INPUT_BAR_PADDING, MULTI_TARGET_KINDS


class ComposerMixin:
    """Kirim pesan teks dan aksi bar input lainnya.

    Mixin untuk LanChatUI: memakai state (self.net, self.history, dst.) yang dibuat di
    LanChatUI.__init__.
    """

    # ------------------------------------------------------------------
    # KIRIM PESAN

    def _check_group_slow_mode(self, target_id: str) -> bool:
        if classify_target(target_id) != "group":
            return True
        g_info = self.active_groups.get(target_id) or {}
        if (g_info.get("settings") or {}).get("slow_mode"):
            now = time.monotonic()
            elapsed = now - self._slow_mode_last.get(target_id, 0.0)
            if elapsed < SLOW_MODE_COOLDOWN:
                wait_s = max(1, int(SLOW_MODE_COOLDOWN - elapsed + 0.999))
                QMessageBox.information(
                    self, "Slow mode",
                    f"Slow mode is enabled. Please wait {wait_s}s before sending another message.",
                )
                return False
            self._slow_mode_last[target_id] = now
        return True

    def _send_current_message(self, urgent: bool = False):
        if not self.active_peer_id:
            return
        text = self.text_input.toPlainText().strip()
        staged = self._staged_images.get(self.active_peer_id)
        if not text and not staged:
            return
        if len(text) > MAX_TEXT_LEN:
            # Penerima memotong teks di batas ini; jangan kirim pesan yang akan terpotong
            # diam-diam, dan jangan hapus ketikan user.
            safe_message_box(self, QMessageBox.Icon.Warning, "Message too long",
                             f"The message has {len(text):,} characters; the limit is {MAX_TEXT_LEN:,}. "
                             "Shorten it, split it into several messages, or send it as a file.")
            return
        target_id = self.active_peer_id
        if not self._check_group_slow_mode(target_id):
            return
        if staged:      # ada gambar di pratinjau: teks menjadi caption-nya
            self._send_staged_images(target_id, text)
            return
        reply_snapshot = self.reply_target  # simpan sebelum di-clear
        self._deliver_text(target_id, text, reply_snapshot, urgent=urgent)
        self.text_input.clear()
        self._cancel_reply()

    def _on_send_button_right_clicked(self, _pos):
        """Show the orange urgent-send button above the send button on right-click (private text only)."""
        if not self.active_peer_id or classify_target(self.active_peer_id) != "private":
            return
        if getattr(self, "_send_mode", "send") != "send" or getattr(self, "_voice_recording", False):
            return
        if self._staged_images.get(self.active_peer_id):
            return
        if not self.text_input.toPlainText().strip():
            return
        from ..quick_reply import UrgentSendPopup
        popup = getattr(self, "_urgent_send_popup", None)
        if popup is None:
            popup = UrgentSendPopup(self)
            popup.urgent_send_clicked.connect(lambda: self._send_current_message(urgent=True))
            self._urgent_send_popup = popup
        popup.show_above(self.btn_send)

    def _deliver_text(self, target_id: str, text: str, reply_snapshot, urgent: bool = False):
        """Kirim satu pesan teks ke target (pribadi / grup / broadcast) dan tampilkan bubble-nya."""
        kind = classify_target(target_id)
        reply_wire = self._reply_to_wire(reply_snapshot)

        if kind in MULTI_TARGET_KINDS:  # grup / broadcast: tanpa status per pesan
            members = self._members_for(kind, target_id)
            msg_id = uuid.uuid4().hex
            if kind == "group":
                self.net.send_group_message(target_id, members, text, msg_id=msg_id, reply_to=reply_wire)
            elif members:
                self.net.send_broadcast_message(members, text, msg_id=msg_id, reply_to=reply_wire)
            self._append_message(target_id, self.username, "text", text, is_me=True,
                                 msg_id=msg_id, reply_to=reply_snapshot, track_status=False)
        else:  # private
            msg_id = self.net.prepare_message_id(target_id)
            if msg_id:
                self._append_message(target_id, self.username, "text", text, is_me=True,
                                     msg_id=msg_id, reply_to=reply_snapshot)
                self.net.send_message(target_id, text, msg_id=msg_id, reply_to=reply_wire, urgent=urgent)
            else:
                self._append_message(target_id, "System", "text", "Message not delivered", is_me=False)

    def _toggle_emoji_panel(self):
        """Buka/tutup panel emoji di bawah kotak ketik (bar input terangkat, bukan window baru)."""
        near_bottom = self.scroll_manager.is_near_bottom(80) or self.scroll_manager.wants_bottom
        self.emoji_panel.toggle()
        if near_bottom:  # area chat menyusut: jaga pesan terakhir tetap terlihat
            self.scroll_manager.begin(("bottom",), ms=300)
        self.text_input.setFocus()

    def _close_emoji_panel_on_typing(self):
        """Tutup panel emoji secara otomatis saat user mulai mengetik pesan."""
        panel = getattr(self, "emoji_panel", None)
        if panel is not None and panel.is_open:
            panel.set_open(False)

    def _peer_ips(self) -> set:
        """IP peer LAN yang dipercaya & tidak diblokir: host yang boleh dicek oleh deteksi UNC lanjutan."""
        try:
            peers = self.net.get_peers()
            return {
                str(info["ip"])
                for info in peers.values()
                if isinstance(info, dict)
                and info.get("ip")
                and not info.get("blocked")
                and not info.get("is_vpn")
                and not info.get("vpn")
                and info.get("key_state") == "trusted"
                and info.get("ip_state") != "expired"
            }
        except Exception:      # noqa: BLE001 - daftar peer tak tersedia: hanya aturan IP privat / nama pendek
            return set()

    def _convert_paste_to_unc(self, text: str):
        """Dipanggil kotak ketik sebelum paste. Teks pengganti (link UNC) atau None = paste apa adanya.
        Dialog hanya muncul kalau SELURUH teks paste adalah satu path folder berawalan 'X:\\' DAN
        foldernya ada di dalam folder yang di-share. Cek awalan dulu (instan) sebelum hal lain."""
        if configreader.unc_advanced_detection and unc_detect.looks_like_candidate(text):
            # Teks berawalan \\ (atau "\\): cari path UNC-nya (maks. 0,4 detik, lihat utils/unc_detect.py).
            return unc_detect.resolve_paste(text, extra_hosts=self._peer_ips())
        mode = configreader.unc_paste_mode
        if mode == "off" or not unc_paths.looks_like_drive_path(text):
            return None
        host = unc_paths.unc_host(
            self.net.local_ip,
            use_device_name=configreader.get_unc_use_device_name(),
        )
        unc = unc_paths.to_unc(text, host)
        if not unc:
            return None
        if mode == "always":
            return unc
        choice = ChoiceDialog(
            self.window(), "UNC link found",
            f"UNC found for this folder:\n\n{unc.strip('`')}\n\nPaste the UNC link instead?",
            [("Paste UNC", "unc", False), ("Keep original", "orig", False)],
        ).exec()
        box = getattr(self, "text_input", None)
        if box is not None and hasattr(box, "setFocus"):
            box.setFocus(Qt.FocusReason.OtherFocusReason)
            QTimer.singleShot(0, box, box.setFocus)
        return unc if choice == "unc" else None

    def _insert_emoji(self, emoji: str):
        self.text_input.insertPlainText(emoji)
        self.text_input.setFocus()

    def _toggle_input_expand(self):
        """Perluas kotak ketik sampai setengah tinggi jendela, atau kembalikan."""
        box = self.text_input
        box.set_expanded_height(0 if box.expanded_height else self.window().height() // 2)
        box.setFocus()

    def _on_expand_available(self, available: bool):
        self.btn_expand.setText("▼ Collapse" if self.text_input.expanded_height else "▲ Expand")
        self.btn_expand.setVisible(available)
        # Jarak atas hanya saat tombol tampil, supaya tombol file/emoji tetap di tengah saat normal.
        self.expand_column.setContentsMargins(0, 12 if available else 0, 0, 0)

    def _on_input_height_changed(self, height: int):
        """Kotak ketik memanjang/memendek: bar ikut, area chat menyesuaikan."""
        near_bottom = self.scroll_manager.is_near_bottom(80) or self.scroll_manager.wants_bottom
        self.input_row.setFixedHeight(height + INPUT_BAR_PADDING)
        if near_bottom:
            self.scroll_manager.begin(("bottom",), ms=150)
