"""Fitur balas/kutip dan teruskan (forward) pesan."""
import os

from PySide6.QtWidgets import QMessageBox

from networking.sanitize import MAX_TEXT_LEN

from ..bubble import ChatBubble
from ..create_group_dialog import ForwardMessageDialog
from ..helpers import safe_message_box


class ReplyMixin:
    """Fitur balas/kutip pesan.

    Mixin untuk LanChatUI: memakai state (self.net, self.history, dst.) yang dibuat di
    LanChatUI.__init__.
    """

    # ------------------------------------------------------------------
    # BENTUK reply_to (jaringan <-> tampilan lokal)

    def _localize_reply_to(self, raw):
        """Ubah reply_to dari jaringan menjadi bentuk tampilan lokal. Kalau
        pesan yang dikutip ditulis oleh kita sendiri, nama tampil 'Kamu'."""
        if not raw:
            return None
        author_id = raw.get("sender_id", "")
        if author_id and author_id == self.net.my_id:
            display = "You"
        else:
            display = (
                self.net.get_peers().get(author_id, {}).get("username")
                or raw.get("sender_name")
                or "Unknown"
            )
        res = {
            "msg_id": raw.get("msg_id", ""),
            "sender": display,
            "preview": raw.get("preview", ""),
            "sender_id": author_id,
            "sender_name": raw.get("sender_name", ""),
        }
        if raw.get("forwarded"):
            res["forwarded"] = True
        return res

    def _reply_to_wire(self, reply_target):
        """Bentuk reply_to yang dikirim lewat jaringan (tanpa nama relatif
        seperti 'Kamu', karena artinya berbeda di sisi penerima)."""
        if not reply_target:
            return None
        wire = {
            "msg_id": reply_target.get("msg_id", ""),
            "sender_id": reply_target.get("sender_id", ""),
            "sender_name": reply_target.get("sender_name", ""),
            "preview": reply_target.get("preview", ""),
        }
        if reply_target.get("forwarded"):
            wire["forwarded"] = True
        return wire

    # ------------------------------------------------------------------
    # PREVIEW BALASAN

    def _start_reply(self, msg: dict):
        sender = "You" if msg.get("is_me") else msg.get("sender", "Unknown")
        content = " ".join(str(msg.get("content", "")).splitlines()).strip()
        preview = content if len(content) <= 60 else content[:57] + "..."
        msg_type = msg.get("type")
        if msg_type == "image":
            img_name = msg.get("file_name") or os.path.basename(content)
            preview = f"🖼️ {img_name}" if img_name else "[Image]"
        elif msg_type == "file":
            preview = f"📎 {msg.get('file_name') or os.path.basename(content)}"
        elif msg_type == "voice":
            preview = "[Voice message]"
        elif msg_type == "poll":
            poll_q = (msg.get("poll") or {}).get("question", "")
            preview = f"Poll: {poll_q}" if poll_q else "[Poll]"

        is_me_msg = bool(msg.get("is_me"))
        self.reply_target = {
            "msg_id": msg.get("msg_id") or "",
            "sender": sender,                                   # nama tampilan lokal ("Kamu" / nama peer)
            "preview": preview,
            "sender_id": self.net.my_id if is_me_msg else (msg.get("force_id") or ""),
            "sender_name": self.username if is_me_msg else msg.get("sender", ""),
        }
        if hasattr(self, "reply_preview_title"):
            self.reply_preview_title.setText(f"Reply to {sender}")
            self.reply_preview_label.setText(preview)
        else:
            self.reply_preview_label.setText(f"Replying to {sender}: {preview}")
        self.reply_preview_bar.show()
        self.text_input.setFocus()

    def _cancel_reply(self):
        self.reply_target = None
        self.reply_preview_bar.hide()

    # ------------------------------------------------------------------
    # TERUSKAN PESAN (FORWARD)

    def _build_forward_meta(self, msg: dict) -> dict:
        """Metadata forward (memakai skema reply_to dengan tanda forwarded=True)."""
        existing = msg.get("reply_to")
        if isinstance(existing, dict) and existing.get("forwarded"):
            author_id = existing.get("sender_id") or ""
            author_name = existing.get("sender_name") or existing.get("sender") or "Unknown"
            display = "You" if (author_id and author_id == self.net.my_id) else (existing.get("sender") or author_name)
        else:
            is_me_msg = bool(msg.get("is_me"))
            author_id = self.net.my_id if is_me_msg else (msg.get("force_id") or "")
            author_name = self.username if is_me_msg else (msg.get("sender") or "Unknown")
            display = "You" if is_me_msg else author_name
        return {
            "msg_id": "",
            "sender": display,
            "preview": "",
            "sender_id": author_id,
            "sender_name": author_name,
            "forwarded": True,
        }

    def _start_forward(self, msg: dict):
        """Buka dialog pilih peer (mirip broadcast) lalu teruskan pesan ke peer terpilih."""
        all_peers = self.net.get_peers() or {}
        peers = {pid: info for pid, info in all_peers.items() if not (info or {}).get("blocked")}
        if not peers:
            safe_message_box(
                self, QMessageBox.Icon.Information, "Forward Message",
                "There are no peers on the network to forward this message to yet.",
            )
            return
        selected = ForwardMessageDialog(self.window(), peers, avatar_fn=self.profile.get_pixmap).exec()
        if not selected:
            return
        self._forward_message_to_peers(msg, selected)

    def _forward_message_to_peers(self, msg: dict, peer_ids: list):
        msg_type = msg.get("type", "text")
        content = msg.get("content") or ""
        forward_meta = self._build_forward_meta(msg)

        if msg_type in ("image", "file"):
            if not content or not os.path.isfile(content):
                safe_message_box(
                    self, QMessageBox.Icon.Warning, "File not found",
                    "This file is no longer available on this computer.",
                )
                return

        for pid in peer_ids:
            if msg_type == "text":
                if content:
                    self._deliver_text(pid, content, forward_meta)
            elif msg_type == "image":
                self._send_images_now(pid, [content], image_reply=forward_meta)
            elif msg_type == "file" and not msg.get("is_folder"):
                self._send_non_image_file(
                    "private", content, target_id=pid,
                    is_voicenote=bool(msg.get("is_voice")),
                    reply_to=forward_meta,
                )

        if len(peer_ids) == 1 and getattr(self, "active_peer_id", None) != peer_ids[0]:
            self._open_chat_with(peer_ids[0])

    @staticmethod
    def _is_msg_forwardable(msg: dict) -> bool:
        if not isinstance(msg, dict):
            return False
        msg_type = msg.get("type", "text")
        if msg_type == "text":
            return bool(msg.get("content"))
        if msg_type == "image":
            return bool(msg.get("content")) and (msg.get("is_me") or msg.get("file_state", "done") == "done")
        if msg_type == "file" and not msg.get("is_folder"):
            return bool(msg.get("content")) and (msg.get("is_me") or msg.get("file_state", "done") == "done")
        return False

    def _build_combined_forward_meta(self, msgs: list) -> dict:
        """Metadata forward gabungan: kalau semua dari 1 pengirim pakai identitasnya,
        kalau beberapa pengirim digabung menjadi 'Alice, Bob'."""
        metas = [self._build_forward_meta(m) for m in msgs]
        if len(metas) == 1:
            return metas[0]
        seen = {}
        for meta in metas:
            key = meta.get("sender_id") or meta.get("sender_name") or meta.get("sender") or "Unknown"
            if key not in seen:
                seen[key] = meta
        if len(seen) == 1:
            return next(iter(seen.values()))
        displays = list(dict.fromkeys(m.get("sender") or "Unknown" for m in seen.values()))
        names = list(dict.fromkeys(m.get("sender_name") or m.get("sender") or "Unknown" for m in seen.values()))
        return {
            "msg_id": "",
            "sender": ", ".join(displays),
            "preview": "",
            "sender_id": "",
            "sender_name": ", ".join(names),
            "forwarded": True,
        }

    def _forward_messages_to_peers(self, msgs: list, peer_ids: list):
        """Teruskan beberapa pesan sekaligus:
        - Semua pesan teks digabung jadi 1 bubble chat dengan 'Forward from ...'
        - Semua gambar digabung ke dalam 1 album collapse dengan 'Forward from ...'
        - File lain diteruskan masing-masing dengan 'Forward from ...'"""
        text_msgs = [m for m in msgs if m.get("type", "text") == "text" and m.get("content")]
        image_msgs = [
            m for m in msgs
            if m.get("type") == "image" and m.get("content") and os.path.isfile(m["content"])
        ]
        file_msgs = [
            m for m in msgs
            if m.get("type") == "file" and not m.get("is_folder")
            and m.get("content") and os.path.isfile(m["content"])
        ]
        if not text_msgs and not image_msgs and not file_msgs:
            safe_message_box(
                self, QMessageBox.Icon.Warning, "Nothing to forward",
                "The selected message(s) cannot be forwarded or the files are no longer on this computer.",
            )
            return

        text_meta = self._build_combined_forward_meta(text_msgs) if text_msgs else None
        combined_text = "\n".join(str(m.get("content", "")) for m in text_msgs) if text_msgs else ""
        img_meta = self._build_combined_forward_meta(image_msgs) if image_msgs else None
        img_paths = [m["content"] for m in image_msgs]

        for pid in peer_ids:
            if combined_text:
                # Jaga batas MAX_TEXT_LEN agar pesan gabungan tidak terpotong di penerima.
                for start in range(0, len(combined_text), MAX_TEXT_LEN):
                    self._deliver_text(pid, combined_text[start:start + MAX_TEXT_LEN], text_meta)
            if img_paths:
                self._send_images_now(pid, img_paths, image_reply=img_meta)
            for fm in file_msgs:
                self._send_non_image_file(
                    "private", fm["content"], target_id=pid,
                    is_voicenote=bool(fm.get("is_voice")),
                    reply_to=self._build_forward_meta(fm),
                )

        if len(peer_ids) == 1 and getattr(self, "active_peer_id", None) != peer_ids[0]:
            self._open_chat_with(peer_ids[0])

    # ------------------------------------------------------------------
    # MODE SELEKSI BANYAK PESAN (MULTI-SELECT)

    def _chat_bubbles_in_order(self) -> list:
        bubbles = []
        layout = getattr(self, "chat_layout", None)
        if layout is None:
            return bubbles
        for i in range(self.BUBBLE_START_INDEX, layout.count()):
            item = layout.itemAt(i)
            w = item.widget() if item is not None else None
            if isinstance(w, ChatBubble):
                bubbles.append(w)
        return bubbles

    def _selected_bubbles_ordered(self) -> list:
        selected = getattr(self, "_selected_bubbles", None) or set()
        return [b for b in self._chat_bubbles_in_order() if b in selected]

    def _selected_messages_ordered(self) -> list:
        out = []
        for b in self._selected_bubbles_ordered():
            out.extend(b.all_messages())
        return out

    def _enter_selection_mode(self, initial_bubble=None):
        if not getattr(self, "active_peer_id", None):
            return
        if hasattr(self, "_close_chat_search"):
            self._close_chat_search(focus_input=False)
        self._selection_mode = True
        self._selected_bubbles = set()
        if initial_bubble is not None:
            self._selected_bubbles.add(initial_bubble)
        if hasattr(self, "chat_header"):
            self.chat_header.hide()
        if hasattr(self, "selection_header"):
            self.selection_header.show()
        self._sync_selection_ui()

    def _toggle_bubble_selection(self, bubble):
        if not getattr(self, "_selection_mode", False):
            self._enter_selection_mode(initial_bubble=bubble)
            return
        selected = self.__dict__.setdefault("_selected_bubbles", set())
        if bubble in selected:
            selected.discard(bubble)
        else:
            selected.add(bubble)
        if not selected:
            self._exit_selection_mode()
            return
        self._sync_selection_ui()

    def _exit_selection_mode(self):
        was_active = getattr(self, "_selection_mode", False)
        self._selection_mode = False
        self._selected_bubbles = set()
        for b in self._chat_bubbles_in_order():
            try:
                b.set_selection_state(False, False)
            except RuntimeError:
                pass
        if hasattr(self, "selection_header"):
            self.selection_header.hide()
        if was_active and getattr(self, "active_peer_id", None) and hasattr(self, "chat_header"):
            self.chat_header.show()

    def _sync_selection_ui(self):
        selected = getattr(self, "_selected_bubbles", None) or set()
        live_bubbles = self._chat_bubbles_in_order()
        selected.intersection_update(live_bubbles)
        for b in live_bubbles:
            b.set_selection_state(True, b in selected)
        msgs = self._selected_messages_ordered()
        if hasattr(self, "lbl_sel_count"):
            self.lbl_sel_count.setText(f"{len(msgs)} selected")
        if hasattr(self, "btn_sel_reply"):
            self.btn_sel_reply.setEnabled(len(selected) == 1 and len(msgs) >= 1)
        if hasattr(self, "btn_sel_forward"):
            self.btn_sel_forward.setEnabled(any(self._is_msg_forwardable(m) for m in msgs))
        if hasattr(self, "btn_sel_delete"):
            self.btn_sel_delete.setEnabled(len(msgs) > 0)

    def _selection_reply(self):
        msgs = self._selected_messages_ordered()
        if not msgs:
            return
        target_msg = msgs[-1]
        self._exit_selection_mode()
        self._start_reply(target_msg)

    def _selection_forward(self):
        msgs = [m for m in self._selected_messages_ordered() if self._is_msg_forwardable(m)]
        if not msgs:
            return
        all_peers = self.net.get_peers() or {}
        peers = {pid: info for pid, info in all_peers.items() if not (info or {}).get("blocked")}
        if not peers:
            safe_message_box(
                self, QMessageBox.Icon.Information, "Forward Message",
                "There are no peers on the network to forward this message to yet.",
            )
            return
        selected_peers = ForwardMessageDialog(self.window(), peers, avatar_fn=self.profile.get_pixmap).exec()
        if not selected_peers:
            return
        self._exit_selection_mode()
        self._forward_messages_to_peers(msgs, selected_peers)

    def _selection_delete(self):
        target_id = getattr(self, "active_peer_id", None)
        msgs = self._selected_messages_ordered()
        if not target_id or not msgs:
            return
        self._exit_selection_mode()
        removed = 0
        for m in msgs:
            if self.history.remove(target_id, m):
                removed += 1
        if removed:
            self.rendered_msg_count[target_id] = max(0, self.rendered_msg_count.get(target_id, 0) - removed)
            self._render_chat_history(target_id, keep_loaded=True)
