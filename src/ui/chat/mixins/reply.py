"""Fitur balas/kutip pesan."""
import os
import uuid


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
        return {
            "msg_id": raw.get("msg_id", ""),
            "sender": display,
            "preview": raw.get("preview", ""),
            "sender_id": author_id,
            "sender_name": raw.get("sender_name", ""),
        }

    def _reply_to_wire(self, reply_target):
        """Bentuk reply_to yang dikirim lewat jaringan (tanpa nama relatif
        seperti 'Kamu', karena artinya berbeda di sisi penerima)."""
        if not reply_target:
            return None
        return {
            "msg_id": reply_target.get("msg_id", ""),
            "sender_id": reply_target.get("sender_id", ""),
            "sender_name": reply_target.get("sender_name", ""),
            "preview": reply_target.get("preview", ""),
        }

    # ------------------------------------------------------------------
    # PREVIEW BALASAN

    def _start_reply(self, msg: dict):
        sender = "You" if msg.get("is_me") else msg.get("sender", "Unknown")
        content = msg.get("content", "")
        preview = content if len(content) <= 60 else content[:57] + "..."
        if msg.get("type") == "image":
            preview = "[Gambar]"
        elif msg.get("type") == "file":
            preview = f"📎 {msg.get('file_name') or os.path.basename(content)}"

        is_me_msg = bool(msg.get("is_me"))
        self.reply_target = {
            "msg_id": msg.get("msg_id") or uuid.uuid4().hex,
            "sender": sender,                                   # nama tampilan lokal ("Kamu" / nama peer)
            "preview": preview,
            "sender_id": self.net.my_id if is_me_msg else (msg.get("force_id") or ""),
            "sender_name": self.username if is_me_msg else msg.get("sender", ""),
        }
        self.reply_preview_label.setText(f"Replying to {sender}: {preview}")
        self.reply_preview_bar.show()
        self.text_input.setFocus()

    def _cancel_reply(self):
        self.reply_target = None
        self.reply_preview_bar.hide()
