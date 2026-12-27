from PySide6.QtWidgets import QMessageBox
from PySide6.QtCore import QTimer

from data.handled_log import log_handled as _log_handled

from appearance import qcolor_text, theme

from ..datechip import DateChip, day_of

JUMP_TO_PRESENT_THRESHOLD_PX = 120


class ScrollingMixin:

    def _update_load_more_row(self, target_id: str = None):
        target_id = target_id or self.active_peer_id
        remaining = 0
        if target_id:
            total = (self.history.total_message_count(target_id)
                     if hasattr(self.history, "total_message_count")
                     else self.history.cached_message_count(target_id))
            remaining = total - self.rendered_msg_count.get(target_id, 0)
        if remaining > 0:
            self.load_more_btn.setText("↑  Load older messages")
            self.load_more_btn.setEnabled(True)
            self.load_more_row.show()
        else:
            self.load_more_row.hide()

    def _on_chat_scroll_changed(self, value: int):
        self._update_jump_to_present()
        if (value > 20 or self.is_loading_older or self.scroll_manager.is_settling
                or getattr(self, "_in_jump_window", False)):
            return
        target_id = self.active_peer_id
        if not target_id:
            return
        total = (self.history.total_message_count(target_id)
                 if hasattr(self.history, "total_message_count")
                 else self.history.cached_message_count(target_id))
        if self.rendered_msg_count.get(target_id, self.BATCH_SIZE) < total:
            self._load_older_messages()

    def _load_older_messages(self, to_count: int = None):
        target_id = self.active_peer_id
        if not target_id or self.is_loading_older:
            return

        current = self.rendered_msg_count.get(target_id, self.BATCH_SIZE)
        want_total = max(to_count or 0, current + self.BATCH_SIZE)
        cached_len = self.history.cached_message_count(target_id)
        if want_total > cached_len and hasattr(self.history, "load_older"):
            self.history.load_older(target_id, limit=want_total - cached_len)

        messages = self.history.cached_messages(target_id)
        total = len(messages)
        if current >= total:
            self.load_more_row.hide()
            return

        self.is_loading_older = True
        self.load_more_btn.setEnabled(False)
        self.load_more_btn.setText("Loading...")
        started_scroll = False
        updates_paused = False
        try:
            bar = self.chat_scroll.verticalScrollBar()
            first_item = self.chat_layout.itemAt(self.BUBBLE_START_INDEX)
            first_widget = first_item.widget() if first_item else None
            top_chip = None
            anchor = first_widget
            if isinstance(first_widget, DateChip):
                top_chip = first_widget
                second = self.chat_layout.itemAt(self.BUBBLE_START_INDEX + 1)
                anchor = second.widget() if second else None
            offset = (anchor.y() - bar.value()) if anchor is not None else 0

            next_count = min(max(to_count or 0, current + self.BATCH_SIZE), total)
            older_batch = messages[total - next_count: total - current]
            self.rendered_msg_count[target_id] = next_count

            last_old_day = day_of(older_batch[-1]) if older_batch else None
            drop_top_chip = (top_chip is not None and last_old_day is not None
                             and last_old_day == day_of(messages[total - current]))

            self.chat_scroll.setUpdatesEnabled(False)
            updates_paused = True
            insert_at = self.BUBBLE_START_INDEX
            for group, show_name, day_text in self._iter_grouped_bubbles(older_batch, target_id):
                if day_text:
                    self._add_day_chip(day_text, insert_index=insert_at)
                    insert_at += 1
                if len(group) >= 2:
                    self._create_bubble(group[-1], show_name, insert_index=insert_at, album_msgs=group)
                else:
                    self._create_bubble(group[0], show_name, insert_index=insert_at)
                insert_at += 1
            if drop_top_chip:
                self.chat_layout.removeWidget(top_chip)
                top_chip.setParent(None)
                top_chip.deleteLater()
            self.chat_layout.activate()

            if anchor is not None:
                self.scroll_manager.begin(("anchor", anchor, offset), ms=600)
            else:
                self.scroll_manager.begin(("bottom",))
            started_scroll = True
        finally:
            if not started_scroll:
                self.is_loading_older = False
                self.load_more_btn.setEnabled(True)
                self.load_more_btn.setText("Load older messages")
            if updates_paused:
                QTimer.singleShot(0, self, lambda: self.chat_scroll.setUpdatesEnabled(True))

    def _render_jump_window(self, target_id: str, window_msgs: list, focus_msg_id: str):
        self._clear_bubbles()
        self.empty_state_label.hide()
        self.load_more_row.hide()
        self._in_jump_window = True

        for group, show_name, day_text in self._iter_grouped_bubbles(window_msgs, target_id):
            if day_text:
                self._add_day_chip(day_text)
            if len(group) >= 2:
                self._create_bubble(group[-1], show_name, album_msgs=group)
            else:
                self._create_bubble(group[0], show_name)

        self.chat_layout.activate()
        widget = self.bubble_by_msg_id.get(focus_msg_id) if focus_msg_id else None
        if widget is not None:
            self.scroll_manager.begin(("anchor", widget, 80))
        self._update_jump_to_present()
        return widget

    def _scroll_to_message(self, msg_id: str):
        target_id = self.active_peer_id
        widget = self.bubble_by_msg_id.get(msg_id) if msg_id else None

        if widget is None and target_id and msg_id:
            if hasattr(self.history, "load_window_around_message"):
                found, is_jump_window, win_msgs = self.history.load_window_around_message(
                    target_id, msg_id, before=15, after=15,
                )
                if found and is_jump_window and win_msgs:
                    widget = self._render_jump_window(target_id, win_msgs, msg_id)
                elif found:
                    messages = self.history.cached_messages(target_id)
                    idx = next((i for i, m in enumerate(messages) if m.get("msg_id") == msg_id), None)
                    if idx is not None:
                        self.is_loading_older = False
                        self._load_older_messages(to_count=(len(messages) - idx) + 5)
                        widget = self.bubble_by_msg_id.get(msg_id)
                        if widget is not None:
                            self.scroll_manager.begin(("anchor", widget, 80))
            else:
                messages = self.history.cached_messages(target_id)
                idx = next((i for i, m in enumerate(messages) if m.get("msg_id") == msg_id), None)
                if idx is not None:
                    self.is_loading_older = False
                    self._load_older_messages(to_count=(len(messages) - idx) + 5)
                    widget = self.bubble_by_msg_id.get(msg_id)
                    if widget is not None:
                        self.scroll_manager.begin(("anchor", widget, 80))

        if widget is None:
            QMessageBox.information(self, "Info", "The original message was not found (it may have been deleted).")
            return

        if not self.scroll_manager.is_settling:
            self.chat_scroll.ensureWidgetVisible(widget, ymargin=50)

        if getattr(widget, "album_msgs", None) and msg_id:
            in_grid = widget.highlight_album_image(msg_id)
            if not in_grid and hasattr(self, "_open_album_gallery"):
                album_snapshot = list(widget.album_msgs)
                QTimer.singleShot(
                    160, self,
                    lambda msgs=album_snapshot, mid=msg_id: self._open_album_gallery(msgs, mid),
                )

        orig_prop = widget.property("_quote_orig_ss")
        if orig_prop is None:
            orig_prop = widget.styleSheet()
            widget.setProperty("_quote_orig_ss", orig_prop)
        seq = int(widget.property("_quote_hl_seq") or 0) + 1
        widget.setProperty("_quote_hl_seq", seq)
        is_image_bubble = bool(getattr(widget, "album_msgs", None)) or (
            isinstance(getattr(widget, "msg", None), dict) and widget.msg.get("type") == "image"
        )
        if is_image_bubble:
            r, g, b, _a = qcolor_text(theme.highlight.quoted_message)
            hl_color = f"rgba({r}, {g}, {b}, 51)"
        else:
            hl_color = theme.highlight.quoted_message
        widget.setStyleSheet(orig_prop + f" background-color: {hl_color};")

        def restore(w=widget, s=seq, orig=orig_prop):
            try:
                if int(w.property("_quote_hl_seq") or 0) == s:
                    w.setStyleSheet(orig)
                    w.setProperty("_quote_orig_ss", None)
            except RuntimeError:
                _log_handled("[SCROLLING] _scroll_to_message | Could not restore quote style")

        QTimer.singleShot(800, widget, restore)

    def _sync_chat_right_margin(self):
        layout = getattr(self, "chat_layout", None)
        scroll = getattr(self, "chat_scroll", None)
        if layout is None or scroll is None:
            return
        bar = scroll.verticalScrollBar()
        has_slider = bar.maximum() > bar.minimum()
        target_right = 4 if has_slider else 10
        m = layout.contentsMargins()
        if m.right() != target_right:
            layout.setContentsMargins(m.left(), m.top(), target_right, m.bottom())

    def _on_chat_range_changed(self, _lo: int, _hi: int):
        self._sync_chat_right_margin()
        self._update_jump_to_present()

    def _update_jump_to_present(self):
        btn = getattr(self, "btn_jump_present", None)
        if btn is None:
            return
        if getattr(self, "_in_jump_window", False) and self.active_peer_id:
            btn.reposition()
            btn.fade_in()
            return
        if not self.active_peer_id or self.scroll_manager.wants_bottom:
            btn.fade_out()
            return
        bar = self.chat_scroll.verticalScrollBar()
        if bar.maximum() > 0 and (bar.maximum() - bar.value()) > JUMP_TO_PRESENT_THRESHOLD_PX:
            btn.reposition()
            btn.fade_in()
        else:
            btn.fade_out()

    def _jump_to_present(self):
        btn = getattr(self, "btn_jump_present", None)
        if btn is not None:
            btn.fade_out()
        if getattr(self, "_in_jump_window", False) and self.active_peer_id:
            self._in_jump_window = False
            self._render_chat_history(self.active_peer_id)
            return
        self.scroll_manager.begin_smooth_bottom()

    def _on_scroll_settle_end(self):
        self.is_loading_older = False
        self._update_load_more_row()
        self._update_jump_to_present()

    def _on_user_scroll_release(self):
        self.is_loading_older = False
        self._update_load_more_row()
        self._update_jump_to_present()
