import os
import threading
import time

from PySide6.QtWidgets import QFileDialog, QMessageBox
from PySide6.QtCore import QObject, QTimer

from data.handled_log import log_handled as _log_handled

from config import reader as configreader
from data import userdata as userdata
from networking.ft_helpers import AUTO_RESUME_COOLDOWN
from networking.sanitize import safe_filename

from ..helpers import classify_target, format_size, is_image_file, is_voice_path
from ..album import can_collapse_with, is_collapsible_image
from ..bubble import REQUEST_COOLDOWN
from ..constants import ACCEPT_STALL_SECONDS, MULTI_TARGET_KINDS
from ..thumbnails import make_image_preview

MAX_RESENDS_PER_FILE = 5


def _single_shot(owner, ms: int, fn):
    if isinstance(owner, QObject):
        try:
            QTimer.singleShot(ms, owner, fn)
            return
        except TypeError:
            _log_handled("[TRANSFERS] _single_shot | Using fallback timer overload", "DEBUG")
    QTimer.singleShot(ms, fn)


class FileTransferMixin:

    def _handle_file_offer(self, sender_id, packet):
        tid = packet.get("transfer_id")
        if not tid or tid in self._file_transfers:
            return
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

        incog_id = packet.get("incognito_id") or ""
        group_id = packet.get("group_id")
        if incog_id:
            sess = getattr(self, "_incognito_session", None)
            if not sess or sess.get("state") != "active" or sess.get("session_id") != incog_id or sess.get("peer_id") != sender_id:
                return
            target_id, force_sender = sess["target_id"], sender_id
            notif_name = "Incognito chat"
        elif packet.get("is_group"):
            if group_id not in self.active_groups:
                return
            target_id, force_sender = group_id, sender_id
            notif_name = f"{sender_name} in {self.active_groups[group_id].get('name', 'Group')}"
        else:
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
        self._file_transfers[tid] = {"target_id": target_id, "track_status": False}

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

    def _refresh_file_bubble(self, tid: str, updated_msg: dict = None):
        bubble = self.bubble_by_msg_id.get(tid)
        if bubble is None:
            return
        if updated_msg is None:
            rec = self._file_transfers.get(tid)
            target_id = rec["target_id"] if rec is not None else getattr(self, "active_peer_id", None)
            if target_id:
                updated_msg = self.history.find_message(target_id, tid, newest_first=True)
        if isinstance(updated_msg, dict):
            if (isinstance(getattr(bubble, "msg", None), dict)
                    and bubble.msg is not updated_msg
                    and bubble.msg.get("msg_id") == tid):
                bubble.msg.clear()
                bubble.msg.update(updated_msg)
            if getattr(bubble, "album_msgs", None):
                for item in bubble.album_msgs:
                    if isinstance(item, dict) and item is not updated_msg and item.get("msg_id") == tid:
                        item.clear()
                        item.update(updated_msg)
        try:
            bubble.refresh_file_state()
        except RuntimeError:
            _log_handled("[TRANSFERS] _refresh_file_bubble | Could not refresh file state")

    def _answer_offer(self, msg: dict, action: str):
        tid = msg.get("transfer_id")
        save_path = None
        is_folder = bool(msg.get("is_folder"))
        if action == "save_as" and is_folder:
            parent = QFileDialog.getExistingDirectory(self, "Choose where to save the folder", userdata.DOWNLOAD_DIR)
            if not parent:
                return
            save_path = os.path.join(parent, safe_filename(msg.get("file_name"), "folder"))
        elif action == "save_as":
            default_save = os.path.join(userdata.DOWNLOAD_DIR, safe_filename(msg.get("file_name"), "file"))
            save_path, _ = QFileDialog.getSaveFileName(self, "Save file as", default_save)
            if not save_path:
                return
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
            self._file_transfers.pop(tid, None)
            self.net.reject_file_offer(sender_id, tid)
        else:
            claim_unique = save_path is None
            if save_path is None:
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
        self._refresh_file_bubble(tid, live)

    def _request_file_again(self, msg: dict):
        tid = msg.get("transfer_id")
        sender_id = msg.get("offer_sender_id")
        if not tid or not sender_id:
            return
        if self.active_peer_id != sender_id:
            QMessageBox.information(self, "Request", "Open the private chat with the sender to request this file again.")
            return
        live = self.history.find_message(sender_id, tid, newest_first=True) or msg
        if live.get("file_state") not in ("rejected", "expired", "cancelled"):
            return
        if not self.net.request_file(sender_id, tid):
            QMessageBox.information(self, "Request", "The sender is offline or unreachable, so the request was not sent.")
            return
        self.history.update_message(sender_id, live, {"file_requested_at": time.time()})
        self._refresh_file_bubble(tid, live)
        _single_shot(self, int(REQUEST_COOLDOWN * 1000) + 500, lambda t=tid: self._refresh_file_bubble(t))

    def _handle_file_request(self, peer_id: str, tid: str):
        live = self.history.find_message(peer_id, tid, newest_first=True)
        name_ = self._peer_name(peer_id)
        if live is None or live.get("type") not in ("file", "image") or not live.get("is_me"):
            userdata.log(f"[INFO] file_request from {name_} for transfer {tid}: the send bubble was not found "
                         "in the chat with that peer, ignored.")
            return
        state = live.get("file_state")
        if state not in ("rejected", "expired", "failed", "cancelled"):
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
        rec = self._file_transfers.get(tid)
        if rec is None:
            return
        target_id = rec["target_id"]
        live = self.history.find_message(target_id, tid, newest_first=True)
        if live is None:
            self._file_transfers.pop(tid, None)
            return
        if live.get("file_state") != "offered":
            return
        self.history.update_message(target_id, live, {"file_state": "expired"}, persist=False)
        self._file_transfers.pop(tid, None)
        self.history.save(target_id)
        self._refresh_file_bubble(tid, live)

    def _fail_if_stalled(self, tid: str):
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
        self._refresh_file_bubble(tid, live)

    def _lookup_transfer_history_status(self, peer_id: str, transfer_id: str):
        if not peer_id or not transfer_id:
            return None
        targets = [peer_id]
        store = getattr(self, "_group_store", None)
        if store is not None:
            try:
                snap = store.snapshot()
                for gid, members in snap.items():
                    if peer_id in (members or ()):
                        targets.append(gid)
            except Exception as exc:
                userdata.log_ignored("_lookup_transfer_history_status", exc)

        for target_id in targets:
            msg = self.history.find_message(target_id, transfer_id, newest_first=True)
            if msg is None and hasattr(self.history, "load_window_around_message"):
                try:
                    found, _is_jw, win = self.history.load_window_around_message(
                        target_id, transfer_id, before=0, after=0,
                    )
                    if found and win:
                        msg = next((m for m in win if m.get("msg_id") == transfer_id), None)
                except Exception:
                    msg = None
            if msg is None or "file_state" not in msg:
                continue
            fs = msg.get("file_state")
            if fs == "cancelled":
                return {"state": "cancelled", "by_self": msg.get("file_cancelled_by") == "me"}
            if fs == "paused":
                return {"state": "paused", "by_self": msg.get("file_paused_by") == "me"}
            if fs == "done":
                return {"state": "done", "by_self": False}
            if fs in ("waiting", "transferring", "reconnecting"):
                return {"state": "active", "by_self": False}
            if fs in ("rejected", "expired"):
                return {"state": "rejected", "by_self": False}
            return {"state": "failed", "by_self": False}
        return None

    def _peer_ids_for_transfer(self, target_id: str, msg: dict, tid: str) -> list:
        kind = classify_target(target_id)
        is_me = bool(msg.get("is_me"))
        if kind == "incognito":
            pid = self._incognito_peer_for_target(target_id) if hasattr(self, "_incognito_peer_for_target") else None
            return [pid] if pid else []
        if not is_me:
            sid = msg.get("offer_sender_id") or (target_id if kind == "private" else "")
            return [sid] if sid else []
        if kind == "private":
            return [target_id]
        saved = self.net.find_resumable_sends(tid) if hasattr(self.net, "find_resumable_sends") else []
        pids = [e.get("peer_id") for e in saved if e.get("peer_id")]
        if pids:
            return list(dict.fromkeys(pids))
        if kind == "group":
            info = self.active_groups.get(target_id) or {}
            return [m for m in (info.get("members") or ()) if m and m != self.net.my_id]
        return []

    def _pause_transfer(self, msg: dict):
        tid = msg.get("transfer_id")
        target_id = self.active_peer_id
        if not tid or not target_id or getattr(self, "net", None) is None:
            return
        live = self.history.find_message(target_id, tid, newest_first=True) or msg
        if live.get("file_state") not in ("waiting", "transferring", "reconnecting"):
            return
        is_me = bool(live.get("is_me"))
        if is_me and live.get("file_state") == "waiting" and int(live.get("file_done") or 0) == 0:
            return
        direction = "send" if is_me else "receive"
        peer_ids = self._peer_ids_for_transfer(target_id, live, tid)
        self.net.pause_transfer(tid, peer_ids, direction)
        self._file_transfers.pop(tid, None)
        changes = {"file_state": "paused", "file_paused_by": "me"}
        self.history.update_message(target_id, live, changes, persist=False)
        self.history.save(target_id)
        self._refresh_file_bubble(tid, live)

    def _cancel_transfer(self, msg: dict):
        tid = msg.get("transfer_id")
        target_id = self.active_peer_id
        if not tid or not target_id or getattr(self, "net", None) is None:
            return
        live = self.history.find_message(target_id, tid, newest_first=True) or msg
        if live.get("file_state") not in ("waiting", "transferring", "reconnecting", "paused", "failed"):
            return
        is_me = bool(live.get("is_me"))
        direction = "send" if is_me else "receive"
        peer_ids = self._peer_ids_for_transfer(target_id, live, tid)
        self.net.cancel_transfer(tid, peer_ids, direction)
        self._file_transfers.pop(tid, None)
        changes = {"file_state": "cancelled", "file_cancelled_by": "me", "file_done": 0}
        if is_me and live.get("status") == "pending":
            changes["status"] = "failed"
        self.history.update_message(target_id, live, changes, remove=("file_paused_by",), persist=False)
        self.history.save(target_id)
        if is_me and tid in self.status_labels:
            self.status_labels[tid].set_status("failed")
        self._refresh_file_bubble(tid, live)

    def _apply_status_reply_in_worker(self, peer_id: str, tid: str, direction: str, reply: dict) -> bool:
        if not isinstance(reply, dict):
            return False
        st = reply.get("state")
        by_peer = bool(reply.get("by_peer"))
        if st == "cancelled":
            self.net.apply_remote_cancel(peer_id, tid)
            return True
        if st == "paused" and by_peer:
            self.net.apply_remote_pause(peer_id, tid)
            return True
        if st == "done" and direction == "send":
            self.net.files._resume_store.remove("send", tid, peer_id)
            self.signals.file_progress.emit({
                "transfer_id": tid, "direction": "send", "state": "done",
                "peer_id": peer_id, "done": None,
            })
            return True
        return False

    def _resume_transfer(self, msg: dict):
        tid = msg.get("transfer_id")
        target_id = self.active_peer_id
        if not tid or not target_id or getattr(self, "net", None) is None:
            return
        if tid in self._file_transfers or (hasattr(self.net, "is_transfer_active") and self.net.is_transfer_active(tid)):
            return
        live = self.history.find_message(target_id, tid, newest_first=True) or msg
        cur_state = live.get("file_state")
        if cur_state not in ("failed", "paused"):
            return
        if cur_state == "paused" and live.get("file_paused_by") == "peer":
            return

        is_me = bool(live.get("is_me"))
        kind = classify_target(target_id)

        if not is_me:
            incog_peer = self._incognito_peer_for_target(target_id) if kind == "incognito" else None
            sender_id = live.get("offer_sender_id") or incog_peer or (target_id if kind == "private" else "")
            if not sender_id:
                QMessageBox.information(self, "Resume", "Cannot identify the sender for this transfer.")
                return
            has_state = hasattr(self.net, "has_resume_state") and self.net.has_resume_state("receive", tid, sender_id)
            if has_state:
                self._file_transfers[tid] = {"target_id": target_id, "track_status": False}
                self.history.update_message(
                    target_id, live, {"file_state": "waiting"}, remove=("file_paused_by",), persist=False,
                )
                self.history.save(target_id)
                self._refresh_file_bubble(tid, live)
                _single_shot(self, ACCEPT_STALL_SECONDS * 1000, lambda t=tid: self._fail_if_stalled(t))

                def recv_resume_worker(sid=sender_id, xid=tid, t_id=target_id):
                    reply = self.net.query_transfer_status(sid, xid, timeout=2.5)
                    if self._apply_status_reply_in_worker(sid, xid, "receive", reply):
                        return
                    if not self.net.resume_receive(sid, xid, trigger="manual"):
                        self.signals.file_progress.emit({
                            "transfer_id": xid, "direction": "receive", "state": "failed",
                            "peer_id": sid, "done": None,
                        })

                threading.Thread(target=recv_resume_worker, daemon=True).start()
                return
            if kind == "private" and self.net.request_file(sender_id, tid):
                self.history.update_message(target_id, live, {"file_requested_at": time.time()})
                self._refresh_file_bubble(tid, live)
                QMessageBox.information(
                    self, "Resume",
                    "No partial file was found locally, so a request was sent to the sender to resend it.",
                )
            else:
                QMessageBox.information(
                    self, "Resume",
                    "No partial data is available to resume this transfer, or the sender is offline.",
                )
            return

        path = live.get("content") or ""
        is_folder = bool(live.get("is_folder"))
        exists = os.path.isdir(path) if is_folder else os.path.isfile(path)
        if not exists:
            QMessageBox.warning(
                self, "Resume",
                f"The original {'folder' if is_folder else 'file'} no longer exists at:\n{path}",
            )
            return
        size = int(live.get("file_size") or 0)
        if not is_folder:
            try:
                size = os.path.getsize(path)
            except OSError:
                _log_handled("[TRANSFERS] _resume_transfer | Could not read file size")
        is_voice = bool(live.get("is_voice"))
        preview = make_image_preview(path) if (live.get("type") == "image" and not is_folder) else ""
        is_incog = (kind == "incognito")
        private = (kind == "private" or is_incog)
        real_peer = self._incognito_peer_for_target(target_id) if is_incog else target_id
        incog_id = self._incognito_session_id(target_id) if is_incog else ""
        if is_incog and not real_peer:
            return
        self._file_transfers[tid] = {"target_id": target_id, "track_status": private}
        changes = {"file_state": "waiting"}
        if private and live.get("status") == "failed":
            changes["status"] = "pending"
        self.history.update_message(target_id, live, changes, remove=("file_paused_by",), persist=False)
        self.history.save(target_id)
        self._refresh_file_bubble(tid, live)
        if private and tid in self.status_labels:
            self.status_labels[tid].set_status("pending")

        fallback_info = {
            "filepath": path,
            "size": size,
            "is_folder": is_folder,
            "is_voicenote": is_voice,
            "is_group": (kind == "group"),
            "group_id": target_id if kind == "group" else "",
            "incognito_id": incog_id,
            "image_preview": preview,
        }

        if private:
            def worker(t_id=target_id, pid=real_peer, xid=tid, fpath=path, fb=fallback_info):
                ok = False
                try:
                    reply = self.net.query_transfer_status(pid, xid, timeout=2.5)
                    if self._apply_status_reply_in_worker(pid, xid, "send", reply):
                        return
                    ok = self.net.resume_send(pid, xid, trigger="manual", fallback_info=fb)
                except Exception as exc:
                    userdata.log(f"[WARN] manual resume_send failed: {type(exc).__name__}: {exc}")
                self.signals.file_send_done.emit(t_id, fpath, ok, xid)

            threading.Thread(target=worker, daemon=True).start()
            return

        saved_sends = self.net.find_resumable_sends(tid) if hasattr(self.net, "find_resumable_sends") else []
        if saved_sends:
            def group_worker(entries=saved_sends, xid=tid, t_id=target_id, fpath=path, fb=fallback_info):
                any_ok = False
                for entry in entries:
                    pid = entry.get("peer_id")
                    if not pid:
                        continue
                    try:
                        reply = self.net.query_transfer_status(pid, xid, timeout=2.5)
                        if isinstance(reply, dict) and reply.get("state") in ("cancelled", "done"):
                            if reply.get("state") == "cancelled":
                                self.net.files._resume_store.remove("send", xid, pid)
                            else:
                                any_ok = True
                                self.net.files._resume_store.remove("send", xid, pid)
                            continue
                        if isinstance(reply, dict) and reply.get("state") == "paused" and reply.get("by_peer"):
                            self.net.files._resume_store.set_paused("send", xid, pid, True, paused_by="peer")
                            continue
                        if self.net.resume_send(pid, xid, trigger="manual", fallback_info=fb):
                            any_ok = True
                    except Exception as exc:
                        userdata.log(f"[WARN] manual group resume_send failed: {type(exc).__name__}: {exc}")
                self.signals.file_send_done.emit(t_id, fpath, any_ok, xid)

            threading.Thread(target=group_worker, daemon=True).start()
        elif kind == "group":
            members = self._members_for(kind, target_id)
            if is_folder:
                self.net.send_group_folder(target_id, members, path, transfer_id=tid)
            else:
                self.net.send_group_file(target_id, members, path, transfer_id=tid,
                                         is_voicenote=is_voice, image_preview=preview)
        elif kind in MULTI_TARGET_KINDS:
            members = self._members_for(kind, target_id)
            if is_folder:
                self.net.send_broadcast_folder(members, path, transfer_id=tid)
            else:
                self.net.send_broadcast_file(members, path, transfer_id=tid,
                                             is_voicenote=is_voice, image_preview=preview)

    def _schedule_auto_resume_for_peer(self, peer_id: str):
        if not peer_id or getattr(self, "net", None) is None:
            return
        if not hasattr(self.net, "list_resumable_for_peer") or not self.net.list_resumable_for_peer(peer_id):
            return
        timers = self.__dict__.setdefault("_auto_resume_timers", {})
        old = timers.pop(peer_id, None)
        if old is not None:
            try:
                old.stop()
                old.deleteLater()
            except RuntimeError:
                _log_handled("[TRANSFERS] _schedule_auto_resume_for_peer | Could not stop resume timer")
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda pid=peer_id, t=timer: self._run_auto_resume_for_peer(pid, t))
        timers[peer_id] = timer
        timer.start(1500)

    def _run_auto_resume_for_peer(self, peer_id: str, timer=None):
        timers = self.__dict__.get("_auto_resume_timers", {})
        if timer is not None and timers.get(peer_id) is timer:
            timers.pop(peer_id, None)
        if getattr(self, "_shutdown_done", False) or getattr(self, "net", None) is None:
            return
        peer_info = self.net.get_peers().get(peer_id) or {}
        if peer_info.get("status") != "online":
            return
        entries = self.net.list_resumable_for_peer(peer_id, include_paused=False)
        if not entries:
            return

        now = time.monotonic()
        last_map = self.__dict__.setdefault("_auto_resume_last", {})
        do_auto_resume = configreader.auto_resume_long_enabled()
        to_check = []
        for entry in entries:
            tid = entry.get("transfer_id")
            direction = entry.get("direction")
            if not tid or direction not in ("receive", "send"):
                continue
            if tid in self._file_transfers or self.net.is_transfer_active(tid):
                continue
            if entry.get("incognito_id"):
                continue
            target_id = entry.get("group_id") if entry.get("is_group") else peer_id
            if not target_id:
                continue
            if entry.get("is_group") and target_id not in self.active_groups:
                continue
            self.history.load(target_id)
            local_msg = self.history.find_message(target_id, tid, newest_first=True)
            if local_msg is not None:
                local_st = local_msg.get("file_state")
                if local_st in ("cancelled", "paused", "done"):
                    if local_st == "cancelled":
                        self.net.files._resume_store.remove(
                            direction, tid, peer_id,
                            cleanup_files=(direction == "receive"),
                            remove_folder_root=(direction == "receive"),
                        )
                    elif local_st == "paused":
                        self.net.files._resume_store.set_paused(
                            direction, tid, peer_id, True,
                            paused_by=local_msg.get("file_paused_by") or "me",
                        )
                    elif local_st == "done":
                        self.net.files._resume_store.remove(direction, tid, peer_id)
                    continue

            cd_key = (direction, tid, peer_id)
            if now - last_map.get(cd_key, 0.0) < AUTO_RESUME_COOLDOWN:
                continue
            last_map[cd_key] = now
            to_check.append((entry, target_id))

        if not to_check:
            return

        def sync_and_resume_worker(items=to_check, pid=peer_id, allow_resume=do_auto_resume):
            for entry, _target_id in items:
                tid = entry.get("transfer_id")
                direction = entry.get("direction")
                try:
                    reply = self.net.query_transfer_status(pid, tid, timeout=3.0)
                    if self._apply_status_reply_in_worker(pid, tid, direction, reply):
                        continue
                    if not allow_resume:
                        continue
                    if direction == "receive":
                        self.net.resume_receive(pid, tid, trigger="long")
                    else:
                        self.net.resume_send(pid, tid, trigger="long")
                except Exception as exc:
                    userdata.log(f"[WARN] peer transfer sync/auto-resume failed: {type(exc).__name__}: {exc}")

        threading.Thread(target=sync_and_resume_worker, daemon=True).start()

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
        tid = event["transfer_id"]
        name = event.get("name") or "file"
        is_folder = bool(event.get("is_folder"))
        is_image = not is_folder and is_image_file(name)
        sender_id = event.get("peer_id") or ""
        sender_name = self._peer_name(sender_id)
        incog_id = event.get("incognito_id") or ""
        if incog_id:
            sess = getattr(self, "_incognito_session", None)
            if not sess or sess.get("state") != "active" or sess.get("session_id") != incog_id or sess.get("peer_id") != sender_id:
                return None
            target_id = sess["target_id"]
            force_sender = sender_id
        elif event.get("is_group"):
            target_id = event.get("group_id")
            if target_id not in self.active_groups:
                return None
            force_sender = sender_id
        else:
            target_id = sender_id
            force_sender = None
        self.history.load(target_id)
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
                   "offer_sender_id": sender_id,
                   "is_folder": is_folder, **({"is_voice": True} if is_voice else {}),
                   **({"image_preview": event.get("image_preview", "")} if is_image else {})},
        )
        self._file_transfers[tid] = {"target_id": target_id, "track_status": False, "auto_accepted": True}
        return self._file_transfers[tid]

    def _find_transfer_target(self, tid: str, event: dict):
        candidates = []
        if event.get("incognito_id"):
            candidates.append(f"INCOGNITO-{event['incognito_id']}")
        if event.get("is_group") and event.get("group_id"):
            candidates.append(event["group_id"])
        peer_id = event.get("peer_id")
        if peer_id and peer_id not in candidates:
            candidates.append(peer_id)
        sess = getattr(self, "_incognito_session", None)
        if sess and sess.get("target_id") and sess["target_id"] not in candidates:
            candidates.append(sess["target_id"])
        if peer_id:
            for gid, info in list(self.active_groups.items()):
                if gid not in candidates and peer_id in (info.get("members") or ()):
                    candidates.append(gid)
        for cand in candidates:
            self.history.load(cand)
            if self.history.find_message(cand, tid, newest_first=True) is not None:
                return cand
        return None

    def _handle_file_progress(self, event: dict):
        tid, state = event.get("transfer_id"), event.get("state")
        if not tid or not state:
            return
        finished = state in ("done", "rejected", "failed", "paused", "cancelled")
        if finished:
            batch = self._caption_batches.pop(tid, None)
            if batch is not None:
                self._caption_batch_step(batch, tid, state == "done")
        receiving = event.get("direction") == "receive"
        rec = self._file_transfers.get(tid)
        if rec is None:
            if state in ("paused", "cancelled") or not receiving:
                target_id = self._find_transfer_target(tid, event)
                if not target_id:
                    return
                msg_probe = self.history.find_message(target_id, tid, newest_first=True)
                track_st = bool(msg_probe and msg_probe.get("is_me") and classify_target(target_id) in ("private", "incognito"))
                rec = {"target_id": target_id, "track_status": track_st}
                if not finished:
                    self._file_transfers[tid] = rec
            else:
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

        changes = {"file_state": state}
        if event.get("done") is not None:
            changes["file_done"] = int(event["done"])
        elif state == "done" and msg.get("file_size"):
            changes["file_done"] = int(msg["file_size"])
        elif state == "cancelled":
            changes["file_done"] = 0

        remove_keys = []
        if state == "paused":
            changes["file_paused_by"] = event.get("paused_by") or msg.get("file_paused_by") or "me"
        else:
            if "file_paused_by" in msg:
                remove_keys.append("file_paused_by")
        if state == "cancelled":
            changes["file_cancelled_by"] = event.get("cancelled_by") or msg.get("file_cancelled_by") or "me"
        if state in ("waiting", "transferring", "reconnecting") and msg.get("is_me") and msg.get("status") == "failed":
            changes["status"] = "pending"
            if tid in self.status_labels:
                self.status_labels[tid].set_status("pending")
        if event.get("total"):
            changes["file_size"] = int(event["total"])
        if path:
            changes["content"] = path
        if state == "done":
            remove_keys.append("image_preview")

        self.history.update_message(target_id, msg, changes, remove=tuple(remove_keys), persist=False)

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
            if rec["track_status"] and state in ("done", "rejected", "failed", "cancelled"):
                self._handle_message_status_changed(tid, "delivered" if state == "done" else "failed")
            else:
                self.history.save(target_id)
        elif receiving and state == "waiting":
            _single_shot(self, ACCEPT_STALL_SECONDS * 1000, lambda t=tid: self._fail_if_stalled(t))

        self._refresh_file_bubble(tid, msg)
        if state == "done" and target_id == self.active_peer_id and is_collapsible_image(msg) \
                and hasattr(self, "_render_chat_history"):
            msgs = self.history.cached_messages(target_id)
            pos = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i].get("msg_id") == tid), None)
            if pos is not None:
                adj_prev = pos > 0 and can_collapse_with(msgs[pos - 1], msg)
                adj_next = pos + 1 < len(msgs) and can_collapse_with(msg, msgs[pos + 1])
                if adj_prev or adj_next:
                    self._render_chat_history(target_id, keep_loaded=True)

    def _handle_file_send_done(self, target_id: str, _filepath: str, ok: bool, transfer_id: str):
        if transfer_id not in self._file_transfers:
            return
        msg = self.history.find_message(target_id, transfer_id, newest_first=True) or {}
        self._handle_file_progress({
            "transfer_id": transfer_id, "direction": "send",
            "state": "done" if ok else "failed",
            "done": msg.get("file_size", 0) if ok else msg.get("file_done", 0),
            "total": msg.get("file_size", 0),
        })
