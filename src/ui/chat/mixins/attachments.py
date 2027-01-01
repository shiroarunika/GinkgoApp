import os
import uuid
import threading

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QMessageBox, QFileDialog, QApplication
from PySide6.QtGui import QIcon, QImage, QKeySequence, QPixmap

from data.handled_log import log_handled as _log_handled

from config import reader as configreader
from data import userdata as userdata
from networking.folder import MAX_FOLDER_DEPTH, MAX_FOLDER_FILES, scan_folder

from ..chat_input import ChatInput
from ..helpers import classify_target, is_image_file
from ..constants import MULTI_TARGET_KINDS
from ..thumbnails import make_image_preview

FOLDER_MODE_SECONDS = 15


class _CaptionBatch:
    __slots__ = ("target_id", "text", "reply", "waiting", "any_ok")

    def __init__(self, target_id: str, text: str, reply):
        self.target_id, self.text, self.reply = target_id, text, reply
        self.waiting = set()
        self.any_ok = False


class _FolderModeOutsideFilter(QObject):

    def __init__(self, owner):
        super().__init__(owner)
        self._owner = owner

    def eventFilter(self, _obj, event):
        etype = event.type()
        if etype == QEvent.Type.MouseButtonPress:
            gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else None
            if gpos is not None:
                buttons = (
                    getattr(self._owner, "btn_attach", None),
                    getattr(self._owner, "btn_folder", None),
                    getattr(self._owner, "btn_poll", None),
                )
                for btn in buttons:
                    if btn is not None and btn.isVisible():
                        if btn.rect().contains(btn.mapFromGlobal(gpos)):
                            return False
            self._owner._set_folder_mode(False)
        elif etype == QEvent.Type.WindowDeactivate:
            self._owner._set_folder_mode(False)
        return False


class AttachmentMixin:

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
            raw_paths = [url.toLocalFile() for url in mime.urls() if url.toLocalFile()]
            paths = [p for p in raw_paths if os.path.isfile(p) or os.path.isdir(p)]
            if not paths:
                return
            if not self._check_group_file_allowed(target_id):
                return
            has_staged = bool(self._staged_images.get(target_id))
            if len(paths) == 1 and not has_staged:
                only = paths[0]
                if os.path.isdir(only):
                    self._send_folder_to_active(only, target_id=target_id)
                    return
                if not is_image_file(only):
                    self._send_non_image_file(classify_target(target_id), only, target_id=target_id)
                    return
            self._stage_images(paths, target_id=target_id)
        elif mime.hasImage():
            self._stage_clipboard_image(mime)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Paste) and self.active_peer_id:
            mime = QApplication.clipboard().mimeData()
            paths = ChatInput._local_paths(mime)
            if paths:
                self._stage_images(paths)
                return
            if mime.hasImage():
                self._stage_clipboard_image(mime)
                return
        super().keyPressEvent(event)

    def _stage_clipboard_image(self, mime):
        data = mime.imageData()
        if isinstance(data, QPixmap):
            data = data.toImage()
        if isinstance(data, QImage):
            self._on_image_pasted(data)

    def _on_image_pasted(self, image: QImage):
        if not self.active_peer_id or image.isNull():
            return
        from PySide6.QtCore import QBuffer, QIODevice
        from core import vault_media as vault_media
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        try:
            if not image.save(buf, "PNG"):
                return
            raw = bytes(buf.data())
        finally:
            buf.close()
        os.makedirs(userdata.CLIPBOARD_DIR, exist_ok=True)
        path = os.path.join(userdata.CLIPBOARD_DIR, f"clipboard_paste_{uuid.uuid4().hex[:8]}.png")
        try:
            vault_media.write_encrypted(path, raw)
        except Exception:
            return
        before = len(self._staged_images.get(self.active_peer_id, ()))
        self._stage_images([path])
        staged = self._staged_images.get(self.active_peer_id, ())
        if len(staged) == before and path not in staged:
            try:
                os.remove(path)
            except OSError:
                _log_handled("[ATTACHMENTS] _on_image_pasted | Could not remove rejected image")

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
                from core import vault_media as vault_media
                raw_bytes = total_bytes if total_bytes is not None else vault_media.logical_size(filepath)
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
        target_id = target_id or self.active_peer_id
        if not target_id:
            return
        if not self._check_group_file_allowed(target_id):
            return
        staged = self._staged_images.setdefault(target_id, [])
        oversized = []
        blocked_exec = []
        block_exec = configreader.get_block_executable_files()
        for path in paths:
            path = os.path.abspath(path)
            if path in staged or not (os.path.isfile(path) or os.path.isdir(path)):
                continue
            if block_exec and os.path.isfile(path):
                from networking.sanitize import is_executable_file
                if is_executable_file(path):
                    blocked_exec.append(os.path.basename(path))
                    continue
            if os.path.isfile(path) and not self._check_group_file_allowed(target_id, path, silent=True):
                oversized.append(os.path.basename(path))
                continue
            staged.append(path)
        if blocked_exec:
            from core import security_events
            security_events.emit("TRANSFER", "blocked_executable_attach", f"Blocked {len(blocked_exec)} executable file(s)", "WARN")
            QMessageBox.warning(
                self, "Executable blocked",
                "Executable files are blocked by Advanced Settings (Block executable files):\n"
                + "\n".join(blocked_exec[:8]) + ("\n..." if len(blocked_exec) > 8 else ""),
            )
        if oversized:
            max_mb = ((self.active_groups.get(target_id) or {}).get("settings") or {}).get("max_file_size_mb")
            QMessageBox.warning(
                self, "File too large",
                f"{len(oversized)} file(s) exceeded the group limit of {max_mb} MB and were skipped:\n"
                + "\n".join(oversized[:8]) + ("\n..." if len(oversized) > 8 else ""),
            )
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
        try:
            norm = os.path.normcase(os.path.abspath(path))
            clip_dir = os.path.normcase(os.path.abspath(userdata.CLIPBOARD_DIR))
            if (os.path.dirname(norm) == clip_dir
                    and os.path.basename(norm).startswith("clipboard_paste_")):
                os.remove(path)
        except OSError as _exc:
            userdata.log_ignored("_discard_clipboard_file", _exc)

    def _refresh_attachment_strip(self):
        staged = self._staged_images.get(self.active_peer_id, []) if self.active_peer_id else []
        if self.attachment_strip.paths() == staged:
            return
        near_bottom = self.scroll_manager.is_near_bottom(80) or self.scroll_manager.wants_bottom
        self.attachment_strip.set_paths(staged)
        self.text_input.setPlaceholderText("Add a caption..." if staged else "Message...")
        self._update_send_button()
        if near_bottom:
            self.scroll_manager.begin(("bottom",), ms=300)

    def _send_staged_images(self, target_id: str, caption: str):
        paths = self._staged_images.pop(target_id, [])
        reply = self.reply_target if caption else None
        self.text_input.clear()
        self._refresh_attachment_strip()
        images = [p for p in paths if os.path.isfile(p) and is_image_file(p)]
        files = [p for p in paths if os.path.isfile(p) and not is_image_file(p)]
        folders = [p for p in paths if os.path.isdir(p)]
        kind = classify_target(target_id)
        if images:
            self._send_images_now(target_id, images, caption, reply)
        for path in files:
            self._send_non_image_file(kind, path, target_id=target_id)
        for folder in folders:
            self._send_folder_to_active(folder, target_id=target_id)
        if caption and not images:
            self._deliver_text(target_id, caption, reply)
            if reply is not None and self.reply_target is reply:
                self._cancel_reply()

    def _send_images_now(self, target_id: str, paths, caption: str = "", reply=None, image_reply=None):
        kind = classify_target(target_id)
        is_incog = (kind == "incognito")
        private = (kind == "private" or is_incog)
        dest_peer = self._incognito_peer_for_target(target_id) if is_incog else target_id
        incog_id = self._incognito_session_id(target_id) if is_incog else ""
        if is_incog and not dest_peer:
            return
        items = []
        for path in paths:
            if not os.path.isfile(path):
                continue
            try:
                from core import vault_media as vault_media
                size = vault_media.logical_size(path)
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
                    if incog_id:
                        kwargs["incognito_id"] = incog_id
                    ok = self.net.send_file(dest_peer, path, **kwargs)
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
            self.text_input.setPlainText(text)

    def _on_attach_clicked(self):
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
        self.btn_attach.setIcon(QIcon())
        self.btn_attach.setText("")
        if on:
            self._set_button_icon(self.btn_attach, "send_document", "📄")
        else:
            self._set_button_icon(self.btn_attach, "send_file", "📎")
        if on:
            self._folder_mode_timer.start(FOLDER_MODE_SECONDS * 1000)
            self._install_folder_mode_filter(True)
        else:
            self._folder_mode_timer.stop()
            self._install_folder_mode_filter(False)

    def _install_folder_mode_filter(self, enable: bool):
        app = QApplication.instance()
        if app is None:
            return
        flt = getattr(self, "_folder_mode_filter", None)
        if enable:
            if flt is None:
                flt = _FolderModeOutsideFilter(self)
                self._folder_mode_filter = flt
            app.removeEventFilter(flt)
            app.installEventFilter(flt)
        elif flt is not None:
            app.removeEventFilter(flt)

    def _open_folder_dialog(self):
        self._set_folder_mode(False)
        target_id = self.active_peer_id
        if not target_id:
            QMessageBox.information(self, "Info", "Select a contact before sending a folder.")
            return
        folder = QFileDialog.getExistingDirectory(self, "Select a folder to send", "")
        if not folder:
            return
        if self._staged_images.get(target_id):
            self._stage_images([folder], target_id=target_id)
        else:
            self._send_folder_to_active(folder, target_id=target_id)

    def _open_file_dialog(self):
        self._set_folder_mode(False)
        target_id = self.active_peer_id
        if not target_id:
            QMessageBox.information(self, "Info", "Select a contact before sending a file.")
            return
        filepaths, _ = QFileDialog.getOpenFileNames(
            self, "Select file(s) to send", "",
            "All Files (*);;Images (*.png *.jpg *.jpeg *.webp *.gif *.bmp)"
        )
        if not filepaths:
            return
        if len(filepaths) == 1 and not self._staged_images.get(target_id):
            self._send_file_to_active(filepaths[0], target_id=target_id)
        else:
            self._stage_images(filepaths, target_id=target_id)

    def _send_file_to_active(self, filepath: str, target_id: str = None):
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
                    _log_handled("[ATTACHMENTS] _send_non_image_file | Could not remove rejected recording")

        target_id = target_id or self.active_peer_id
        if not is_voicenote and configreader.get_block_executable_files():
            from networking.sanitize import is_executable_file
            if is_executable_file(filepath):
                from core import security_events
                security_events.emit("TRANSFER", "blocked_executable_attach", f"Blocked {os.path.basename(filepath)}", "WARN")
                QMessageBox.warning(
                    self, "Executable blocked",
                    f"{os.path.basename(filepath)} is blocked by Advanced Settings (Block executable files).",
                )
                return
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
        is_incog = (kind == "incognito")
        private = (kind == "private" or is_incog)
        dest_peer = self._incognito_peer_for_target(target_id) if is_incog else target_id
        incog_id = self._incognito_session_id(target_id) if is_incog else ""
        if is_incog and not dest_peer:
            _cleanup_rejected_voice()
            return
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

            def worker(tid=target_id, peer=dest_peer, path=filepath, xid=transfer_id, iid=incog_id):
                ok = False
                try:
                    kwargs = {"transfer_id": xid, "is_voicenote": is_voicenote}
                    if wire_reply is not None:
                        kwargs["reply_to"] = wire_reply
                    if iid:
                        kwargs["incognito_id"] = iid
                    ok = self.net.send_file(peer, path, **kwargs)
                except Exception as exc:
                    userdata.log(f"[WARN] send_file worker failed: {type(exc).__name__}: {exc}")
                self.signals.file_send_done.emit(tid, path, ok, xid)

            threading.Thread(target=worker, daemon=True).start()

    def _send_folder_to_active(self, folder: str, target_id: str = None):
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
        is_incog = (kind == "incognito")
        private = (kind == "private" or is_incog)
        dest_peer = self._incognito_peer_for_target(target_id) if is_incog else target_id
        incog_id = self._incognito_session_id(target_id) if is_incog else ""
        if is_incog and not dest_peer:
            return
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
            def worker(tid=target_id, peer=dest_peer, path=folder, xid=transfer_id, iid=incog_id):
                ok = False
                try:
                    ok = self.net.send_folder(peer, path, transfer_id=xid, incognito_id=iid)
                except Exception as exc:
                    userdata.log(f"[WARN] send_folder worker failed: {type(exc).__name__}: {exc}")
                self.signals.file_send_done.emit(tid, path, ok, xid)

            threading.Thread(target=worker, daemon=True).start()
