"""Transfer file: tawaran masuk, progres, dan status kirim."""
import os
import time

from PySide6.QtWidgets import QFileDialog, QMessageBox
from PySide6.QtCore import QObject, QTimer

from config import reader as configreader
from data import userdata as userdata
from networking.sanitize import safe_filename

from ..helpers import format_size, is_image_file, is_voice_path
from ..album import can_collapse_with, is_collapsible_image
from ..bubble import REQUEST_COOLDOWN
from ..constants import ACCEPT_STALL_SECONDS

MAX_RESENDS_PER_FILE = 5      # berapa kali satu tawaran boleh diminta ulang oleh penerima


def _single_shot(owner, ms: int, fn):
    if isinstance(owner, QObject):
        try:
            QTimer.singleShot(ms, owner, fn)
            return
        except TypeError:
            pass
    QTimer.singleShot(ms, fn)


class FileTransferMixin:
    """Transfer file: tawaran masuk, progres, dan status kirim.

    Mixin untuk LanChatUI: memakai state (self.net, self.history, dst.) yang dibuat di
    LanChatUI.__init__.
    """

    # ------------------------------------------------------------------
    # TAWARAN FILE MASUK

    def _handle_file_offer(self, sender_id, packet):
        """Tawaran file besar: tampil sebagai bubble berstatus "offered" di chat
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
        is_image = not is_folder and is_image_file(name)
        try:
            file_count = int(packet.get("file_count") or 0) if is_folder else 0
        except (TypeError, ValueError):
            file_count = 0

        group_id = packet.get("group_id")
        if packet.get("is_group"):
            if group_id not in self.active_groups:
                return  # tawaran grup yang sudah ditinggalkan / tidak dikenal: abaikan, jangan nyasar ke chat pribadi
            target_id, force_sender = group_id, sender_id
            notif_name = f"{sender_name} in {self.active_groups[group_id].get('name', 'Group')}"
        else:  # file pribadi/broadcast -> chat pribadi pengirim
            target_id, force_sender = sender_id, None
            notif_name = sender_name

        reply_local = self._localize_reply_to(packet.get("reply_to")) if hasattr(self, "_localize_reply_to") else None
        self._append_message(
            target_id, sender_name, "image" if is_image else "file", "", is_me=False,
            force_sender_id=force_sender, msg_id=tid, reply_to=reply_local,
            extra={"file_name": name, "file_size": size, "file_state": "offered",
                   "file_done": 0, "transfer_id": tid, "offer_sender_id": sender_id,
                   "is_folder": is_folder, "file_count": file_count,
                   "is_voice": bool(packet.get("is_voicenote")),
                   **({"image_preview": packet.get("image_preview", "")} if is_image else {})},
        )
        # Didaftarkan supaya laporan progres nanti memakai bubble ini (bukan membuat yang baru).
        self._file_transfers[tid] = {"target_id": target_id, "track_status": False}

        # Pengirim berhenti menunggu setelah batas waktunya (dikirim di paket tawaran, paling lama 1 jam);
        # kita kedaluwarsakan sedikit lebih awal. Pengirim versi lama tidak mengirimnya: pakai pengaturan kita.
        timeout = float(packet.get("approval_timeout")
                        or getattr(configreader, "file_approval_timeout", 60) or 60)
        _single_shot(self, int(max(1.0, timeout - 2.0) * 1000), lambda t=tid: self._expire_offer(t))
        if packet.get("is_voicenote"):
            what = f"🎤 Voice message ({format_size(size)})"
        elif is_folder:
            what = f"📁 {name} ({file_count} files, {format_size(size)})"
        else:
            what = f"📎 {name} ({format_size(size)})"
        self._notify_new_message(target_id, notif_name, f"{what} is waiting for your approval")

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
        live = self.history.find_message(target_id, tid, newest_first=True)
        if live is None or live.get("file_state") != "offered":
            return
        sender_id = live.get("offer_sender_id")

        if action == "reject":
            self.history.update_message(target_id, live, {"file_state": "rejected"}, persist=False)
            self._file_transfers.pop(tid, None)  # tidak akan ada laporan progres lagi
            self.net.reject_file_offer(sender_id, tid)
        else:
            claim_unique = save_path is None
            if save_path is None:
                # Pesan suara disimpan di folder pesan suara aplikasi (supaya dikenali sebagai pesan suara).
                base_dir = userdata.VOICE_DIR if live.get("is_voice") else userdata.DOWNLOAD_DIR
                save_path = userdata.unique_path(
                    os.path.join(base_dir, safe_filename(live.get("file_name"), "folder" if is_folder else "unknown_file")))
            final = self.net.accept_file_offer(sender_id, tid, save_path, claim_unique=claim_unique)
            if final is None:
                self.history.update_message(target_id, live, {"file_state": "failed"}, persist=False)
                self._file_transfers.pop(tid, None)
            else:
                self.history.update_message(target_id, live, {"file_state": "waiting", "content": final}, persist=False)
                _single_shot(self, ACCEPT_STALL_SECONDS * 1000, lambda t=tid: self._fail_if_stalled(t))
        self.history.save(target_id)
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
        live = self.history.find_message(sender_id, tid, newest_first=True) or msg
        if live.get("file_state") not in ("rejected", "expired"):
            return
        if not self.net.request_file(sender_id, tid):
            QMessageBox.information(self, "Request", "The sender is offline or unreachable, so the request was not sent.")
            return
        self.history.update_message(sender_id, live, {"file_requested_at": time.time()})
        self._refresh_file_bubble(tid)
        # Setelah masa tunggu tombol aktif lagi (kalau pengirim tidak menjawab).
        _single_shot(self, int(REQUEST_COOLDOWN * 1000) + 500, lambda t=tid: self._refresh_file_bubble(t))

    def _handle_file_request(self, peer_id: str, tid: str):
        """Sisi PENGIRIM: peer meminta file yang dulu ia tolak. Dilayani hanya kalau tawaran itu memang
        milik kita untuk peer ini (bubble di chat pribadinya), statusnya ditolak/kedaluwarsa, dan
        filenya masih ada. File tidak langsung terkirim: penerima tetap harus menyetujui tawaran baru."""
        live = self.history.find_message(peer_id, tid, newest_first=True)
        name_ = self._peer_name(peer_id)
        if live is None or live.get("type") not in ("file", "image") or not live.get("is_me"):
            userdata.log(f"[INFO] file_request from {name_} for transfer {tid}: the send bubble was not found "
                         "in the chat with that peer, ignored.")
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
        self.history.update_message(peer_id, live, {"resend_count": count + 1})
        self._append_message(peer_id, "System", "text",
                             f"{self._peer_name(peer_id)} asked for \"{name}\" again. Sending a new offer.",
                             is_me=False)
        if is_folder:
            self._send_folder_to_active(path, target_id=peer_id)
        elif live.get("type") == "image":
            self._send_images_now(peer_id, [path])
        else:
            self._send_non_image_file("private", path, target_id=peer_id,
                                      is_voicenote=bool(live.get("is_voice")))

    def _expire_offer(self, tid: str):
        """Tawaran tidak dijawab sampai batas waktu: pengirim sudah menyerah."""
        rec = self._file_transfers.get(tid)
        if rec is None:
            return
        target_id = rec["target_id"]
        live = self.history.find_message(target_id, tid, newest_first=True)
        if live is None:  # bubble sudah dihapus user
            self._file_transfers.pop(tid, None)
            return
        if live.get("file_state") != "offered":
            return
        self.history.update_message(target_id, live, {"file_state": "expired"}, persist=False)
        self._file_transfers.pop(tid, None)
        self.history.save(target_id)
        self._refresh_file_bubble(tid)

    def _fail_if_stalled(self, tid: str):
        """Sudah diterima tapi pengirim tidak pernah mulai mengirim data."""
        rec = self._file_transfers.get(tid)
        if rec is None:
            return
        target_id = rec["target_id"]
        live = self.history.find_message(target_id, tid, newest_first=True)
        if live is None or live.get("file_state") != "waiting":
            return
        self.history.update_message(target_id, live, {"file_state": "failed"}, persist=False)
        self._file_transfers.pop(tid, None)
        self.history.save(target_id)
        self._refresh_file_bubble(tid)

    # ------------------------------------------------------------------
    # PROGRES TRANSFER (dari networking, lewat sinyal)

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
        """Buat bubble saat unduhan otomatis mulai. Tawaran manual sudah punya bubble."""
        tid = event["transfer_id"]
        name = event.get("name") or "file"
        is_folder = bool(event.get("is_folder"))
        is_image = not is_folder and is_image_file(name)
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
        if self.history.find_message(target_id, tid, newest_first=True) is not None:
            self._file_transfers[tid] = {"target_id": target_id, "track_status": False}
            return self._file_transfers[tid]
        is_voice = bool(event.get("is_voicenote")) or is_voice_path(event.get("path", ""))
        reply_local = self._localize_reply_to(event.get("reply_to")) if hasattr(self, "_localize_reply_to") else None
        self._append_message(
            target_id, sender_name, "image" if is_image else "file", event.get("path", ""), is_me=False,
            force_sender_id=force_sender, msg_id=tid, reply_to=reply_local,
            extra={"file_name": name, "file_size": int(event.get("total") or 0),
                   "file_state": "transferring", "file_done": 0, "transfer_id": tid,
                   "is_folder": is_folder, **({"is_voice": True} if is_voice else {}),
                   **({"image_preview": event.get("image_preview", "")} if is_image else {})},
        )
        self._file_transfers[tid] = {"target_id": target_id, "track_status": False, "auto_accepted": True}
        return self._file_transfers[tid]

    def _handle_file_progress(self, event: dict):
        tid, state = event.get("transfer_id"), event.get("state")
        if not tid or not state:
            return
        finished = state in ("done", "rejected", "failed")
        if finished:
            batch = self._caption_batches.pop(tid, None)
            if batch is not None:
                self._caption_batch_step(batch, tid, state == "done")
        receiving = event.get("direction") == "receive"
        rec = self._file_transfers.get(tid)
        if rec is None:
            if not receiving:
                return
            rec = self._start_incoming_file(event)
            if rec is None:
                return
        target_id = rec["target_id"]
        path = event.get("path") if receiving else None
        msg = self.history.find_message(target_id, tid, newest_first=True)
        if msg is None:
            self._file_transfers.pop(tid, None)
            return
        if state == "done" and path and not msg.get("is_folder"):
            key = (event.get("peer_id"), path)
            self._recv_file_paths[key] = self._recv_file_paths.get(key, 0) + 1

        changes = {"file_state": state, "file_done": int(event.get("done") or 0)}
        if event.get("total"):
            changes["file_size"] = int(event["total"])
        if path:
            changes["content"] = path

        remove = ("image_preview",) if state == "done" else ()
        self.history.update_message(target_id, msg, changes, remove=remove, persist=False)

        if state == "done" and receiving and rec.get("auto_accepted"):
            sender_name = self._peer_name(event.get("peer_id") or "")
            if event.get("is_group") and target_id in self.active_groups:
                sender_name = f"{sender_name} in {self.active_groups[target_id].get('name', 'Group')}"
            if msg.get("is_voice"):
                notif_body = "🎤 Voice message"
            elif msg.get("type") == "image":
                notif_body = f"🖼️ {msg.get('file_name') or 'Image'}"
            else:
                notif_body = f"📎 {msg.get('file_name') or 'File'}"
            self._notify_new_message(target_id, sender_name, notif_body)

        if finished:
            self._file_transfers.pop(tid, None)
            if rec["track_status"]:
                # perbarui label "Terkirim/Gagal" di footer sekaligus menyimpan histori
                self._handle_message_status_changed(tid, "delivered" if state == "done" else "failed")
            else:
                self.history.save(target_id)

        self._refresh_file_bubble(tid)
        if state == "done" and target_id == self.active_peer_id and is_collapsible_image(msg) \
                and hasattr(self, "_render_chat_history"):
            msgs = self.history.cached_messages(target_id)
            pos = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i] is msg), None)
            if pos is not None:
                adj_prev = pos > 0 and can_collapse_with(msgs[pos - 1], msg)
                adj_next = pos + 1 < len(msgs) and can_collapse_with(msg, msgs[pos + 1])
                if adj_prev or adj_next:
                    self._render_chat_history(target_id, keep_loaded=True)

    def _handle_file_send_done(self, target_id: str, _filepath: str, ok: bool, transfer_id: str):
        # Pengaman kalau laporan progres final tidak sampai.
        if transfer_id not in self._file_transfers:
            return
        msg = self.history.find_message(target_id, transfer_id, newest_first=True) or {}
        self._handle_file_progress({
            "transfer_id": transfer_id, "direction": "send",
            "state": "done" if ok else "failed",
            "done": msg.get("file_size", 0) if ok else msg.get("file_done", 0),
            "total": msg.get("file_size", 0),
        })
