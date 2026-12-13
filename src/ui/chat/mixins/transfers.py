"""Transfer file: tawaran masuk, progres, dan status kirim."""
import os
import time

from PySide6.QtWidgets import QFileDialog, QMessageBox
from PySide6.QtCore import QTimer

from config import reader as configreader
from data import userdata as userdata
from networking.sanitize import safe_filename

from ..helpers import format_size, is_image_file, is_voice_path
from ..bubble import REQUEST_COOLDOWN
from ..constants import ACCEPT_STALL_SECONDS

MAX_RESENDS_PER_FILE = 5      # berapa kali satu tawaran boleh diminta ulang oleh penerima


class FileTransferMixin:
    """Transfer file: tawaran masuk, progres, dan status kirim.

    Mixin untuk LanChatUI: memakai state (self.net, self.history, dst.) yang dibuat di
    LanChatUI.__init__.
    """

    # ------------------------------------------------------------------
    # TAWARAN FILE MASUK

    def _handle_file_offer(self, sender_id, packet):
        """Tawaran file besar: tampil sebagai bubble file berstatus "offered" di chat
        pengirim (atau grup). Keputusan Terima/Simpan di.../Tolak ada di bubble itu."""
        tid = packet.get("transfer_id")
        if not tid or tid in self._file_transfers:
            return  # tanpa id, atau tawaran yang sama datang dua kali
        sender_name = self._peer_name(sender_id)
        name = packet.get("name") or "file"
        try:
            size = int(packet.get("size") or 0)
        except (TypeError, ValueError):
            size = 0

        is_folder = bool(packet.get("is_folder"))
        try:
            file_count = int(packet.get("file_count") or 0) if is_folder else 0
        except (TypeError, ValueError):
            file_count = 0

        group_id = packet.get("group_id")
        if packet.get("is_group") and group_id in self.active_groups:
            target_id, force_sender = group_id, sender_id
            notif_name = f"{sender_name} in {self.active_groups[group_id].get('name', 'Group')}"
        else:  # file pribadi/broadcast (atau grup yang tidak kita kenal) -> chat pribadi pengirim
            target_id, force_sender = sender_id, None
            notif_name = sender_name

        self._append_message(
            target_id, sender_name, "file", "", is_me=False,
            force_sender_id=force_sender, msg_id=tid,
            extra={"file_name": name, "file_size": size, "file_state": "offered",
                   "file_done": 0, "transfer_id": tid, "offer_sender_id": sender_id,
                   "is_folder": is_folder, "file_count": file_count,
                   "is_voice": bool(packet.get("is_voicenote"))},
        )
        # Didaftarkan supaya laporan progres nanti memakai bubble ini (bukan membuat yang baru).
        self._file_transfers[tid] = {"target_id": target_id, "track_status": False}

        # Pengirim berhenti menunggu setelah batas waktunya (dikirim di paket tawaran, paling lama 1 jam);
        # kita kedaluwarsakan sedikit lebih awal. Pengirim versi lama tidak mengirimnya: pakai pengaturan kita.
        timeout = float(packet.get("approval_timeout")
                        or getattr(configreader, "file_approval_timeout", 60) or 60)
        QTimer.singleShot(int(max(1.0, timeout - 2.0) * 1000), lambda t=tid: self._expire_offer(t))
        if packet.get("is_voicenote"):
            what = f"🎤 Voice message ({format_size(size)})"
        elif is_folder:
            what = f"📁 {name} ({file_count} files, {format_size(size)})"
        else:
            what = f"📎 {name} ({format_size(size)})"
        self._notify_new_message(target_id, notif_name, f"{what} menunggu persetujuanmu")

    def _refresh_file_bubble(self, tid: str):
        bubble = self.bubble_by_msg_id.get(tid)
        if bubble is not None:
            try:
                bubble.refresh_file_state()
            except RuntimeError:  # bubble sudah dihapus (chat berpindah / render ulang)
                pass

    def _answer_offer(self, msg: dict, action: str):
        """action: "accept" | "save_as" | "reject". Dipanggil dari tombol di bubble."""
        tid = msg.get("transfer_id")
        save_path = None
        is_folder = bool(msg.get("is_folder"))
        if action == "save_as" and is_folder:
            # Folder: user memilih folder INDUK; folder kiriman dibuat di dalamnya (nama dibuat unik).
            parent = QFileDialog.getExistingDirectory(self, "Choose where to save the folder", userdata.DOWNLOAD_DIR)
            if not parent:
                return
            save_path = os.path.join(parent, safe_filename(msg.get("file_name"), "folder"))
        elif action == "save_as":
            save_path, _ = QFileDialog.getSaveFileName(self, "Save file as", msg.get("file_name") or "file")
            if not save_path:
                return  # batal memilih lokasi: tawaran tetap menunggu
        # Cari ulang SETELAH dialog: tawaran bisa saja kedaluwarsa selagi dialog terbuka.
        rec = self._file_transfers.get(tid)
        if rec is None:
            return
        target_id = rec["target_id"]
        live = self._find_file_msg(target_id, tid)
        if live is None or live.get("file_state") != "offered":
            return
        sender_id = live.get("offer_sender_id")

        if action == "reject":
            live["file_state"] = "rejected"
            self._file_transfers.pop(tid, None)  # tidak akan ada laporan progres lagi
            self.net.reject_file_offer(sender_id, tid)
        else:
            if save_path is None:
                # Pesan suara disimpan di folder pesan suara aplikasi (supaya dikenali sebagai pesan suara).
                base_dir = userdata.VOICE_DIR if live.get("is_voice") else userdata.DOWNLOAD_DIR
                save_path = userdata.unique_path(
                    os.path.join(base_dir, safe_filename(live.get("file_name"), "folder" if is_folder else "unknown_file")))
            if is_folder:
                # Jaringan membuat folder tujuan (nama unik) dan mengembalikan path akhirnya.
                final = self.net.accept_file_offer(sender_id, tid, save_path)
                if final is None:
                    live["file_state"] = "failed"
                    self._file_transfers.pop(tid, None)
                    self._save_history(target_id)
                    self._refresh_file_bubble(tid)
                    return
                save_path = final
            live["file_state"] = "waiting"
            live["content"] = save_path
            self._recv_file_paths[save_path] = tid
            if not is_folder:
                self.net.accept_file_offer(sender_id, tid, save_path)
            QTimer.singleShot(ACCEPT_STALL_SECONDS * 1000, lambda t=tid: self._fail_if_stalled(t))
        self._save_history(target_id)
        self._refresh_file_bubble(tid)

    def _request_file_again(self, msg: dict):
        """Penerima menekan "Request" pada file yang tadi ditolak/kedaluwarsa: minta pengirim
        mengirim tawaran baru. Hanya di chat pribadi dengan pengirimnya."""
        tid = msg.get("transfer_id")
        sender_id = msg.get("offer_sender_id")
        if not tid or not sender_id:
            return
        if self.active_peer_id != sender_id:
            QMessageBox.information(self, "Request", "Open the private chat with the sender to request this file again.")
            return
        live = self._find_file_msg(sender_id, tid) or msg
        if live.get("file_state") not in ("rejected", "expired"):
            return
        if not self.net.request_file(sender_id, tid):
            QMessageBox.information(self, "Request", "The sender is offline or unreachable, so the request was not sent.")
            return
        live["file_requested_at"] = time.time()
        self._save_history(sender_id)
        self._refresh_file_bubble(tid)
        # Setelah masa tunggu tombol aktif lagi (kalau pengirim tidak menjawab).
        QTimer.singleShot(int(REQUEST_COOLDOWN * 1000) + 500, lambda t=tid: self._refresh_file_bubble(t))

    def _handle_file_request(self, peer_id: str, tid: str):
        """Sisi PENGIRIM: peer meminta file yang dulu ia tolak. Dilayani hanya kalau tawaran itu memang
        milik kita untuk peer ini (bubble di chat pribadinya), statusnya ditolak/kedaluwarsa, dan
        filenya masih ada. File tidak langsung terkirim: penerima tetap harus menyetujui tawaran baru."""
        live = self._find_file_msg(peer_id, tid)
        name_ = self._peer_name(peer_id)
        if live is None or live.get("type") != "file" or not live.get("is_me"):
            userdata.log(f"[INFO] file_request from {name_} for transfer {tid}: the send bubble was not found "
                         "in the chat with that peer, ignored.")
            self._append_message(peer_id, "System", "text",
                                 f"{name_} asked for a file again, but that file offer was not found here.",
                                 is_me=False)
            return
        state = live.get("file_state")
        if state not in ("rejected", "expired", "failed"):
            userdata.log(f"[INFO] file_request from {name_} for transfer {tid} ignored: status {state!r}.")
            return
        count = int(live.get("resend_count") or 0)
        if count >= MAX_RESENDS_PER_FILE:
            userdata.log(f"[INFO] file_request from {name_} for transfer {tid} ignored: already re-sent {count} times.")
            return
        path = live.get("content") or ""
        is_folder = bool(live.get("is_folder"))
        name = live.get("file_name") or os.path.basename(path)
        exists = os.path.isdir(path) if is_folder else os.path.isfile(path)
        if not exists:
            self._append_message(peer_id, "System", "text",
                                 f"{self._peer_name(peer_id)} asked for \"{name}\" again, but it no longer exists on this PC.",
                                 is_me=False)
            return
        live["resend_count"] = count + 1
        self._save_history(peer_id)
        self._append_message(peer_id, "System", "text",
                             f"{self._peer_name(peer_id)} asked for \"{name}\" again. Sending a new offer.",
                             is_me=False)
        if is_folder:
            self._send_folder_to_active(path, target_id=peer_id)
        else:
            self._send_non_image_file("private", path, target_id=peer_id)

    def _expire_offer(self, tid: str):
        """Tawaran tidak dijawab sampai batas waktu: pengirim sudah menyerah."""
        rec = self._file_transfers.get(tid)
        if rec is None:
            return
        live = self._find_file_msg(rec["target_id"], tid)
        if live is None:  # bubble sudah dihapus user
            self._file_transfers.pop(tid, None)
            return
        if live.get("file_state") != "offered":
            return
        live["file_state"] = "expired"
        self._file_transfers.pop(tid, None)
        self._save_history(rec["target_id"])
        self._refresh_file_bubble(tid)

    def _fail_if_stalled(self, tid: str):
        """Sudah diterima tapi pengirim tidak pernah mulai mengirim data."""
        rec = self._file_transfers.get(tid)
        if rec is None:
            return
        live = self._find_file_msg(rec["target_id"], tid)
        if live is None or live.get("file_state") != "waiting":
            return
        live["file_state"] = "failed"  # kalau data datang terlambat, laporan progres akan menimpanya
        self._save_history(rec["target_id"])
        self._refresh_file_bubble(tid)

    # ------------------------------------------------------------------
    # PROGRES TRANSFER (dari networking, lewat sinyal)

    def _find_file_msg(self, target_id: str, transfer_id: str):
        """Cari dict pesan file di histori. Selalu dicari ulang karena membuka chat
        memuat ulang histori dari disk (objek dict lama tidak lagi dipakai)."""
        for m in reversed(self.history.messages(target_id)):
            if m.get("msg_id") == transfer_id:
                return m
        return None

    @staticmethod
    def _done_file_extra(filepath: str) -> dict:
        try:
            size = os.path.getsize(filepath)
        except OSError:
            size = 0
        extra = {"file_name": os.path.basename(filepath), "file_size": size,
                 "file_state": "done", "file_done": size}
        if is_voice_path(filepath):
            extra["is_voice"] = True
        return extra

    def _start_incoming_file(self, event: dict):
        """Buat bubble untuk file masuk saat transfernya mulai. None kalau tidak perlu
        (gambar dibuat saat selesai lewat on_file_received/on_group_file)."""
        tid = event["transfer_id"]
        name = event.get("name") or "file"
        is_folder = bool(event.get("is_folder"))
        if not is_folder and is_image_file(name):
            return None
        sender_id = event.get("peer_id") or ""
        sender_name = self._peer_name(sender_id)
        if event.get("is_group"):
            target_id = event.get("group_id")
            if target_id not in self.active_groups:
                return None
            force_sender = sender_id
        else:
            target_id = sender_id
            force_sender = None
        self._append_message(
            target_id, sender_name, "file", event.get("path", ""), is_me=False,
            force_sender_id=force_sender, msg_id=tid,
            extra={"file_name": name, "file_size": int(event.get("total") or 0),
                   "file_state": "transferring", "file_done": 0, "transfer_id": tid,
                   "is_folder": is_folder, **({"is_voice": True} if is_voice_path(event.get("path", "")) else {})},
        )
        self._file_transfers[tid] = {"target_id": target_id, "track_status": False}
        self._recv_file_paths[event.get("path", "")] = tid
        return self._file_transfers[tid]

    def _handle_file_progress(self, event: dict):
        tid, state = event.get("transfer_id"), event.get("state")
        if not tid or not state:
            return
        batch = self._caption_batches.get(tid)
        if batch is not None:       # gambar ke grup/broadcast yang menunggu caption
            if state in ("done", "rejected", "failed"):
                self._caption_batches.pop(tid, None)
                self._caption_batch_step(batch, tid, state == "done")
            return
        rec = self._file_transfers.get(tid)
        if rec is None:
            if event.get("direction") != "receive":
                return
            rec = self._start_incoming_file(event)
            if rec is None:
                return
        target_id = rec["target_id"]
        msg = self._find_file_msg(target_id, tid)
        if msg is None:
            self._file_transfers.pop(tid, None)
            return

        msg["file_state"] = state
        msg["file_done"] = int(event.get("done") or 0)
        if event.get("total"):
            msg["file_size"] = int(event["total"])
        if event.get("direction") == "receive" and event.get("path"):
            msg["content"] = event["path"]

        if state == "done" and event.get("direction") == "receive" and msg.get("is_voice"):
            sender_name = self._peer_name(event.get("peer_id") or "")
            if event.get("is_group") and target_id in self.active_groups:
                sender_name = f"{sender_name} di {self.active_groups[target_id].get('name', 'Group')}"
            self._notify_new_message(target_id, sender_name, "🎤 Voice message")

        if state in ("done", "rejected", "failed"):
            self._file_transfers.pop(tid, None)
            if rec["track_status"]:
                # perbarui label "Terkirim/Gagal" di footer sekaligus menyimpan histori
                self._handle_message_status_changed(tid, "delivered" if state == "done" else "failed")
            else:
                self._save_history(target_id)

        self._refresh_file_bubble(tid)

    def _handle_file_send_done(self, target_id: str, filepath: str, ok: bool, transfer_id: str = ""):
        if transfer_id:
            # File biasa: status akhir sudah datang lewat laporan progres. Ini hanya pengaman
            # kalau laporan final tidak sampai.
            if transfer_id in self._file_transfers:
                msg = self._find_file_msg(target_id, transfer_id) or {}
                self._handle_file_progress({
                    "transfer_id": transfer_id, "direction": "send",
                    "state": "done" if ok else "failed",
                    "done": msg.get("file_size", 0) if ok else msg.get("file_done", 0),
                    "total": msg.get("file_size", 0),
                })
            return
        if ok:
            self._append_message(target_id, self.username, "image", filepath, is_me=True)
        else:
            self._append_message(target_id, "System", "text", "Failed.", is_me=False)
