"""Lampiran: file picker, drag-drop, dan paste gambar dari clipboard."""
import os
import uuid
import threading

from PySide6.QtWidgets import QMessageBox, QFileDialog, QApplication
from PySide6.QtGui import QIcon, QImage, QKeySequence, QPixmap

from data import userdata as userdata
from networking.folder import MAX_FOLDER_DEPTH, MAX_FOLDER_FILES, scan_folder

from ..helpers import classify_target, is_image_file
from ..constants import MULTI_TARGET_KINDS
from ..thumbnails import make_image_preview

FOLDER_MODE_SECONDS = 15  # tombol folder kembali jadi tombol emoji kalau tidak dipakai
MAX_STAGED_IMAGES = 8     # gambar yang boleh menunggu di pratinjau untuk satu pesan


class _CaptionBatch:
    """Gambar ke grup/broadcast yang sedang dikirim; caption menunggu semuanya selesai."""
    __slots__ = ("target_id", "text", "reply", "waiting", "any_ok")

    def __init__(self, target_id: str, text: str, reply):
        self.target_id, self.text, self.reply = target_id, text, reply
        self.waiting = set()       # transfer_id yang belum selesai
        self.any_ok = False


class AttachmentMixin:
    """Lampiran: file picker, drag-drop, dan paste gambar dari clipboard.

    Mixin untuk LanChatUI: memakai state (self.net, self.history, dst.) yang dibuat di
    LanChatUI.__init__.
    """

    # ------------------------------------------------------------------
    # DRAG-DROP & PASTE

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()

    def dropEvent(self, event):
        target_id = self.active_peer_id
        if not target_id:
            QMessageBox.information(self, "Info", "Select a contact before sending a file.")
            return

        mime = event.mimeData()
        if mime.hasUrls():
            paths = [url.toLocalFile() for url in mime.urls() if url.toLocalFile()]
            if not paths:
                return
            if not self._check_group_file_allowed(target_id):
                return
            images = []
            others = []
            for p in paths:
                if os.path.isdir(p):
                    others.append(("dir", p))
                elif os.path.isfile(p):
                    if is_image_file(p):
                        images.append(p)
                    else:
                        others.append(("file", p))
            if images:
                self._stage_images(images, target_id=target_id)
            oversized = []
            for kind, p in others:
                if kind == "dir":
                    self._send_folder_to_active(p, target_id=target_id)
                else:
                    if not self._check_group_file_allowed(target_id, p, silent=True):
                        oversized.append(os.path.basename(p))
                        continue
                    self._send_non_image_file(classify_target(target_id), p, target_id=target_id)
            if oversized:
                max_mb = ((self.active_groups.get(target_id) or {}).get("settings") or {}).get("max_file_size_mb")
                QMessageBox.warning(
                    self, "File too large",
                    f"{len(oversized)} file(s) exceeded the group limit of {max_mb} MB and were skipped:\n"
                    + "\n".join(oversized[:8]) + ("\n..." if len(oversized) > 8 else ""),
                )
        elif mime.hasImage():
            self._stage_clipboard_image(mime)

    def keyPressEvent(self, event):
        # Ctrl+V di luar kotak ketik: gambar dari clipboard masuk ke pratinjau lampiran.
        # (Di dalam kotak ketik, paste ditangani ChatInput.)
        if event.matches(QKeySequence.StandardKey.Paste) and self.active_peer_id:
            mime = QApplication.clipboard().mimeData()
            if mime.hasImage():
                self._stage_clipboard_image(mime)
                return
        super().keyPressEvent(event)

    # ------------------------------------------------------------------
    # PRATINJAU LAMPIRAN GAMBAR (gambar menunggu dulu; teks di kotak ketik = caption)

    def _stage_clipboard_image(self, mime):
        data = mime.imageData()
        if isinstance(data, QPixmap):
            data = data.toImage()
        if isinstance(data, QImage):
            self._on_image_pasted(data)

    def _on_image_pasted(self, image: QImage):
        """Gambar dari clipboard (mis. Snipping Tool): simpan lalu masukkan ke pratinjau."""
        if not self.active_peer_id or image.isNull():
            return
        # Disimpan di folder data pengguna (bukan %TEMP%) supaya bubble gambar di histori
        # tetap bisa dibuka setelah Windows membersihkan folder sementara.
        os.makedirs(userdata.CLIPBOARD_DIR, exist_ok=True)
        path = os.path.join(userdata.CLIPBOARD_DIR, f"clipboard_paste_{uuid.uuid4().hex[:8]}.png")
        if not image.save(path, "PNG"):
            return
        before = len(self._staged_images.get(self.active_peer_id, ()))
        self._stage_images([path])
        staged = self._staged_images.get(self.active_peer_id, ())
        if len(staged) == before and path not in staged:
            try:
                os.remove(path)  # dibuang bila ditolak izin grup/ukuran/batas gambar
            except OSError:
                pass

    def _check_group_file_allowed(self, target_id: str, filepath: str = None,
                                  total_bytes: int = None, silent: bool = False) -> bool:
        if classify_target(target_id) != "group":
            return True
        settings = (self.active_groups.get(target_id) or {}).get("settings") or {}
        if not settings.get("allow_file_sharing", True):
            if not silent:
                QMessageBox.information(
                    self, "File sharing disabled",
                    "File sharing is disabled in this group.",
                )
            return False
        max_mb = settings.get("max_file_size_mb")
        if max_mb is not None and (filepath or total_bytes is not None):
            try:
                raw_bytes = total_bytes if total_bytes is not None else os.path.getsize(filepath)
                size_mb = raw_bytes / (1024 * 1024)
                if size_mb > float(max_mb):
                    if not silent:
                        QMessageBox.warning(
                            self, "File too large",
                            f"This {'folder' if total_bytes is not None else 'file'} exceeds the group limit of {max_mb} MB.",
                        )
                    return False
            except OSError:
                if not silent:
                    QMessageBox.warning(self, "File unreadable", "This file could not be read, so it was not sent.")
                return False
        return True

    def _stage_images(self, paths, target_id: str = None):
        """Tambahkan gambar ke pratinjau di chat aktif (atau `target_id`). Belum dikirim: dikirim
        lewat tombol kirim atau Enter, bersama caption (teks di kotak ketik) bila ada."""
        target_id = target_id or self.active_peer_id
        if not target_id:
            return
        if not self._check_group_file_allowed(target_id):
            return
        staged = self._staged_images.setdefault(target_id, [])
        for path in paths:
            path = os.path.abspath(path)
            if path in staged or not os.path.isfile(path):
                continue
            if not self._check_group_file_allowed(target_id, path):
                continue
            if len(staged) >= MAX_STAGED_IMAGES:
                QMessageBox.information(self, "Too many images",
                                        f"You can attach up to {MAX_STAGED_IMAGES} images to one message.")
                break
            staged.append(path)
        if not staged:
            self._staged_images.pop(target_id, None)
        self._refresh_attachment_strip()
        self.text_input.setFocus()

    def _remove_staged_image(self, path: str):
        target_id = self.active_peer_id
        staged = self._staged_images.get(target_id, [])
        if path in staged:
            staged.remove(path)
            self._discard_clipboard_file(path)
        if not staged:
            self._staged_images.pop(target_id, None)
        self._refresh_attachment_strip()
        self.text_input.setFocus()

    def _clear_staged_for_target(self, target_id: str):
        for path in self._staged_images.pop(target_id, []):
            self._discard_clipboard_file(path)
        if self.active_peer_id == target_id:
            self._refresh_attachment_strip()

    def _clear_all_staged(self):
        for target_id in list(self._staged_images.keys()):
            for path in self._staged_images.pop(target_id, []):
                self._discard_clipboard_file(path)

    @staticmethod
    def _discard_clipboard_file(path: str):
        """Hapus berkas hasil paste yang batal dikirim. Hanya berkas buatan aplikasi di
        CLIPBOARD_DIR; file asli milik pengguna tidak pernah disentuh."""
        try:
            norm = os.path.normcase(os.path.abspath(path))
            clip_dir = os.path.normcase(os.path.abspath(userdata.CLIPBOARD_DIR))
            if (os.path.dirname(norm) == clip_dir
                    and os.path.basename(norm).startswith("clipboard_paste_")):
                os.remove(path)
        except OSError as _exc:
            userdata.log_ignored("_discard_clipboard_file", _exc)

    def _refresh_attachment_strip(self):
        """Samakan strip pratinjau dengan gambar yang menunggu di chat aktif."""
        staged = self._staged_images.get(self.active_peer_id, []) if self.active_peer_id else []
        if self.attachment_strip.paths() == staged:
            return
        near_bottom = self.scroll_manager.is_near_bottom(80) or self.scroll_manager.wants_bottom
        self.attachment_strip.set_paths(staged)
        self.text_input.setPlaceholderText("Add a caption..." if staged else "Message...")
        self._update_send_button()      # gambar menunggu: ikon kirim; tidak ada: mic kalau teks juga kosong
        if near_bottom:  # area chat menyusut/melebar: jaga pesan terakhir tetap terlihat
            self.scroll_manager.begin(("bottom",), ms=300)

    def _send_staged_images(self, target_id: str, caption: str):
        """Kirim semua gambar di pratinjau (dipanggil tombol kirim / Enter)."""
        paths = self._staged_images.pop(target_id, [])
        reply = self.reply_target if caption else None   # balasan hanya ikut caption
        self.text_input.clear()
        self._refresh_attachment_strip()
        self._send_images_now(target_id, paths, caption, reply)

    def _send_images_now(self, target_id: str, paths, caption: str = "", reply=None, image_reply=None):
        """Kirim gambar ke target. Caption (pesan teks biasa) baru dikirim SETELAH semua gambar
        selesai terkirim, supaya penerima melihat gambar dulu lalu caption-nya."""
        kind = classify_target(target_id)
        private = kind == "private"
        items = []
        for path in paths:
            if not os.path.isfile(path):
                continue
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            xid = uuid.uuid4().hex
            self._append_message(
                target_id, self.username, "image", path, is_me=True, msg_id=xid,
                reply_to=image_reply, track_status=private,
                extra={"file_name": os.path.basename(path), "file_size": size, "file_state": "queued",
                       "file_done": 0, "transfer_id": xid},
            )
            self._file_transfers[xid] = {"target_id": target_id, "track_status": private}
            items.append((xid, path, make_image_preview(path)))
        if not items:
            if caption and self.active_peer_id == target_id and not self.text_input.toPlainText():
                self.text_input.setPlainText(caption)
            return

        if kind in MULTI_TARGET_KINDS:
            members = self._members_for(kind, target_id)
            if caption:
                batch = _CaptionBatch(target_id, caption, reply)
                batch.waiting.update(xid for xid, _path, _preview in items)
                self._caption_batches.update(dict.fromkeys(batch.waiting, batch))
            for xid, path, preview in items:
                if kind == "group":
                    self.net.send_group_file(target_id, members, path, transfer_id=xid, image_preview=preview)
                else:
                    self.net.send_broadcast_file(members, path, transfer_id=xid, image_preview=preview)
            return

        # Private: satu thread, gambar satu per satu, lalu caption.
        job_id = uuid.uuid4().hex
        if caption:
            self._caption_jobs[job_id] = (caption, reply)
        wire_img_reply = self._reply_to_wire(image_reply) if image_reply else None

        def worker():
            any_ok = False
            for xid, path, preview in items:
                try:
                    kwargs = {"transfer_id": xid, "image_preview": preview}
                    if wire_img_reply is not None:
                        kwargs["reply_to"] = wire_img_reply
                    ok = self.net.send_file(target_id, path, **kwargs)
                except Exception as e:
                    userdata.log_exception(f"Could not send image {os.path.basename(path)!r}", e, "WARN")
                    ok = False
                any_ok = any_ok or ok
                self.signals.file_send_done.emit(target_id, path, ok, xid)
            if caption:
                self.signals.caption_ready.emit(target_id, job_id, any_ok)

        threading.Thread(target=worker, daemon=True).start()

    def _on_caption_ready(self, target_id: str, job_id: str, any_ok: bool):
        job = self._caption_jobs.pop(job_id, None)
        if job is not None:
            self._finish_caption(target_id, job[0], job[1], any_ok)

    def _caption_batch_step(self, batch: "_CaptionBatch", transfer_id: str, ok: bool):
        """Satu gambar ke grup/broadcast selesai; kalau semuanya sudah, kirim caption."""
        batch.waiting.discard(transfer_id)
        batch.any_ok = batch.any_ok or ok
        if not batch.waiting:
            self._finish_caption(batch.target_id, batch.text, batch.reply, batch.any_ok)

    def _finish_caption(self, target_id: str, text: str, reply, any_ok: bool):
        if any_ok:
            kind = classify_target(target_id)
            if (kind == "group" and target_id not in self.active_groups) or (
                    kind == "broadcast_custom" and target_id not in self.active_broadcasts):
                return
            self._deliver_text(target_id, text, reply)
            if reply is not None and self.reply_target is reply:
                self._cancel_reply()
        elif self.active_peer_id == target_id and not self.text_input.toPlainText():
            self.text_input.setPlainText(text)    # semua gambar gagal: ketikan caption tidak hilang

    # ------------------------------------------------------------------
    # KIRIM FILE

    def _on_attach_clicked(self):
        """Klik pertama pada tombol file: tombol emoji berubah jadi tombol folder. Lalu salah satu
        dari keduanya (file / folder) membuka Explorer. Klik tombol file lagi = pilih file."""
        if self._folder_mode:
            self._set_folder_mode(False)
            self._open_file_dialog()
        else:
            self._set_folder_mode(True)

    def _set_folder_mode(self, on: bool):
        self._folder_mode = on
        self.btn_folder.setVisible(on)
        self.btn_poll.setVisible(on and self._poll_group(self.active_peer_id) is not None)
        self.btn_emoji.setVisible(not on)
        self.btn_attach.setToolTip("Choose a file" if on else "Send a file")
        # Saat mode pilih: tombol file berubah jadi ikon dokumen (supportfile/send_document.png).
        self.btn_attach.setIcon(QIcon())
        self.btn_attach.setText("")
        if on:
            self._set_button_icon(self.btn_attach, "send_document", "📄")
        else:
            self._set_button_icon(self.btn_attach, "send_file", "📎")
        if on:
            self._folder_mode_timer.start(FOLDER_MODE_SECONDS * 1000)
        else:
            self._folder_mode_timer.stop()

    def _open_folder_dialog(self):
        self._set_folder_mode(False)
        target_id = self.active_peer_id
        if not target_id:
            QMessageBox.information(self, "Info", "Select a contact before sending a folder.")
            return
        folder = QFileDialog.getExistingDirectory(self, "Select a folder to send", "")
        if folder:
            self._send_folder_to_active(folder, target_id=target_id)

    def _open_file_dialog(self):
        self._set_folder_mode(False)
        target_id = self.active_peer_id
        if not target_id:
            QMessageBox.information(self, "Info", "Select a contact before sending a file.")
            return
        filepath, _ = QFileDialog.getOpenFileName(
            self, "Select a file to send", "",
            "All Files (*);;Images (*.png *.jpg *.jpeg *.webp *.gif *.bmp)"
        )
        if not filepath:
            return
        self._send_file_to_active(filepath, target_id=target_id)

    def _send_file_to_active(self, filepath: str, target_id: str = None):
        """Dari file picker dan drag-drop. Gambar masuk ke pratinjau dulu (dikirim lewat tombol
        kirim / Enter, boleh dengan caption); file lain langsung dikirim sebagai bubble file
        dengan bar progres."""
        target_id = target_id or self.active_peer_id
        if not target_id:
            return
        if is_image_file(filepath):
            self._stage_images([filepath], target_id=target_id)
            return
        self._send_non_image_file(classify_target(target_id), filepath, target_id=target_id)

    def _send_non_image_file(self, kind: str, filepath: str, target_id: str = None,
                             is_voicenote: bool = False, reply_to=None):
        def _cleanup_rejected_voice():
            if is_voicenote and filepath:
                try:
                    os.remove(filepath)
                except OSError:
                    pass

        target_id = target_id or self.active_peer_id
        if kind == "group" and not self._check_group_file_allowed(target_id, filepath):
            _cleanup_rejected_voice()
            return
        if kind == "group" and hasattr(self, "_check_group_slow_mode") and not self._check_group_slow_mode(target_id):
            _cleanup_rejected_voice()
            return
        try:
            size = os.path.getsize(filepath)
        except OSError:
            _cleanup_rejected_voice()
            QMessageBox.warning(self, "File unreadable", "This file could not be read, so it was not sent.")
            return
        transfer_id = uuid.uuid4().hex
        private = kind == "private"
        # Bubble langsung muncul (status menunggu); progres selanjutnya datang dari networking.
        self._append_message(
            target_id, self.username, "file", filepath, is_me=True, msg_id=transfer_id,
            reply_to=reply_to, track_status=private,
            extra={"file_name": os.path.basename(filepath), "file_size": size, "file_state": "waiting",
                   "file_done": 0, "transfer_id": transfer_id, **({"is_voice": True} if is_voicenote else {})},
        )
        self._file_transfers[transfer_id] = {"target_id": target_id, "track_status": private}

        if kind == "group":
            self.net.send_group_file(target_id, self._members_for(kind, target_id), filepath,
                                     transfer_id=transfer_id, is_voicenote=is_voicenote)
        elif kind in ("broadcast_all", "broadcast_custom"):
            self.net.send_broadcast_file(self._members_for(kind, target_id), filepath,
                                         transfer_id=transfer_id, is_voicenote=is_voicenote)
        else:
            wire_reply = self._reply_to_wire(reply_to) if reply_to else None

            def worker(tid=target_id, path=filepath, xid=transfer_id):
                ok = False
                try:
                    kwargs = {"transfer_id": xid, "is_voicenote": is_voicenote}
                    if wire_reply is not None:
                        kwargs["reply_to"] = wire_reply
                    ok = self.net.send_file(tid, path, **kwargs)
                except Exception as exc:
                    userdata.log(f"[WARN] send_file worker failed: {type(exc).__name__}: {exc}")
                self.signals.file_send_done.emit(tid, path, ok, xid)

            threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # KIRIM FOLDER

    def _send_folder_to_active(self, folder: str, target_id: str = None):
        """Kirim satu folder (file demi file, sub-folder ikut) ke target aktif (atau `target_id`).
        Penerima SELALU diminta persetujuan (Accept / Save as / Reject)."""
        target_id = target_id or self.active_peer_id
        if not target_id:
            return
        if not self._check_group_file_allowed(target_id):
            return
        folder = os.path.abspath(folder)
        scan = scan_folder(folder)
        if scan.too_many:
            QMessageBox.warning(self, "Folder too large",
                                f"This folder has more than {MAX_FOLDER_FILES} files, so it was not sent. "
                                "Send a smaller folder.")
            return
        if not scan.files:
            QMessageBox.information(self, "Empty folder", "This folder has no files to send.")
            return
        if not self._check_group_file_allowed(target_id, total_bytes=scan.total):
            return
        if hasattr(self, "_check_group_slow_mode") and not self._check_group_slow_mode(target_id):
            return
        if scan.skipped:
            QMessageBox.information(
                self, "Some items skipped",
                f"{scan.skipped} item(s) will not be sent: shortcuts/links, special files, unreadable files, "
                f"paths that are too long, or folders nested deeper than {MAX_FOLDER_DEPTH} levels.")

        kind = classify_target(target_id)
        private = kind == "private"
        transfer_id = uuid.uuid4().hex
        name = os.path.basename(os.path.normpath(folder)) or folder
        self._append_message(
            target_id, self.username, "file", folder, is_me=True, msg_id=transfer_id, track_status=private,
            extra={"file_name": name, "file_size": scan.total, "file_state": "waiting", "file_done": 0,
                   "transfer_id": transfer_id, "is_folder": True, "file_count": len(scan.files)},
        )
        self._file_transfers[transfer_id] = {"target_id": target_id, "track_status": private}

        if kind == "group":
            self.net.send_group_folder(target_id, self._members_for(kind, target_id), folder,
                                       transfer_id=transfer_id)
        elif kind in MULTI_TARGET_KINDS:
            self.net.send_broadcast_folder(self._members_for(kind, target_id), folder, transfer_id=transfer_id)
        else:
            def worker(tid=target_id, path=folder, xid=transfer_id):
                ok = False
                try:
                    ok = self.net.send_folder(tid, path, transfer_id=xid)
                except Exception as exc:
                    userdata.log(f"[WARN] send_folder worker failed: {type(exc).__name__}: {exc}")
                self.signals.file_send_done.emit(tid, path, ok, xid)

            threading.Thread(target=worker, daemon=True).start()
