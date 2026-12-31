import os
from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QMessageBox

from config import reader as configreader
from core import addons as addons
from utils import notif_helper as notif_helper
from utils import unc_paths
from appearance import theme
from networking.shared import require_signed_discovery

from ..helpers import RISKY_EXTENSIONS, classify_target, safe_message_box
from ..security_dialog import SecurityDialog
from ..album import AlbumGalleryDialog, can_collapse_with, is_collapsible_image
from ..bubble import ChatBubble, MIN_BUBBLE_WIDTH
from ..datechip import DateChip, day_label, day_of
from ..constants import BUBBLE_MAX_WIDTH_RATIO, GROUP_GAP_SECONDS, MULTI_TARGET_KINDS

MAX_BUBBLE_PX = 650


class ChatViewMixin:

    def _save_chat_draft(self, target_id: str | None):
        if not target_id or not hasattr(self, "text_input"):
            return
        drafts = self.__dict__.setdefault("_chat_drafts", {})
        text = self.text_input.toPlainText()
        if text:
            drafts[target_id] = text
        else:
            drafts.pop(target_id, None)

    def _restore_chat_draft(self, target_id: str | None):
        if not hasattr(self, "text_input"):
            return
        drafts = self.__dict__.setdefault("_chat_drafts", {})
        text = drafts.get(target_id, "") if target_id else ""
        if self.text_input.toPlainText() != text:
            self.text_input.blockSignals(True)
            try:
                self.text_input.setPlainText(text)
                if text:
                    cursor = self.text_input.textCursor()
                    cursor.movePosition(cursor.MoveOperation.End)
                    self.text_input.setTextCursor(cursor)
            finally:
                self.text_input.blockSignals(False)
            if hasattr(self.text_input, "_fit_height"):
                self.text_input._fit_height()
            self._update_send_button()

    def _open_chat_with(self, target_id: str, is_group: bool = False, is_broadcast: bool = False):
        prev_id = getattr(self, "active_peer_id", None)
        switching = prev_id != target_id
        if switching and getattr(self, "_voice_recording", False) and hasattr(self, "_cancel_voice"):
            self._cancel_voice()
        if switching:
            self._save_chat_draft(prev_id)
            self.__dict__.setdefault("_expanded_msg_keys", set()).clear()
            if hasattr(self, "_exit_selection_mode"):
                self._exit_selection_mode()
            if hasattr(self, "_close_chat_search"):
                self._close_chat_search(focus_input=False)
        self._typing_stop()
        self._set_folder_mode(False)
        from .. import quick_reply
        quick_reply.close_quick_reply(target_id)
        self.active_peer_id = target_id
        if switching:
            self._restore_chat_draft(target_id)
        self._sync_polls(target_id)
        self._sync_active_sidebar_row()
        was_header_visible = self.chat_header.isVisible()
        self.chat_header.show()
        if not was_header_visible and hasattr(self, "_animate_chat_header"):
            self._animate_chat_header("open")
        kind = classify_target(target_id)
        self.net.set_active_peer(target_id if kind == "private" else None)
        if hasattr(self.net, "set_active_group"):
            self.net.set_active_group(target_id if kind == "group" else None)
        checking_timer = getattr(self, "_checking_timer", None)
        if checking_timer is not None:
            if kind == "private":
                if not checking_timer.isActive():
                    checking_timer.start()
            elif checking_timer.isActive():
                checking_timer.stop()

        header_text = target_id
        status_text = ""
        header_vpn = False
        self.chat_header_avatar.clear()
        self.chat_header_status.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        if kind == "group":
            info = self.active_groups.get(target_id)
            if info:
                header_text = info['name']
                status_text = self._group_status_text(info)
            group_pm = self.profile.get_group_pixmap()
            if group_pm is not None:
                self.chat_header_avatar.setPixmap(group_pm)
        elif kind == "broadcast_all":
            header_text = "Broadcast (Anyone)"
        elif kind == "broadcast_custom":
            info = self.active_broadcasts.get(target_id)
            if info:
                header_text = info['name']
                status_text = f"{len(info['members'])} recipients"
        elif kind == "incognito":
            incog_pid = self._incognito_peer_for_target(target_id) if hasattr(self, "_incognito_peer_for_target") else None
            if not incog_pid:
                return
            header_text = f"Incognito · {self._peer_name(incog_pid)}"
            status_text = "Incognito · Not saved to history"
            incog_pm = self._incognito_avatar_pixmap() if hasattr(self, "_incognito_avatar_pixmap") else None
            if incog_pm is not None:
                self.chat_header_avatar.setPixmap(incog_pm)
        else:
            peer_info = self.net.get_peers().get(target_id)
            peer_name = peer_info["username"] if peer_info else target_id
            header_text = peer_name
            if peer_info:
                header_vpn = bool(peer_info.get("is_vpn"))
                status_text, status_color = self._private_status(target_id, peer_info)
                self.chat_header_status.setStyleSheet(f"color: {status_color}; background: transparent;")
            self.chat_header_avatar.setPixmap(self.profile.get_pixmap(target_id))

        self.chat_header_name.setTextFormat(Qt.TextFormat.PlainText)
        self.chat_header_status.setTextFormat(Qt.TextFormat.PlainText)
        self.chat_header_name.setText(header_text)
        self.chat_header_status.setText(status_text)
        self.chat_header_vpn.setVisible(header_vpn)
        if kind == "group":
            g_info = self.active_groups.get(target_id) or {}
            g_settings = g_info.get("settings") or {}
            is_admin = g_info.get("group_type") == "fixed" and g_info.get("admin_id") == self.net.my_id
            self.btn_add_person.setVisible(is_admin or bool(g_settings.get("allow_members_invite", True)))
        else:
            self.btn_add_person.setVisible(False)
        if hasattr(self, "btn_end_incognito"):
            self.btn_end_incognito.setVisible(kind == "incognito")
        self.btn_call.setVisible(kind == "private")
        if hasattr(self, "btn_search"):
            self.btn_search.show()
        self._refresh_call_button()
        self._refresh_verify_button()
        self.chat_header_profile.set_clickable(kind in ("group", "private"))

        if target_id in self.unread_peers:
            self.unread_peers.discard(target_id)
            self._refresh_peer_list()
        if not self.unread_peers:
            notif_helper.flash_taskbar(self.window(), stop=True)

        self._cancel_reply()
        self._load_history(target_id)
        self._render_chat_history(target_id)
        self._refresh_attachment_strip()
        if kind == "private" and self._is_rejected_unverified(target_id):
            QTimer.singleShot(0, self, lambda pid=target_id: self._warn_unverified_peer(pid))

    def _is_rejected_unverified(self, peer_id: str) -> bool:
        peer = self.net.get_peers().get(peer_id)
        return bool(peer and not peer.get("blocked") and peer.get("key_state") != "trusted"
                    and require_signed_discovery())

    def _warn_unverified_peer(self, peer_id: str):
        if self.__dict__.get("_unverified_dialog_busy"):
            return
        if self.active_peer_id != peer_id or not self._is_rejected_unverified(peer_id):
            return
        name = self._peer_name(peer_id)
        dialog = SecurityDialog(
            self.window(), "Peer not verified",
            f"\"{name}\" has no identity key, so it is not verified.\n\n"
            "While \"Require Signed Discovery\" is on, everything from this peer is rejected. "
            "Messages and files are only exchanged encrypted and signed, so you cannot chat with it.")
        self._unverified_dialog_busy = True
        try:
            answer = dialog.exec()
        finally:
            self._unverified_dialog_busy = False
        if answer == "block":
            self.net.block_peer(peer_id)
            self._refresh_peer_list()
            self._update_private_header_status(peer_id)

    def _private_status(self, peer_id: str, peer_info: dict):
        status = peer_info.get("status") or "unknown"
        if status != "online" and self.net.is_checking(peer_id):
            text, color = "Checking…", self._status_color("unknown")
        elif status == "online":
            text, color = "Online", self._status_color("online")
        elif status == "offline":
            text, color = "Offline", self._status_color("offline")
        else:
            text, color = "Status unknown", self._status_color("unknown")
        if hasattr(self.net, "get_peer_security_status"):
            sec = self.net.get_peer_security_status(peer_id)
            missing = []
            if not sec.get("ed25519"):
                missing.append("Ed25519")
            if sec.get("fs_unverified"):
                missing.append("EPK")
            if not sec.get("e2e_ip_id"):
                missing.append("E2E IPID")
            text += (" · Unverified " + ", ".join(missing)) if missing else " · verified"
        else:
            text += " · verified" if peer_info.get("key_state") == "trusted" else " · Unverified Ed25519"
        return text, color

    def _update_private_header_status(self, peer_id: str):
        if self.active_peer_id == peer_id:
            self._refresh_verify_button()
        if self.active_peer_id != peer_id or classify_target(peer_id) != "private":
            return
        peer_info = self.net.get_peers().get(peer_id)
        if not peer_info:
            return
        text, color = self._private_status(peer_id, peer_info)
        self.chat_header_name.setText(peer_info.get("username") or peer_id)
        self.chat_header_vpn.setVisible(bool(peer_info.get("is_vpn")))
        self.chat_header_status.setText(text)
        self.chat_header_status.setStyleSheet(f"color: {color}; background: transparent;")
        if hasattr(self, "_sync_peer_dot"):
            self._sync_peer_dot(peer_id, peer_info.get("status") or "unknown")

    def _poll_header_checking(self):
        peer_id = self.active_peer_id
        self._refresh_verify_button()
        if not peer_id or classify_target(peer_id) != "private":
            self._header_checking = False
            return
        checking = self.net.is_checking(peer_id)
        if checking != self._header_checking:
            self._header_checking = checking
            self._update_private_header_status(peer_id)

    def _deactivate_chat(self):
        if getattr(self, "_voice_recording", False) and hasattr(self, "_cancel_voice"):
            self._cancel_voice()
        self._save_chat_draft(getattr(self, "active_peer_id", None))
        self.active_peer_id = None
        self.is_loading_older = False
        if hasattr(self, "load_more_btn"):
            self.load_more_btn.setEnabled(True)
            self.load_more_btn.setText("Load older messages")
        self._restore_chat_draft(None)
        checking_timer = getattr(self, "_checking_timer", None)
        if checking_timer is not None and checking_timer.isActive():
            checking_timer.stop()
        self._typing_stop()
        if hasattr(self, "_cancel_reply"):
            self._cancel_reply()
        if hasattr(self, "_set_folder_mode"):
            self._set_folder_mode(False)
        self._sync_active_sidebar_row()
        if hasattr(self, "history"):
            try:
                self.history.set_active_peer("")
                if configreader.get_strict_ram_usage() and hasattr(self.history, "evict_idle"):
                    self.history.evict_idle(ttl_seconds=0)
            except Exception:
                pass
        self.net.set_active_peer(None)
        if hasattr(self.net, "set_active_group"):
            self.net.set_active_group(None)
        if hasattr(self, "_exit_selection_mode"):
            self._exit_selection_mode()
        if hasattr(self, "_close_chat_search"):
            self._close_chat_search(focus_input=False)
        self._clear_bubbles()
        self.empty_state_label.show()
        self.chat_header_avatar.clear()
        self.chat_header_name.setText("Select a contact to start chatting")
        self.chat_header_vpn.hide()
        self.chat_header_status.setText("")
        self.chat_header_status.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        self.btn_add_person.hide()
        if hasattr(self, "btn_end_incognito"):
            self.btn_end_incognito.hide()
        self.btn_call.hide()
        if hasattr(self, "btn_search"):
            self.btn_search.hide()
        self._refresh_verify_button()
        if self.chat_header.isVisible() and hasattr(self, "_animate_chat_header"):
            self._animate_chat_header("close", on_finished=lambda: self.chat_header.hide() if self.active_peer_id is None else None)
        else:
            self.chat_header.hide()
        self.attachment_strip.set_paths([], animate=False)
        self.text_input.setPlaceholderText("Message...")
        if hasattr(self, "_update_send_button"):
            self._update_send_button()

    def _on_profile_clicked(self):
        if not self.active_peer_id:
            return
        kind = classify_target(self.active_peer_id)
        if kind == "group":
            self._show_group_members()
        elif kind == "private":
            self._show_peer_profile()

    def _close_active_chat(self):
        if getattr(self, "_incognito_select_mode", False) and hasattr(self, "_cancel_incognito_selection"):
            self._cancel_incognito_selection()
            return
        if not self.active_peer_id:
            return
        if getattr(self, "_selection_mode", False) and hasattr(self, "_exit_selection_mode"):
            self._exit_selection_mode()
            return
        search_bar = getattr(self, "chat_search_bar", None)
        if search_bar is not None and search_bar.isVisible():
            self._close_chat_search(focus_input=True)
            return
        panel = getattr(self, "emoji_panel", None)
        if panel is not None and panel.isVisible():
            panel.toggle()
            return
        self._deactivate_chat()

    def _clear_bubbles(self):
        while self.chat_layout.count() > self.BUBBLE_START_INDEX:
            item = self.chat_layout.takeAt(self.BUBBLE_START_INDEX)
            w = item.widget()
            if w:
                if hasattr(w, "stop_media"):
                    w.stop_media()
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._typing_bubble = None
        self.load_more_row.hide()
        btn_jump = getattr(self, "btn_jump_present", None)
        if btn_jump is not None:
            btn_jump.hide()
        if hasattr(self, "scroll_manager"):
            self.scroll_manager.release()
        self.status_labels.clear()
        self.bubble_by_msg_id.clear()
        self.chat_images.clear()

    def _iter_with_days(self, msgs, target_id: str):
        multi = classify_target(target_id) in MULTI_TARGET_KINDS
        last_is_me = last_sender = last_epoch = last_day = None
        first = True
        for msg in msgs:
            is_me = msg.get("is_me", False)
            sender = msg.get("sender", "Unknown")
            epoch = msg.get("epoch", 0)
            day = day_of(msg)
            new_day = day is not None and (first or day != last_day)
            gap_too_long = last_epoch is not None and epoch and (epoch - last_epoch) > GROUP_GAP_SECONDS
            same_sender_as_before = (last_is_me == is_me) and (last_sender == sender)
            yield (msg, (not same_sender_as_before or gap_too_long or multi or new_day),
                   day_label(day) if new_day else None)
            last_is_me, last_sender, last_epoch = is_me, sender, epoch
            if day is not None:
                last_day = day
            first = False

    def _iter_grouped_bubbles(self, msgs, target_id: str):
        buf = None
        buf_show_name = False
        buf_day_text = None
        for msg, show_name, day_text in self._iter_with_days(msgs, target_id):
            if buf is not None:
                if day_text is None and can_collapse_with(buf[-1], msg):
                    buf.append(msg)
                    continue
                yield buf, buf_show_name, buf_day_text
                buf = None
            if is_collapsible_image(msg):
                buf = [msg]
                buf_show_name = show_name
                buf_day_text = day_text
            else:
                yield [msg], show_name, day_text
        if buf is not None:
            yield buf, buf_show_name, buf_day_text

    def _render_chat_history(self, target_id: str, keep_loaded: bool = False):
        self._ram_wiped_while_hidden = False
        prev_value = self.scroll_manager.value
        was_at_bottom = self.scroll_manager.at_bottom

        self._in_jump_window = False
        self._clear_bubbles()
        self.empty_state_label.hide()

        messages = self.history.cached_messages(target_id)
        total = len(messages)
        count = self.BATCH_SIZE
        if keep_loaded:
            count = max(count, self.rendered_msg_count.get(target_id, 0))
        count = min(count, total)
        self.rendered_msg_count[target_id] = count

        for group, show_name, day_text in self._iter_grouped_bubbles(messages[total - count:], target_id):
            if day_text:
                self._add_day_chip(day_text)
            if len(group) >= 2:
                self._create_bubble(group[-1], show_name, album_msgs=group)
            else:
                self._create_bubble(group[0], show_name)

        self._update_load_more_row(target_id)
        self._sync_typing_bubble()

        if keep_loaded and not was_at_bottom:
            self.scroll_manager.begin(("value", prev_value))
        else:
            self.scroll_manager.begin(("bottom",))

    def _append_message(self, target_id: str, sender: str, msg_type: str, content: str,
                         is_me: bool = False, force_sender_id: str = None, msg_id: str = None,
                         reply_to: dict = None, track_status: bool = True, extra: dict = None):
        now = datetime.now()
        msg_data = {
            "timestamp": now.strftime("%H:%M"),
            "epoch": now.timestamp(),
            "sender": sender,
            "type": msg_type,
            "content": content,
            "is_me": is_me,
            "force_id": force_sender_id if force_sender_id else target_id,
            "msg_id": msg_id,
            "status": "pending" if (is_me and msg_id and track_status) else None,
            "reply_to": reply_to,
        }
        if extra:
            msg_data.update(extra)

        prev = self.history.append(target_id, msg_data)
        if classify_target(target_id) == "group" and hasattr(self.net, "note_group_activity"):
            self.net.note_group_activity(target_id)

        if sender != "System" and classify_target(target_id) == "private":
            if hasattr(self, "_bump_peer_order"):
                self._bump_peer_order(target_id)
            if hasattr(self, "_refresh_peer_list"):
                self._refresh_peer_list()

        if self.active_peer_id == target_id:
            if getattr(self, "_ram_wiped_while_hidden", False):
                return msg_data
            if getattr(self, "_in_jump_window", False):
                if is_me:
                    self._in_jump_window = False
                    self._render_chat_history(target_id)
                return msg_data
            self.empty_state_label.hide()
            show_name = True
            if prev is not None:
                same_sender = (prev.get("is_me") == is_me) and (prev.get("sender") == sender)
                gap_too_long = (now.timestamp() - prev.get("epoch", 0)) > GROUP_GAP_SECONDS
                show_name = (
                    not same_sender or gap_too_long
                    or classify_target(target_id) in MULTI_TARGET_KINDS
                )
            day = day_of(msg_data)
            new_day = day is not None and day != day_of(prev)
            near_bottom = (self.scroll_manager.is_near_bottom(80)
                           or self.scroll_manager.wants_bottom)
            if new_day:
                self._add_day_chip(day_label(day))
                show_name = True
            if not new_day and self._try_collapse_into_last_bubble(msg_data):
                pass
            else:
                self._create_bubble(msg_data, show_name)
            self.rendered_msg_count[target_id] = self.rendered_msg_count.get(target_id, 0) + 1
            if is_me or near_bottom:
                self.scroll_manager.begin(("bottom",), ms=150)

        return msg_data

    def _add_day_chip(self, text: str, insert_index: int = None) -> DateChip:
        chip = DateChip(text)
        if insert_index is not None:
            self.chat_layout.insertWidget(insert_index, chip)
        else:
            self.chat_layout.addWidget(chip)
        return chip

    def _try_collapse_into_last_bubble(self, msg_data: dict) -> bool:
        if not is_collapsible_image(msg_data):
            return False
        typing_b = getattr(self, "_typing_bubble", None)
        last_idx = None
        last_widget = None
        for idx in range(self.chat_layout.count() - 1, self.BUBBLE_START_INDEX - 1, -1):
            w = self.chat_layout.itemAt(idx).widget()
            if w is None or w is typing_b:
                continue
            last_idx = idx
            last_widget = w
            break
        if not isinstance(last_widget, ChatBubble):
            return False
        prev_msgs = list(last_widget.album_msgs) if last_widget.album_msgs else [last_widget.msg]
        if not can_collapse_with(prev_msgs[-1], msg_data):
            return False
        prev_show_name = bool(getattr(last_widget, "_show_name", False))
        self.chat_layout.takeAt(last_idx)
        last_widget.hide()
        last_widget.setParent(None)
        last_widget.deleteLater()
        combined = prev_msgs + [msg_data]
        self._create_bubble(msg_data, prev_show_name, insert_index=last_idx, album_msgs=combined)
        return True

    @staticmethod
    def _msg_expand_key(msg: dict):
        mid = msg.get("msg_id") if isinstance(msg, dict) else None
        if mid:
            return mid
        return (msg.get("epoch"), msg.get("sender"), len(msg.get("content") or ""))

    def _on_bubble_read_more_toggled(self, msg: dict, expanded: bool):
        keys = self.__dict__.setdefault("_expanded_msg_keys", set())
        key = self._msg_expand_key(msg)
        if expanded:
            keys.add(key)
        else:
            keys.discard(key)

    def _create_bubble(self, msg: dict, show_name: bool, insert_at_top: bool = False,
                       insert_index: int = None, album_msgs: list = None):
        avatar_pixmap = None
        if show_name:
            peer_id = msg.get("force_id", self.active_peer_id)
            is_me = bool(msg.get("is_me", False))
            avatar_pixmap = self.profile.get_pixmap(
                self.net.my_id if is_me else peer_id,
                name=None if is_me else (msg.get("sender") or None),
            )
        viewport_w = self.chat_scroll.viewport().width()
        max_w = min(MAX_BUBBLE_PX, max(MIN_BUBBLE_WIDTH, int(viewport_w * BUBBLE_MAX_WIDTH_RATIO))) if viewport_w else 500

        if msg.get("type") == "poll":
            poll_view = self._poll_view(self.active_peer_id, msg["poll"]["id"])
        else:
            poll_view = None
        expanded_keys = self.__dict__.setdefault("_expanded_msg_keys", set())
        is_expanded = self._msg_expand_key(msg) in expanded_keys
        bubble = ChatBubble(msg, show_name, avatar_pixmap, self.active_peer_id, max_w,
                            poll_view=poll_view, album_msgs=album_msgs, expanded=is_expanded)
        bubble.read_more_toggled.connect(self._on_bubble_read_more_toggled)
        bubble.poll_voted.connect(self._vote_poll)
        bubble.poll_details.connect(self._show_poll_votes)
        bubble.react_clicked.connect(self._open_reaction_picker)
        bubble.set_reactions(self._reaction_view(self.active_peer_id, msg))
        bubble.reply_clicked.connect(self._start_reply)
        bubble.forward_requested.connect(self._start_forward)
        bubble.select_requested.connect(self._toggle_bubble_selection)
        bubble.quote_clicked.connect(self._scroll_to_message)
        bubble.delete_requested.connect(self._delete_message)
        bubble.open_link.connect(self._open_link_or_path)
        bubble.open_image.connect(self._open_local_file)
        bubble.open_file.connect(self._open_local_file)
        bubble.album_show_more.connect(self._open_album_gallery)
        bubble.file_accept.connect(lambda m: self._answer_offer(m, "accept"))
        bubble.file_save_as.connect(lambda m: self._answer_offer(m, "save_as"))
        bubble.file_reject.connect(lambda m: self._answer_offer(m, "reject"))
        bubble.file_request.connect(self._request_file_again)
        bubble.file_resume.connect(self._resume_transfer)
        bubble.file_pause.connect(self._pause_transfer)
        bubble.file_cancel.connect(self._cancel_transfer)

        msg_id = msg.get("msg_id")
        if bubble.album_pixmaps:
            self.chat_images.extend(bubble.album_pixmaps)
        elif bubble.image_pixmap is not None:
            self.chat_images.append(bubble.image_pixmap)
        if msg_id:
            if bubble.status_label is not None:
                self.status_labels[msg_id] = bubble.status_label
            self.bubble_by_msg_id[msg_id] = bubble
        if bubble.album_msgs:
            for member in bubble.album_msgs:
                mid = member.get("msg_id")
                if mid:
                    self.bubble_by_msg_id[mid] = bubble

        if insert_index is not None:
            self.chat_layout.insertWidget(insert_index, bubble)
        elif insert_at_top:
            self.chat_layout.insertWidget(self.BUBBLE_START_INDEX, bubble)
        else:
            self.chat_layout.addWidget(bubble)
            self._typing_keep_last()
        if getattr(self, "_selection_mode", False):
            bubble.set_selection_state(True, False)

    def _open_album_gallery(self, album_msgs: list, highlight_msg_id: str = ""):
        if not album_msgs:
            return
        AlbumGalleryDialog(
            self.window(),
            album_msgs,
            on_open_image=self._open_local_file,
            on_reply=self._start_reply,
            on_forward=self._start_forward,
            on_delete=self._delete_message,
            highlight_msg_id=highlight_msg_id,
        ).exec()

    def _open_link_or_path(self, href: str):
        if href.startswith("http://") or href.startswith("https://"):
            import webbrowser
            webbrowser.open(href)
        else:
            if not href:
                return
            is_unc = href.startswith(("\\\\", "//"))
            host = href.lstrip("\\/").split("\\", 1)[0].split("/", 1)[0] if is_unc else ""
            if is_unc and configreader.get_open_unc_confirmation():
                answer = safe_message_box(
                    self, QMessageBox.Icon.Question, "Open network path?",
                    f"This link points to a Windows network share on \"{host}\":\n\n{href}\n\n"
                    "Opening it connects to that host over SMB file sharing. "
                    "Only continue if you trust the sender and host.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            if is_unc:
                href = unc_paths.normalize_unc_path(href)
            is_host = bool(host) and href.strip("\\/") == host
            if is_host:
                href = "\\\\" + host
            elif not os.path.exists(href):
                safe_message_box(self, QMessageBox.Icon.Warning, "File not found",
                                 "This file has been moved or deleted.")
                return
            if os.path.splitext(href)[1].lower() in RISKY_EXTENSIONS:
                answer = safe_message_box(
                    self, QMessageBox.Icon.Question, "Open file?",
                    f"{os.path.basename(href)} is a potentially executable or dangerous file type.\n\n"
                    "Only open it if you know and trust the sender. Open it anyway?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            folder = is_host or (is_unc and os.path.isdir(href))
            try:
                if folder:
                    unc_paths.open_unc_folder(href, new_window=configreader.get_open_unc_new_window())
                elif not addons.open_photo_with_addon(href):
                    os.startfile(href)
            except Exception as e:
                title = "Failed to open network path" if folder else "Failed to open the file"
                safe_message_box(self, QMessageBox.Icon.Warning, title, str(e))

    def _open_local_file(self, path: str):
        if not path or not os.path.exists(path):
            safe_message_box(self, QMessageBox.Icon.Warning, "File not found",
                             "This file has been moved or deleted.")
            return
        if not os.path.isdir(path) and configreader.get_block_executable_files():
            from networking.sanitize import is_executable_file
            if is_executable_file(path):
                from core import security_events
                security_events.emit("TRANSFER", "blocked_executable_open", f"Blocked opening {os.path.basename(path)}", "ALERT")
                safe_message_box(
                    self, QMessageBox.Icon.Warning, "Executable blocked",
                    f"{os.path.basename(path)} is blocked by Advanced Settings (Block executable files).",
                )
                return
        if not os.path.isdir(path) and os.path.splitext(path)[1].lower() in RISKY_EXTENSIONS:
            answer = safe_message_box(
                self, QMessageBox.Icon.Question, "Open file?",
                f"{os.path.basename(path)} is a potentially executable or dangerous file type.\n\n"
                "Only open it if you know and trust the sender. Open it anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            from core import vault_media as vault_media
            if not os.path.isdir(path) and vault_media.is_encrypted_file(path):
                from ..image_viewer import EncryptedImageViewer
                EncryptedImageViewer(path, self.window()).exec()
                return
            if not addons.open_photo_with_addon(path):
                os.startfile(path)
        except Exception as e:
            safe_message_box(self, QMessageBox.Icon.Warning, "Failed to open the file", str(e))

    def _delete_message(self, msg: dict):
        target_id = self.active_peer_id
        if not target_id or not self.history.remove(target_id, msg):
            return
        self.rendered_msg_count[target_id] = max(0, self.rendered_msg_count.get(target_id, 0) - 1)
        self._render_chat_history(target_id, keep_loaded=True)

    def _load_history(self, target_id: str):
        if hasattr(self.history, "set_active_peer"):
            self.history.set_active_peer(target_id)
        self.history.load(target_id)
        changed = False
        for m in self.history.messages(target_id):
            if "file_state" not in m or m.get("transfer_id") in self._file_transfers:
                continue
            state = m.get("file_state")
            if state in ("queued", "waiting", "transferring", "reconnecting"):
                changes = {"file_state": "failed"}
                if m.get("status") == "pending":
                    changes["status"] = "failed"
                self.history.update_message(target_id, m, changes, persist=False)
                changed = True
            elif state == "offered":
                self.history.update_message(target_id, m, {"file_state": "expired"}, persist=False)
                changed = True
        if changed:
            self.history.save(target_id)
