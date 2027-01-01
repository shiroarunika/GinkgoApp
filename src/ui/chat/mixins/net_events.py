import os
import time

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtWidgets import QMessageBox

from config import reader as configreader
from utils import notif_helper as notif_helper

from networking.sanitize import MAX_GROUP_MEMBERS, MAX_TEXT_LEN
from data.fixed_groups import sanitize_group_settings

from .. import peer_prefs
from ..constants import MULTI_TARGET_KINDS
from ..dialogs import ChoiceDialog
from ..helpers import classify_target, is_image_file, safe_message_box
from ..security_dialog import IdChangedDialog, SecurityDialog
from ui.components.verify_key_dialog import VerifyKeyDialog
from .sidebar import _groups_guard
from data import userdata as userdata


class NetEventsMixin:

    def _connect_signals(self):
        s = self.signals
        s.peer_found.connect(self._handle_peer_found)
        s.peer_left.connect(self._handle_peer_left)
        s.message_received.connect(self._handle_message_received)
        s.call_event.connect(self._handle_call_event)
        s.incognito_event.connect(self._handle_incognito_event)
        s.file_received.connect(self._handle_file_received)
        s.pp_received.connect(self._handle_pp_received)
        s.message_status_changed.connect(self._handle_message_status_changed)
        s.file_offer_received.connect(self._handle_file_offer)
        s.group_invite_received.connect(self._handle_group_invite)
        s.group_message_received.connect(self._handle_group_message)
        s.group_file_received.connect(self._handle_group_file)
        s.group_leave_received.connect(self._handle_group_leave)
        s.group_kick_received.connect(self._handle_group_kick)
        s.group_poll_received.connect(self._handle_group_poll)
        s.reaction_received.connect(self._handle_reaction)
        s.group_invite_request_received.connect(self._handle_group_invite_request)
        s.group_presence_changed.connect(self._handle_group_presence)
        s.group_members_received.connect(self._handle_group_members)
        s.network_lost.connect(self._handle_network_lost)
        s.startup_warning.connect(self._handle_startup_warning)
        s.data_warning.connect(self._handle_data_warning)
        s.typing_changed.connect(self._handle_typing)
        s.group_check_done.connect(self._handle_group_check_done)
        s.security_event.connect(self._handle_security_event)
        s.secrecy_verify_done.connect(self._on_secrecy_verify_done)
        s.file_send_done.connect(self._handle_file_send_done)
        s.caption_ready.connect(self._on_caption_ready)
        s.file_progress.connect(self._handle_file_progress)
        s.file_request_received.connect(self._handle_file_request)
        s.toast_clicked.connect(self._handle_toast_clicked)
        s.custom_sound_requested.connect(self._play_custom_notification_sound, Qt.ConnectionType.QueuedConnection)
        notif_helper.set_click_handler(s.toast_clicked.emit)
        self._start_notification_sound_player()

    def _start_notification_sound_player(self):
        notif_helper.set_sound_backend(self.signals.custom_sound_requested.emit)

    def _play_custom_notification_sound(self, path: str):
        try:
            from ui.sound_player import ensure_player
            player = ensure_player()
            if player is not None:
                player.request(path)
        except Exception as e:                                   # noqa: BLE001
            userdata.log(f"[WARN] The custom notification sound player is unavailable: {e}")

    def _on_peer_found_threadsafe(self, peer_id, info):
        self.signals.peer_found.emit(peer_id, info)

    def _on_peer_left_threadsafe(self, peer_id):
        self.signals.peer_left.emit(peer_id)

    def _on_peer_status_changed_threadsafe(self, peer_id, status):
        self.signals.peer_found.emit(peer_id, {"status": status})

    def _on_message_threadsafe(self, sender_id, text, msg_id=None, reply_to=None, urgent=False):
        self.signals.message_received.emit(sender_id, text, msg_id or "", reply_to, bool(urgent))

    def _on_file_received_threadsafe(self, sender_id, filepath):
        self.signals.file_received.emit(sender_id, filepath)

    def _on_pp_received_threadsafe(self, sender_id, filepath):
        self.signals.pp_received.emit(sender_id, filepath)

    def _on_message_status_threadsafe(self, msg_id, status):
        self.signals.message_status_changed.emit(msg_id, status)

    def _on_file_offer_threadsafe(self, sender_id, packet):
        self.signals.file_offer_received.emit(sender_id, packet)

    def _on_group_invite_threadsafe(self, packet):
        self.signals.group_invite_received.emit(packet)

    def _on_group_message_threadsafe(self, packet):
        self.signals.group_message_received.emit(packet)

    def _on_group_file_threadsafe(self, sender_id, group_id, filepath):
        self.signals.group_file_received.emit(sender_id, group_id, filepath)

    def _on_group_leave_threadsafe(self, packet):
        self.signals.group_leave_received.emit(packet)

    def _on_group_kick_threadsafe(self, packet):
        self.signals.group_kick_received.emit(packet)

    def _on_group_invite_request_threadsafe(self, packet):
        self.signals.group_invite_request_received.emit(packet)

    def _on_group_presence_threadsafe(self, packet):
        self.signals.group_presence_changed.emit(packet)

    def _on_group_members_threadsafe(self, packet):
        self.signals.group_members_received.emit(packet)

    def _on_network_lost_threadsafe(self):
        self.signals.network_lost.emit()

    def _on_file_progress_threadsafe(self, event):
        self.signals.file_progress.emit(event)

    def _on_file_request_threadsafe(self, event):
        self.signals.file_request_received.emit(str(event.get("id") or ""), str(event.get("transfer_id") or ""))

    def _on_security_event_threadsafe(self, kind, peer_id, username):
        self.signals.security_event.emit(kind, peer_id, username)

    def _peer_name(self, peer_id: str) -> str:
        return self.net.get_peers().get(peer_id, {}).get("username", peer_id)

    def _handle_peer_found(self, peer_id, info):
        self._refresh_poll_availability(peer_id)
        self._refresh_peer_list(immediate=True)
        self._update_private_header_status(peer_id)
        if self.active_peer_id == peer_id:
            self.chat_header_avatar.setPixmap(self.profile.get_pixmap(peer_id))
        if getattr(self, "_incognito_select_mode", False) and hasattr(self, "_sync_incognito_select_bar"):
            self._sync_incognito_select_bar()
        status = (info or {}).get("status") if isinstance(info, dict) else None
        if status is None:
            status = (self.net.get_peers().get(peer_id) or {}).get("status")
        if status == "online":
            self._cancel_inactive_chat_clear(peer_id)
            if hasattr(self, "_schedule_auto_resume_for_peer"):
                self._schedule_auto_resume_for_peer(peer_id)
        if hasattr(self, "_sync_creator_joined_message"):
            with _groups_guard(self):
                joined_gids = [
                    gid for gid, ginfo in self.active_groups.items()
                    if self._is_group_creator(ginfo) and peer_id in (ginfo.get("members") or ())
                ]
            for gid in joined_gids:
                self._sync_creator_joined_message(gid)

    def _cancel_inactive_chat_clear(self, peer_id: str):
        timers = getattr(self, "_inactive_clear_timers", None)
        if not timers:
            return
        t = timers.pop(peer_id, None)
        if t is not None:
            try:
                t.stop()
                t.deleteLater()
            except RuntimeError:
                pass

    def _schedule_inactive_chat_clear(self, peer_id: str):
        if not configreader.get_clear_inactive_chat():
            return
        self._cancel_inactive_chat_clear(peer_id)
        grace = configreader.get_clear_inactive_grace_sec()
        if grace <= 0:
            self._execute_inactive_chat_clear(peer_id)
            return
        from PySide6.QtCore import QTimer
        timers = getattr(self, "_inactive_clear_timers", None)
        if timers is None:
            timers = {}
            self._inactive_clear_timers = timers
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(grace * 1000)
        timer.timeout.connect(lambda pid=peer_id: self._execute_inactive_chat_clear(pid))
        timers[peer_id] = timer
        timer.start()

    def _execute_inactive_chat_clear(self, peer_id: str):
        self._cancel_inactive_chat_clear(peer_id)
        if not configreader.get_clear_inactive_chat():
            return
        info = self.net.get_peers().get(peer_id) if hasattr(self, "net") else None
        if info and info.get("status") == "online":
            return
        if hasattr(self, "history"):
            try:
                deleted = self.history.delete_chat(peer_id)
            except Exception:
                deleted = False
            if deleted:
                from core import security_events
                security_events.emit("RAM", "clear_inactive_chat", f"Cleared history and RAM for offline peer {peer_id}")
                if getattr(self, "active_peer_id", None) == peer_id and hasattr(self, "_clear_bubbles"):
                    self._clear_bubbles()
                if hasattr(self, "_refresh_peer_list"):
                    self._refresh_peer_list(immediate=True)

    def _handle_peer_left(self, peer_id):
        self._refresh_poll_availability(peer_id)
        if peer_id in self._typing_in:
            self._handle_typing(peer_id, False)
        self._refresh_peer_list(immediate=True)
        self._update_private_header_status(peer_id)
        if getattr(self, "net", None) is not None and hasattr(self.net, "notify_incognito_peer_offline"):
            self.net.notify_incognito_peer_offline(peer_id)
        if getattr(self, "_incognito_select_mode", False) and hasattr(self, "_sync_incognito_select_bar"):
            self._sync_incognito_select_bar()
        self._schedule_inactive_chat_clear(peer_id)
        self._queue_idle_removal(peer_id)

    def _handle_message_received(self, sender_id, text, msg_id="", reply_to=None, urgent=False):
        sender_name = self._peer_name(sender_id)
        if sender_id in self._typing_in:
            self._handle_typing(sender_id, False)
        self._append_message(sender_id, sender_name, "text", text, is_me=False,
                             msg_id=msg_id or None, reply_to=self._localize_reply_to(reply_to))
        self._notify_new_message(sender_id, sender_name, text, urgent=bool(urgent))

    def _handle_file_received(self, sender_id, filepath):
        self._append_received_file(sender_id, sender_id, filepath)

    def _append_received_file(self, sender_id, target_id, filepath, force_sender_id=None):
        key = (sender_id, filepath)
        completions = self._recv_file_paths.pop(key, 0)
        if completions:
            if completions > 1:
                self._recv_file_paths[key] = completions - 1
            return
        if os.path.isdir(filepath):
            return
        sender_name = self._peer_name(sender_id)
        if is_image_file(filepath):
            self._append_message(target_id, sender_name, "image", filepath, is_me=False,
                                 force_sender_id=force_sender_id)
            notif_body = f"🖼️ {os.path.basename(filepath) or 'Image'}"
        else:
            extra = self._done_file_extra(filepath)
            self._append_message(target_id, sender_name, "file", filepath, is_me=False,
                                 force_sender_id=force_sender_id, extra=extra)
            notif_body = "🎤 Voice message" if extra.get("is_voice") else f"📎 {os.path.basename(filepath) or 'File'}"
        display_name = sender_name
        if classify_target(target_id) == "group" and target_id in self.active_groups:
            display_name = f"{sender_name} in {self.active_groups[target_id].get('name', 'Group')}"
        self._notify_new_message(target_id, display_name, notif_body)

    def _handle_pp_received(self, sender_id, filepath):
        self.profile.set_peer_photo(sender_id, filepath)
        self._refresh_peer_list()
        if self.active_peer_id == sender_id:
            self.chat_header_avatar.setPixmap(self.profile.get_pixmap(sender_id))
            self._render_chat_history(sender_id, keep_loaded=True)
        from .. import quick_reply
        quick_reply.update_avatar_if_open(sender_id, self.profile.get_pixmap(sender_id, quick_reply.AVATAR_PX))

    def _handle_message_status_changed(self, msg_id, status):
        target_of_msg, msg = self.history.find_cached_message(msg_id)
        if msg is not None:
            if classify_target(target_of_msg) in MULTI_TARGET_KINDS and msg_id not in self.status_labels:
                return
            self.history.update_message(target_of_msg, msg, {"status": status})
            bubble = self.bubble_by_msg_id.get(msg_id)
            if bubble is not None and isinstance(getattr(bubble, "msg", None), dict):
                bubble.msg["status"] = status

        if msg_id in self.status_labels:
            self.status_labels[msg_id].set_status(status)
        elif target_of_msg and self.active_peer_id == target_of_msg and msg_id in self.bubble_by_msg_id:
            self._render_chat_history(target_of_msg, keep_loaded=True)

    MAX_PENDING_INVITES = 10

    def _handle_group_invite(self, packet):
        gid = packet.get("group_id")
        members = packet.get("members_ids")
        sender_id = packet.get("sender_id")
        if not gid or not sender_id or not isinstance(members, list):
            return
        if self.net.my_id not in members or sender_id not in members:
            return
        existing = self.active_groups.get(gid)
        if existing is not None:
            if sender_id not in existing["members"]:
                userdata.log(f"[SECURITY] Invitation to group {gid} from a non-member ({sender_id!r}) rejected.")
                return
            if existing.get("group_type") == "fixed":
                if sender_id == existing.get("admin_id") and sender_id != self.net.my_id:
                    self._sync_fixed_members_from_admin(gid, members, packet)
                return
            self._merge_group_members(gid, sender_id, members, explicit=True)
            return
        name = packet.get("group_name") or "Group"
        group_type = "fixed" if packet.get("group_type") == "fixed" else "temporary"
        admin_id = packet.get("admin_id") or (sender_id if group_type == "fixed" else "")
        settings = sanitize_group_settings(packet.get("settings"))
        hb_ts = float(packet.get("admin_hb_ts") or 0.0)
        hb_sig = packet.get("admin_hb_sig") or ""
        if configreader.group_invite_mode == "auto":
            self._join_group(
                gid, name, members, sender_id,
                group_type=group_type, admin_id=admin_id, settings=settings,
                admin_hb_ts=hb_ts, admin_hb_sig=hb_sig,
            )
            return
        self._queue_invite({
            "gid": gid, "name": name, "members": list(members), "sender_id": sender_id,
            "group_type": group_type, "admin_id": admin_id, "settings": settings,
            "admin_hb_ts": hb_ts, "admin_hb_sig": hb_sig,
        })

    def _queue_invite(self, invite: dict):
        queue = self.__dict__.setdefault("_invite_queue", [])
        if any(i["gid"] == invite["gid"] for i in queue) or len(queue) >= self.MAX_PENDING_INVITES:
            return
        queue.append(invite)
        if self.__dict__.get("_invite_dialog_open"):
            return
        self._invite_dialog_open = True
        try:
            notif_helper.show_toast(
                title="Group invitation",
                message=f"{self._peer_name(invite['sender_id'])} invited you to a group.",
                enabled=configreader.notification_enabled,
            )
            while queue:
                inv = queue.pop(0)
                if inv["gid"] in self.active_groups:
                    continue
                inviter = self._peer_name(inv["sender_id"])
                choice = ChoiceDialog(
                    self.window(), "Group invitation",
                    f"{inviter} invited you to the group \"{inv['name']}\" "
                    f"({len(inv['members'])} members).",
                    [("Accept", "accept", False), ("Decline", "decline", False)],
                ).exec()
                if choice == "accept":
                    self._join_group(
                        inv["gid"], inv["name"], inv["members"], inv["sender_id"],
                        group_type=inv.get("group_type", "temporary"),
                        admin_id=inv.get("admin_id", ""),
                        settings=inv.get("settings"),
                        admin_hb_ts=inv.get("admin_hb_ts", 0.0),
                        admin_hb_sig=inv.get("admin_hb_sig", ""),
                    )
                elif choice == "decline":
                    self.net.send_leave_group(inv["gid"], inv["members"])
        finally:
            self._invite_dialog_open = False

    def _join_group(self, gid: str, name: str, members: list, sender_id: str,
                    group_type: str = "temporary", admin_id: str = "", settings: dict = None,
                    admin_hb_ts: float = 0.0, admin_hb_sig: str = ""):
        members = list(dict.fromkeys(members))[:MAX_GROUP_MEMBERS]
        if self.net.my_id not in members:
            members.append(self.net.my_id)
        is_fixed = group_type == "fixed"
        hb_ts = float(admin_hb_ts or 0.0)
        hb_sig = str(admin_hb_sig or "")
        hb_failed = False
        if is_fixed and admin_id and hb_ts and hb_sig:
            if not self.net.groups.verify_heartbeat(gid, admin_id, hb_ts, hb_sig):
                hb_ts, hb_sig = 0.0, ""
                hb_failed = True
        with _groups_guard(self):
            self.active_groups[gid] = {
                "name": name,
                "members": members,
                "absent": set(),
                "left": set(),
                "group_type": "fixed" if is_fixed else "temporary",
                "admin_id": admin_id if is_fixed else "",
                "settings": sanitize_group_settings(settings),
                "admin_hb_ts": hb_ts if hb_ts else (0.0 if hb_failed else (time.time() if is_fixed else 0.0)),
                "admin_hb_sig": hb_sig,
                "created_at": time.time(),
            }
        if is_fixed:
            self._save_fixed_groups()
        self._append_message(gid, "System", "text",
                             f"{self._peer_name(sender_id)} added you to the group.", is_me=False)
        self._refresh_peer_list()
        self.net.check_groups_now(gid)

    def _delete_group_local(self, gid: str):
        with _groups_guard(self):
            info = self.active_groups.pop(gid, None)
        if info is None:
            return
        self.unread_peers.discard(gid)
        self.__dict__.get("_chat_drafts", {}).pop(gid, None)
        self._clear_staged_for_target(gid)
        if info.get("group_type") == "fixed":
            self._save_fixed_groups()
        self.history.delete(gid)
        if self.active_peer_id == gid:
            self._deactivate_chat()
        self._refresh_peer_list(immediate=True)

    def _sync_fixed_members_from_admin(self, gid: str, incoming: list, packet: dict):
        info = self.active_groups.get(gid)
        if not info or info.get("group_type") != "fixed":
            return
        if packet.get("not_in_group") or (incoming and self.net.my_id not in incoming):
            self._delete_group_local(gid)
            return
        if not incoming:
            return
        clean = list(dict.fromkeys(incoming))[:MAX_GROUP_MEMBERS]
        if clean != info["members"]:
            with _groups_guard(self):
                old_set = set(info["members"])
                new_set = set(clean)
                info["members"] = clean
                info["absent"] = info.get("absent", set()) & new_set
                for pid in (old_set - new_set):
                    info["left"].add(pid)
                for pid in (new_set - old_set):
                    info["left"].discard(pid)
            self._refresh_peer_list()
            self._refresh_group_header(gid)
        if isinstance(packet.get("settings"), dict):
            with _groups_guard(self):
                info["settings"] = sanitize_group_settings(packet.get("settings"))
        self._save_fixed_groups()

    def _group_member(self, gid, peer_id):
        info = self.active_groups.get(gid)
        if info is None or peer_id not in info.get("members", []):
            return None
        return info

    def _mark_group_member_present(self, gid: str, peer_id: str):
        changed = False
        needs_join_sync = False
        with _groups_guard(self):
            info = self.active_groups.get(gid)
            if info is not None:
                if peer_id in info["absent"]:
                    info["absent"].discard(peer_id)
                    changed = True
                if self._is_group_creator(info) and peer_id != self.net.my_id and peer_id not in (info.get("joined") or ()):
                    needs_join_sync = True
        if changed:
            self._refresh_group_header(gid)
        if changed or needs_join_sync:
            self._sync_creator_joined_message(gid)

    def _merge_group_members(self, gid: str, sender_id: str, ids: list, explicit: bool):
        info = self.active_groups.get(gid)
        if info is None or sender_id not in info["members"]:
            return
        added = []
        is_creator = False
        with _groups_guard(self):
            is_creator = self._is_group_creator(info)
            for pid in ids:
                if not isinstance(pid, str) or pid == self.net.my_id or pid in info["members"]:
                    continue
                if not explicit and pid in info["left"]:
                    continue
                if len(info["members"]) >= MAX_GROUP_MEMBERS:
                    break
                info["members"].append(pid)
                if explicit or pid != sender_id:
                    info["absent"].add(pid)
                info["left"].discard(pid)
                added.append(pid)
        if not added:
            return
        if explicit or not is_creator:
            names = ", ".join(self._peer_name(pid) for pid in added)
            text = (f"{self._peer_name(sender_id)} added {names}." if explicit
                    else f"{names} joined the group.")
            self._append_message(gid, "System", "text", text, is_me=False)
        else:
            self._sync_creator_joined_message(gid)
        self._refresh_peer_list()
        self._refresh_group_header(gid)
        self.net.check_groups_now(gid)

    def _handle_group_members(self, packet):
        gid = packet.get("group_id")
        sender_id = packet.get("id")
        incoming = packet.get("members_ids") or []
        info = self.active_groups.get(gid)
        if info is not None and info.get("group_type") == "fixed":
            if sender_id not in info.get("members", ()):
                return
            admin_id = info.get("admin_id", "")
            pkt_admin = packet.get("admin_id")
            if not pkt_admin or pkt_admin == admin_id:
                try:
                    hb_ts = float(packet.get("admin_hb_ts") or 0.0)
                except (TypeError, ValueError):
                    hb_ts = 0.0
                hb_sig = str(packet.get("admin_hb_sig") or "")
                groups_svc = getattr(self.net, "groups", None)
                if (admin_id and admin_id != self.net.my_id
                        and hb_ts > float(info.get("admin_hb_ts") or 0.0) and hb_sig
                        and groups_svc is not None
                        and groups_svc.verify_heartbeat(gid, admin_id, hb_ts, hb_sig)):
                    with _groups_guard(self):
                        info["admin_hb_ts"] = hb_ts
                        info["admin_hb_sig"] = hb_sig
                    self._save_fixed_groups()
            if sender_id == admin_id and admin_id != self.net.my_id:
                self._sync_fixed_members_from_admin(gid, incoming, packet)
            return
        self._merge_group_members(gid, sender_id, incoming, bool(packet.get("explicit")))

    def _handle_group_kick(self, packet):
        gid = packet.get("group_id")
        sender_id = packet.get("id")
        kicked_id = packet.get("kicked_id")
        info = self.active_groups.get(gid)
        if not info or info.get("group_type") != "fixed":
            return
        if sender_id == info.get("admin_id") and kicked_id == self.net.my_id:
            self._delete_group_local(gid)

    def _handle_group_invite_request(self, packet):
        gid = packet.get("group_id")
        sender_id = packet.get("id")
        new_ids = packet.get("new_member_ids") or []
        info = self.active_groups.get(gid)
        if not info or info.get("group_type") != "fixed":
            return
        if info.get("admin_id") != self.net.my_id:
            return
        if sender_id not in info.get("members", []):
            return
        if not (info.get("settings") or {}).get("allow_members_invite", True):
            return
        self._add_people(gid, new_ids)

    def _handle_group_presence(self, packet):
        gid, pid = packet.get("group_id"), packet.get("id")
        if pid == self.net.my_id:
            return
        changed = False
        became_present = False
        with _groups_guard(self):
            info = self._group_member(gid, pid)
            if info is None:
                return
            absent = info["absent"]
            if packet.get("present"):
                changed = pid in absent
                absent.discard(pid)
                became_present = True
            else:
                changed = pid not in absent
                absent.add(pid)
        if changed:
            self._refresh_group_header(gid)
        if became_present:
            self._sync_creator_joined_message(gid)

    def _handle_group_message(self, packet):
        gid = packet.get("group_id")
        sender_id = packet.get("id")
        text = packet.get("text")
        info = self._group_member(gid, sender_id)
        if info is None:
            if gid in self.active_groups:
                self.net.check_groups_now(gid)
            return
        if not isinstance(text, str):
            return
        self._mark_group_member_present(gid, sender_id)
        sender_name = self._peer_name(sender_id)
        self._append_message(gid, sender_name, "text", text, is_me=False, force_sender_id=sender_id,
                             msg_id=packet.get("msg_id"), reply_to=self._localize_reply_to(packet.get("reply_to")))
        group_name = info.get("name", "Group")
        self._notify_new_message(gid, f"{sender_name} in {group_name}", text)

    def _handle_group_file(self, sender_id, group_id, filepath):
        if self._group_member(group_id, sender_id) is not None:
            self._mark_group_member_present(group_id, sender_id)
            self._append_received_file(sender_id, group_id, filepath, force_sender_id=sender_id)

    def _handle_group_leave(self, packet):
        gid = packet.get("group_id")
        leaver_id = packet.get("id")
        with _groups_guard(self):
            info = self._group_member(gid, leaver_id)
            if info is None:
                return
            info["members"].remove(leaver_id)
            info["absent"].discard(leaver_id)
            info["left"].add(leaver_id)
            if "joined" in info and leaver_id in info["joined"]:
                info["joined"] = [m for m in info["joined"] if m != leaver_id]
            is_fixed = info.get("group_type") == "fixed"
        leaver_name = self._peer_name(leaver_id)
        if is_fixed:
            self._save_fixed_groups()
        self._sync_creator_joined_message(gid)
        self._append_message(gid, "System", "text", f"{leaver_name} has left the group.", is_me=False)
        self._refresh_peer_list()
        self._refresh_group_header(gid)

    def _handle_network_lost(self):
        if not self.active_groups:
            return
        with _groups_guard(self):
            temp_ids = [gid for gid, info in self.active_groups.items() if info.get("group_type") != "fixed"]
            for gid in temp_ids:
                self.active_groups.pop(gid, None)
            for info in self.active_groups.values():
                info["absent"] = {m for m in (info.get("members") or ()) if m != self.net.my_id}
        for gid in temp_ids:
            self.unread_peers.discard(gid)
            self._clear_staged_for_target(gid)
            self.history.delete(gid)
        if self.active_peer_id and self.active_peer_id in temp_ids:
            self._deactivate_chat()
        self._refresh_peer_list(immediate=True)
        if temp_ids:
            self._show_error("Temporary groups removed",
                             "The network connection was lost or changed, so temporary group chats were "
                             "removed from this PC. Fixed groups remain saved.")

    def _handle_security_event(self, kind, peer_id, username):
        if kind == "id_changed_info":
            userdata.log(f"[SECURITY] id_changed_info: peer={peer_id!r}")
            notif_helper.show_toast(
                title="Peer ID changed",
                message=f"{username or peer_id[:8]} connected with a new ID using the same Ed25519 key.",
                enabled=configreader.notification_enabled,
            )
            self._refresh_peer_list()
            return
        if kind == "id_changed" and configreader.get_id_change_mode() == "verify":
            userdata.log(f"[SECURITY] id_changed (verify required): peer={peer_id!r}")
            notif_helper.show_toast(
                title="Security Warning",
                message=f"{username or peer_id[:8]} changed peer ID (Ed25519 unchanged). Manual verification is required.",
                enabled=configreader.notification_enabled,
            )
            self._refresh_peer_list()
            self._refresh_verify_button()
            return
        if kind not in ("key_changed", "ip_changed", "fs_downgrade", "id_changed"):
            userdata.log(f"[SECURITY] {kind}: peer={peer_id!r}")
            message = {
                "group_key_mismatch": ("A peer was rejected: its identity key does not match the "
                                       "fingerprint you were given (invite token or group invite). "
                                       "It may be an impostor."),
            }.get(kind, "A group packet was rejected because the sender's identity did not match.")
            notif_helper.show_toast(
                title="Security Warning",
                message=message,
                enabled=configreader.notification_enabled,
            )
            return
        self._refresh_verify_button()
        self._queue_security_dialogs((kind, peer_id))

    def _queue_security_dialogs(self, *entries):
        queue = self.__dict__.setdefault("_key_dialog_queue", [])
        for entry in entries:
            if entry not in queue:
                queue.append(entry)
        if self.__dict__.get("_key_dialog_busy"):
            return
        self._key_dialog_busy = True
        try:
            while queue:
                queued_kind, queued_peer = queue.pop(0)
                if queued_kind == "ip_changed":
                    self._ask_about_new_ip(queued_peer)
                elif queued_kind == "fs_downgrade":
                    self._ask_about_fs_downgrade(queued_peer)
                elif queued_kind == "id_changed":
                    self._ask_about_id_change(queued_peer)
                else:
                    self._ask_about_new_key(queued_peer)
        finally:
            self._key_dialog_busy = False
            self._refresh_verify_button()

    def _pending_security_entries(self, peer_id: str) -> list:
        if not peer_id or classify_target(peer_id) != "private":
            return []
        info = self.net.get_key_info(peer_id)
        if not info or info["blocked"]:
            return []
        return [(kind, peer_id) for kind, field in (("key_changed", "pending_fingerprint"),
                                                    ("ip_changed", "pending_ip"),
                                                    ("fs_downgrade", "pending_fs_downgrade"),
                                                    ("id_changed", "pending_id_change")) if info.get(field)]

    def _refresh_verify_button(self):
        button = getattr(self, "btn_verify_peer", None)
        if button is None:
            return
        pid = self.active_peer_id
        if self._pending_security_entries(pid):
            button.setText("Verify")
            button.setToolTip("This peer's ID key or IP changed. Click to review.")
            button.setVisible(True)
            return
        if pid and classify_target(pid) == "private" and hasattr(self.net, "get_peer_security_status"):
            sec = self.net.get_peer_security_status(pid)
            if sec.get("fs_unverified"):
                if sec.get("fs_verify_failed"):
                    button.setText("Allow chat")
                    button.setToolTip("Forward Secrecy verification failed. Click to allow chatting without Forward Secrecy for this peer.")
                else:
                    button.setText("Verify")
                    button.setToolTip("Retry Ed25519 and Forward Secrecy verification for this peer.")
                button.setVisible(True)
                return
        button.setVisible(False)

    def _on_verify_peer_clicked(self):
        pid = self.active_peer_id
        entries = self._pending_security_entries(pid)
        if entries:
            self._queue_security_dialogs(*entries)
            self._refresh_verify_button()
            return
        if not pid or classify_target(pid) != "private" or not hasattr(self.net, "get_peer_security_status"):
            return
        sec = self.net.get_peer_security_status(pid)
        if not sec.get("fs_unverified"):
            self._refresh_verify_button()
            return
        if sec.get("fs_verify_failed"):
            self.net.allow_chat_without_fs(pid)
            self._refresh_peer_list()
            self._update_private_header_status(pid)
            self._refresh_verify_button()
            return
        button = getattr(self, "btn_verify_peer", None)
        if button is not None:
            button.setEnabled(False)
            button.setText("Verifying…")
        from networking.shared import run_async
        run_async(lambda p=pid: self.signals.secrecy_verify_done.emit(p, bool(self.net.verify_peer_secrecy(p))))

    def _on_secrecy_verify_done(self, peer_id: str, ok: bool):
        button = getattr(self, "btn_verify_peer", None)
        if button is not None:
            button.setEnabled(True)
        self._refresh_peer_list()
        self._update_private_header_status(peer_id)
        self._refresh_verify_button()

    def _apply_id_change_update(self, old_id: str, new_id: str) -> bool:
        if not self.net.update_peer_identity(old_id, new_id):
            return False
        self.history.rename_target(old_id, new_id)
        peer_prefs.rename_peer(old_id, new_id)
        if old_id in self.unread_peers:
            self.unread_peers.discard(old_id)
            self.unread_peers.add(new_id)
        drafts = self.__dict__.get("_chat_drafts")
        if isinstance(drafts, dict) and old_id in drafts:
            drafts[new_id] = drafts.pop(old_id)
        if old_id in self.rendered_msg_count:
            self.rendered_msg_count[new_id] = self.rendered_msg_count.pop(old_id)
        order = self.__dict__.get("_peer_order")
        if isinstance(order, list) and old_id in order:
            idx = order.index(old_id)
            if new_id in order:
                order.pop(idx)
            else:
                order[idx] = new_id
        with _groups_guard(self):
            groups_changed = False
            for ginfo in self.active_groups.values():
                members = ginfo.get("members") or []
                if old_id in members:
                    ginfo["members"] = [new_id if m == old_id else m for m in members]
                    ginfo["members"] = list(dict.fromkeys(ginfo["members"]))
                    groups_changed = True
                if ginfo.get("admin_id") == old_id:
                    ginfo["admin_id"] = new_id
                    groups_changed = True
                absent = ginfo.get("absent")
                if isinstance(absent, set) and old_id in absent:
                    absent.discard(old_id)
                    absent.add(new_id)
                joined = ginfo.get("joined")
                if isinstance(joined, list) and old_id in joined:
                    ginfo["joined"] = list(dict.fromkeys(new_id if m == old_id else m for m in joined))
                    groups_changed = True
        if groups_changed and hasattr(self, "_save_fixed_groups"):
            self._save_fixed_groups()
        if self.active_peer_id == old_id:
            self._open_chat_with(new_id)
        self._refresh_peer_list(immediate=True)
        return True

    def _ask_about_id_change(self, peer_id: str):
        info = self.net.get_key_info(peer_id)
        if not info or info["blocked"] or not info.get("pending_id_change"):
            return
        pending = info["pending_id_change"]
        new_id = pending.get("new_id") or ""
        if not new_id:
            return
        name = pending.get("username") or info["username"] or peer_id
        if configreader.get_id_change_mode() == "verify":
            VerifyKeyDialog(
                self.window(), name,
                my_fp="", peer_fp=info.get("fingerprint") or "",
                on_verify=lambda text, pid=peer_id: self.net.verify_peer_key(pid, text),
            ).exec()
            refreshed = self.net.get_key_info(peer_id)
            if not refreshed or not refreshed.get("pending_id_change"):
                return
            peers_map = self.net.get_peers()
            if not (peers_map.get(peer_id) or {}).get("key_verified"):
                return

        old_ip = info.get("ip") or ""
        new_ip = pending.get("ip") or ""
        ip_text = f"{old_ip} → {new_ip}" if (old_ip and new_ip and old_ip != new_ip) else (new_ip or old_ip or "-")
        avatar = None
        if hasattr(self, "profile"):
            try:
                avatar = self.profile.get_pixmap(peer_id, 44, name=name)
            except Exception:
                avatar = None
        warning = (
            f"{name} with the old ID is STILL online right now, so another device may be reusing this key."
            if info.get("online") else ""
        )
        answer = IdChangedDialog(
            self.window(),
            username=name,
            avatar_pixmap=avatar,
            old_id=peer_id,
            new_id=new_id,
            fingerprint=info.get("fingerprint") or "",
            ip_text=ip_text,
            warning=warning,
        ).exec()

        if answer == "update":
            if not self._apply_id_change_update(peer_id, new_id):
                ChoiceDialog(
                    self.window(), "Identity not updated",
                    "The pending ID change expired or could not be applied.",
                    [("OK", True, False)],
                ).exec()
        elif answer == "separate":
            self.net.keep_peer_identity_separate(peer_id, new_id)
            self._refresh_peer_list(immediate=True)
        elif answer == "block":
            self.net.block_peer_id_change(peer_id, new_id)
            self._refresh_peer_list(immediate=True)
        self._update_private_header_status(self.active_peer_id or peer_id)

    def _ask_about_new_key(self, peer_id: str):
        info = self.net.get_key_info(peer_id)
        if not info or info["blocked"] or not info["pending_fingerprint"]:
            return
        name = info["username"] or peer_id
        pending_fp = info["pending_fingerprint"]
        warning = (
            f"{name} with the old key is STILL online right now, so this is most likely "
            "an impersonation, not a reinstall."
            if info["online"] else ""
        )
        answer = SecurityDialog(
            self.window(), "Identity key changed",
            f"A device is using the ID \"{name}\" with an identity key that differs from the stored one. "
            "This can happen if the app data was reset, but it can also mean that someone else is "
            "impersonating this peer. Until it is trusted, packets with the new key are discarded.",
            old=("Old key (trusted)", info["fingerprint"]), new=("New key (not trusted)", pending_fp),
            warning=warning, trust_text="Trust new key").exec()

        if answer == "trust":
            if not self.net.trust_new_key(peer_id, pending_fp):
                ChoiceDialog(
                    self.window(), "Key not trusted",
                    "The pending key changed or disappeared after the dialog was opened, "
                    "so nothing was trusted. You will be notified again if it is still pending.",
                    [("OK", True, False)]).exec()
        elif answer == "block":
            self.net.block_peer(peer_id)
        self._refresh_peer_list()
        self._update_private_header_status(peer_id)

    def _ask_about_new_ip(self, peer_id: str):
        info = self.net.get_key_info(peer_id)
        if not info or info["blocked"] or not info["pending_ip"]:
            return
        name = info["username"] or peer_id
        new_ip = info["pending_ip"]
        warning = (
            f"{name} is still marked online at the old IP, so this may be a cloned "
            "identity rather than the same device that moved."
            if info["online"] else ""
        )
        answer = SecurityDialog(
            self.window(), "IP address changed",
            f"The ID \"{name}\" is now announcing itself from a different IP address. Its identity key "
            "is unchanged, but \"Allow Peer IP Roaming\" is OFF. Until you accept the new IP, "
            "discovery packets from it are discarded.",
            old=("Old IP (trusted)", info["ip"]), new=("New IP (not trusted)", new_ip),
            warning=warning, trust_text="Accept new IP").exec()

        if answer == "trust":
            if not self.net.trust_new_ip(peer_id, new_ip):
                ChoiceDialog(
                    self.window(), "IP not accepted",
                    "The pending IP changed or disappeared after the dialog was opened, "
                    "so nothing was accepted. You will be notified again if it is still pending.",
                    [("OK", True, False)]).exec()
        elif answer == "block":
            self.net.block_peer(peer_id)
        self._refresh_peer_list()
        self._update_private_header_status(peer_id)

    def _ask_about_fs_downgrade(self, peer_id: str):
        info = self.net.get_key_info(peer_id)
        if not info or info["blocked"] or not info.get("pending_fs_downgrade"):
            return
        name = info["username"] or peer_id
        answer = SecurityDialog(
            self.window(), "Forward Secrecy downgraded",
            f"\"{name}\" previously used Forward Secrecy (epk), but is now announcing itself without "
            "an ephemeral key while \"Forward Secrecy\" is ON.\n\n"
            "This can happen if the peer downgraded to an older version, or it could be a downgrade attack. "
            "Packets from it are discarded until you decide.",
            old=("Previous status", "Forward Secrecy (epk)"),
            new=("Current announcement", "No ephemeral key (non-FS)"),
            warning="Allowing without FS disables Forward Secrecy for this peer until you click Verify Secrecy.",
            trust_text="Allow without FS",
        ).exec()
        if answer == "trust":
            self.net.allow_fs_downgrade(peer_id)
        elif answer == "block":
            self.net.block_peer(peer_id)
        self._refresh_peer_list()
        self._update_private_header_status(peer_id)

    def _handle_data_warning(self, text: str):
        if getattr(self, "_data_warning_shown", False):
            return
        self._data_warning_shown = True
        safe_message_box(self, QMessageBox.Icon.Warning, "Data not saved", text)

    def _handle_startup_warning(self, error_text: str):
        safe_message_box(
            self, QMessageBox.Icon.Warning, "Network Warning",
            f"Some network services failed to start:\n\n{error_text}\n\n"
            "Possible causes: another instance of the app is still running, "
            "or the port is in use by another process.\n\n"
            "The app will keep running, but chat and discovery may not work."
        )

    def _open_quick_reply_for(self, peer_id: str, text: str = None):
        if classify_target(peer_id) != "private":
            return
        from .. import quick_reply
        peer_info = self.net.get_peers().get(peer_id) or {}
        peer_name = peer_info.get("username") or peer_id
        peer_ip = peer_info.get("ip") or ""
        avatar = self.profile.get_pixmap(peer_id, quick_reply.AVATAR_PX)

        if text is None:
            msgs = self.history.cached_messages(peer_id)
            if not msgs and hasattr(self.history, "messages"):
                msgs = self.history.messages(peer_id)
            for m in reversed(msgs):
                if not m.get("is_me") and m.get("type", "text") == "text":
                    text = m.get("content", "")
                    break

        def _on_reply(pid: str, reply_text: str):
            if len(reply_text) > MAX_TEXT_LEN:
                reply_text = reply_text[:MAX_TEXT_LEN]
            self._deliver_text(pid, reply_text, None)
            if pid in self.unread_peers:
                self.unread_peers.discard(pid)
                self._refresh_peer_list()
            if not self.unread_peers:
                notif_helper.flash_taskbar(self.window(), stop=True)

        def _on_maximize(pid: str):
            win = self.window()
            if hasattr(win, "show_chat_page"):
                win.show_chat_page()
            self._open_chat_with(pid, is_group=False, is_broadcast=False)

        quick_reply.open_quick_reply(
            peer_id=peer_id,
            peer_name=peer_name,
            peer_ip=peer_ip,
            avatar_pixmap=avatar,
            initial_text=text,
            on_reply=_on_reply,
            on_maximize=_on_maximize,
        )

    def _notify_new_message(self, target_id: str, display_name: str, text: str, urgent: bool = False):
        self.__dict__.setdefault("last_notified", {})[target_id] = time.monotonic()
        if classify_target(target_id) == "private" and hasattr(self, "_bump_peer_order"):
            self._bump_peer_order(target_id)
        top_level = self.window()
        watching = (target_id == self.active_peer_id and self.isVisible()
                    and top_level.isActiveWindow() and not top_level.isMinimized())
        if watching:
            self._refresh_peer_list()
            return
        self.unread_peers.add(target_id)
        self._refresh_peer_list()
        flash = show_popup = play_sound = True
        is_private = classify_target(target_id) == "private"
        if is_private:
            prefs = peer_prefs.get(target_id)
            flash = prefs["notify"]
            show_popup = prefs["notify"] and not prefs["hide_toast"]
            play_sound = prefs["sound"]

            mode = configreader.quick_reply_mode
            try:
                show_context = configreader.get_show_notification_context()
            except Exception:
                show_context = False
            peer_quick_reply = bool(prefs.get("quick_reply", True))
            can_quick_reply = bool(
                configreader.notification_enabled
                and show_popup
                and show_context
                and peer_quick_reply
            )
            if mode != "off" and can_quick_reply:
                from .. import quick_reply
                app_focused = bool(top_level.isActiveWindow() and not top_level.isMinimized())
                if quick_reply.append_if_open(target_id, text, is_me=False):
                    show_popup = False
                elif not app_focused and (mode == "always" or (mode == "urgent" and urgent)):
                    self._open_quick_reply_for(target_id, text)
                    show_popup = False

        if flash:
            notif_helper.flash_taskbar(top_level, stop=False)

        if classify_target(target_id) == "incognito":
            notif_helper.show_toast(
                title="Incognito chat",
                message="New incognito message",
                enabled=configreader.notification_enabled,
                popup=True,
                sound=True,
                target_id=target_id,
                icon=None,
            )
            return

        preview = text if len(text) <= 80 else text[:77] + "..."
        notif_helper.show_toast(
            title=f"New message from {display_name}",
            message=preview,
            enabled=configreader.notification_enabled,
            popup=show_popup,
            sound=play_sound,
            target_id=target_id,
            icon=self._toast_avatar_path(target_id),
        )

    def _toast_avatar_path(self, target_id: str):
        try:
            kind = classify_target(target_id)
            if kind == "private":
                pixmap = self.profile.get_pixmap(target_id, 128)
            elif kind == "group":
                pixmap = self.profile.get_group_pixmap(128)
            else:
                return None
            if pixmap is None or pixmap.isNull():
                return None
            data = QByteArray()
            buf = QBuffer(data)
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            pixmap.save(buf, "PNG")
            buf.close()
            return notif_helper.avatar_file(bytes(data))
        except Exception as e:                    # noqa: BLE001
            userdata.log(f"[WARN] Toast avatar unavailable: {e}")
            return None

    def _handle_toast_clicked(self, target_id: str):
        kind = classify_target(target_id)
        if kind == "group" and target_id not in self.active_groups:
            return
        if kind == "broadcast_custom" and target_id not in self.active_broadcasts:
            return
        if kind == "incognito":
            sess = getattr(self, "_incognito_session", None)
            if not sess or sess.get("state") != "active" or sess.get("target_id") != target_id:
                return
        if (kind == "private"
                and configreader.quick_reply_mode == "toast"
                and peer_prefs.get(target_id).get("quick_reply", True)):
            self._open_quick_reply_for(target_id, None)
            return
        win = self.window()
        if hasattr(win, "show_chat_page"):
            win.show_chat_page()
        self._open_chat_with(target_id, is_group=(kind == "group"), is_broadcast=kind.startswith("broadcast"))
