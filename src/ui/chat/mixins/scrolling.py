"""Posisi scroll dan lazy-load pesan lama.

Prinsip: posisi scroll TIDAK diatur dengan timer tetap (30 ms) karena layout Qt
baru final beberapa event-loop kemudian (makin banyak bubble dan gambar, makin
lama). Sebagai gantinya, selama jendela "settle" (default 300 ms) setiap kali
rentang scroll berubah posisi dihitung ulang setelah layout selesai. Aksi scroll
dari user langsung melepas penjagaan (lihat chat/scroll.py)."""
from PySide6.QtWidgets import QMessageBox
from PySide6.QtCore import QTimer

from appearance import theme

from ..datechip import DateChip, day_of


class ScrollingMixin:
    """Posisi scroll dan lazy-load pesan lama.

    Mixin untuk LanChatUI: memakai state (self.net, self.history, dst.) yang dibuat di
    LanChatUI.__init__.
    """

    # ------------------------------------------------------------------
    # LAZY LOAD

    def _update_load_more_row(self, target_id: str = None):
        target_id = target_id or self.active_peer_id
        remaining = 0
        if target_id:
            total = self.history.cached_message_count(target_id)
            remaining = total - self.rendered_msg_count.get(target_id, 0)
        if remaining > 0:
            self.load_more_btn.setText("↑  Load older messages")
            self.load_more_btn.setEnabled(True)
            self.load_more_row.show()
        else:
            self.load_more_row.hide()

    def _on_chat_scroll_changed(self, value: int):
        if value > 20 or self.is_loading_older or self.scroll_manager.is_settling:
            return  # jangan auto-load selagi posisi masih diatur kode
        target_id = self.active_peer_id
        if not target_id:
            return
        total = self.history.cached_message_count(target_id)
        if self.rendered_msg_count.get(target_id, self.BATCH_SIZE) < total:
            self._load_older_messages()

    def _load_older_messages(self, to_count: int = None):
        """Muat batch pesan lebih lama di ATAS bubble yang ada. to_count (opsional):
        paksa minimal sekian pesan terender dari belakang (dipakai klik kutipan)."""
        target_id = self.active_peer_id
        if not target_id or self.is_loading_older:
            return

        messages = self.history.cached_messages(target_id)
        total = len(messages)
        current = self.rendered_msg_count.get(target_id, self.BATCH_SIZE)
        if current >= total:
            self.load_more_row.hide()
            return

        self.is_loading_older = True
        self.load_more_btn.setEnabled(False)
        self.load_more_btn.setText("Loading...")
        started_scroll = False
        updates_paused = False
        try:
            # Jangkar: bubble teratas yang sudah tampil + jaraknya dari tepi atas viewport.
            # Penanda tanggal di paling atas dilewati: bisa dibuang di bawah, jadi bukan jangkar.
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

            # Penanda di atas bubble teratas lama dibuang kalau batch lama berakhir di hari yang sama
            # (batch lama sudah membawa penandanya sendiri di bagian atas).
            last_old_day = day_of(older_batch[-1]) if older_batch else None
            drop_top_chip = (top_chip is not None and last_old_day is not None
                             and last_old_day == day_of(messages[total - current]))

            # Bekukan repaint selama penyisipan + penataan posisi supaya tidak ada
            # frame antara (konten bergeser dulu, baru dikoreksi = terlihat loncat).
            self.chat_scroll.setUpdatesEnabled(False)
            updates_paused = True
            insert_at = self.BUBBLE_START_INDEX
            for msg, show_name, day_text in self._iter_with_days(older_batch, target_id):
                if day_text:
                    self._add_day_chip(day_text, insert_index=insert_at)
                    insert_at += 1
                self._create_bubble(msg, show_name, insert_index=insert_at)
                insert_at += 1
            if drop_top_chip:
                self.chat_layout.removeWidget(top_chip)
                top_chip.setParent(None)
                top_chip.deleteLater()
            self.chat_layout.activate()  # hitung geometri final sekarang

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
                # Antrian timer FIFO: dijalankan setelah _apply pertama milik begin().
                QTimer.singleShot(0, self, lambda: self.chat_scroll.setUpdatesEnabled(True))

    def _scroll_to_message(self, msg_id: str):
        """Scroll ke bubble pesan asli yang di-quote. Kalau pesan itu belum
        terender (masih di batch lama), muat dulu sampai pesan itu ikut terender."""
        target_id = self.active_peer_id
        widget = self.bubble_by_msg_id.get(msg_id) if msg_id else None

        if widget is None and target_id and msg_id:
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

        orig_prop = widget.property("_quote_orig_ss")
        if orig_prop is None:
            orig_prop = widget.styleSheet()
            widget.setProperty("_quote_orig_ss", orig_prop)
        seq = int(widget.property("_quote_hl_seq") or 0) + 1
        widget.setProperty("_quote_hl_seq", seq)
        widget.setStyleSheet(orig_prop + f" background-color: {theme.highlight.quoted_message};")

        def restore(w=widget, s=seq, orig=orig_prop):
            try:
                if int(w.property("_quote_hl_seq") or 0) == s:
                    w.setStyleSheet(orig)
                    w.setProperty("_quote_orig_ss", None)
            except RuntimeError:
                pass  # bubble sudah dihapus (chat berpindah / render ulang)

        QTimer.singleShot(800, widget, restore)

    # ------------------------------------------------------------------
    # POSISI SCROLL

    def _on_scroll_settle_end(self):
        self.is_loading_older = False
        self._update_load_more_row()

    def _on_user_scroll_release(self):
        self.is_loading_older = False
        self._update_load_more_row()
