"""Reaksi emoji: satu reaksi per orang, tampil dulu, dikembalikan kalau tidak ada ACK."""
import uuid

from PySide6.QtCore import QTimer

from config import reader as configreader
from utils import notif_helper

from ..helpers import classify_target
from ..reaction_widgets import ReactionPanel, ReactionPill, is_known_emoji

REACTION_ACK_TIMEOUT_MS = 5000


class ReactionMixin:
    def _pending_reactions(self) -> dict:
        """req_id -> {target, msg_id, emoji, old, to, group_id, confirmers}."""
        if not hasattr(self, "_reaction_pending"):
            self._reaction_pending = {}
        return self._reaction_pending

    def _reaction_view(self, target_id, msg) -> dict:
        """{emoji: [nama]} termasuk pilihan kita yang masih menunggu ACK."""
        reactions = dict(msg.get("reactions") or {})
        for item in self._pending_reactions().values():
            if item["target"] == target_id and item["msg_id"] == msg.get("msg_id"):
                reactions[self.net.my_id] = item["emoji"]
        view = {}
        for peer_id, emoji in reactions.items():
            if emoji:
                name = self.username if peer_id == self.net.my_id else self._peer_name(peer_id)
                view.setdefault(emoji, []).append(name)
        return view

    def _redraw_reactions(self, target_id, msg_id):
        if self.active_peer_id != target_id:
            return
        bubble = self.bubble_by_msg_id.get(msg_id)
        msg = self.history.find_message(target_id, msg_id)
        if bubble is not None and msg is not None:
            try:
                bubble.set_reactions(self._reaction_view(target_id, msg))
            except RuntimeError:
                self.bubble_by_msg_id.pop(msg_id, None)

    # ---- UI
    def _open_reaction_picker(self, msg, anchor):
        target_id = self.active_peer_id
        pill = ReactionPill(self)
        pill.picked.connect(lambda e: self._react(target_id, msg, e))

        def open_panel():
            panel = ReactionPanel(self)
            panel.picked.connect(lambda e: self._react(target_id, msg, e))
            panel.popup_at(anchor)

        pill.expand.connect(lambda: QTimer.singleShot(0, self, open_panel))
        pill.popup_at(anchor)

    def _reaction_route(self, target_id, msg):
        """-> (penerima, group_id, siapa saja yang ACK-nya dianggap sah)."""
        kind = classify_target(target_id)
        peers = self.net.get_peers()
        if kind == "private":
            return [target_id], "", {target_id}
        if kind == "group":
            if target_id not in self.active_groups:
                return [], "", set()
            to = [p for p in self._members_for(kind, target_id) if p != self.net.my_id]
            author = msg.get("force_id")
            # Pesan orang lain: pembuatnya yang harus ACK (bila masih hadir di grup); kalau tidak hadir,
            # cukup salah satu anggota aktif agar tidak menunggu timeout 5 detik sia-sia.
            confirmers = set(to) if (msg.get("is_me") or author not in to) else {author}
            return to, target_id, confirmers
        if kind == "broadcast_custom" and target_id not in self.active_broadcasts:
            return [], "", set()
        members = set(self._members_for(kind, target_id))        # broadcast menyimpan IP
        to = [pid for pid, p in peers.items() if pid in members or p.get("ip") in members]
        return to, "", set(to)

    def _react(self, target_id, msg, emoji):
        msg_id = msg.get("msg_id")
        if any(i["msg_id"] == msg_id for i in self._pending_reactions().values()):
            return                                   # tunggu ACK yang sebelumnya dulu
        old = (msg.get("reactions") or {}).get(self.net.my_id, "")
        new = "" if emoji == old else emoji          # emoji yang sama = tarik reaksi
        to, group_id, confirmers = self._reaction_route(target_id, msg)
        if not to:
            self._toast_reaction_failed()
            return
        req = uuid.uuid4().hex
        self._pending_reactions()[req] = {"target": target_id, "msg_id": msg_id, "emoji": new, "old": old,
                                          "to": to, "group_id": group_id, "confirmers": confirmers}
        QTimer.singleShot(REACTION_ACK_TIMEOUT_MS, self, lambda r=req: self._reaction_timeout(r))
        self.net.send_reaction(to, {"group_id": group_id, "msg_id": msg_id, "emoji": new, "req": req})
        self._redraw_reactions(target_id, msg_id)

    def _reaction_timeout(self, req):
        item = self._pending_reactions().pop(req, None)
        if item is None:
            return
        # Sebagian penerima bisa saja sudah menerapkannya: minta mereka kembali ke reaksi lama.
        self.net.send_reaction(item["to"], {"group_id": item["group_id"], "msg_id": item["msg_id"],
                                            "emoji": item["old"]})
        self._redraw_reactions(item["target"], item["msg_id"])
        self._toast_reaction_failed()

    def _toast_reaction_failed(self):
        """Toast Windows tanpa suara, pengganti dialog yang harus ditutup."""
        notif_helper.show_toast("Failed to send reaction, reverted.", "",
                                enabled=configreader.notification_enabled, sound=False)

    # ---- paket masuk
    def _handle_reaction(self, packet):
        if not isinstance(packet, dict):
            return
        sender = packet.get("id")
        if not sender:
            return
        ack = packet.get("ack")
        if ack:
            item = self._pending_reactions().get(ack)
            if item and sender in item["confirmers"]:
                del self._pending_reactions()[ack]
                msg = self.history.find_message(item["target"], item["msg_id"])
                if msg is not None:
                    self._set_reaction(item["target"], msg, self.net.my_id, item["emoji"])
            return
        emoji = packet.get("emoji", "")
        msg_id = packet.get("msg_id", "")
        group_id = packet.get("group_id", "")
        req = packet.get("req", "")
        if not msg_id or not isinstance(emoji, str) or (emoji and not is_known_emoji(emoji)):
            return
        if group_id:
            if self._group_member(group_id, sender) is None:
                return
            candidates = [(group_id, True)]
        else:   # chat privat, atau balasan atas broadcast yang kita kirim (broadcast hanya cek cache RAM)
            candidates = [(sender, True)] + [(bid, False) for bid in self.active_broadcasts]
        for target_id, allow_disk in candidates:
            if allow_disk:
                msg = self.history.find_message(target_id, msg_id)
            else:
                msg = next((m for m in self.history.cached_messages(target_id) if m.get("msg_id") == msg_id), None)
            if msg is not None:
                self._set_reaction(target_id, msg, sender, emoji)
                if req:
                    self.net.send_reaction([sender], {"ack": req})
                return

    def _set_reaction(self, target_id, msg, peer_id, emoji):
        reactions = dict(msg.get("reactions") or {})
        reactions.pop(peer_id, None)
        if emoji:
            reactions[peer_id] = emoji
        self.history.update_message(target_id, msg, {"reactions": reactions})
        self._redraw_reactions(target_id, msg["msg_id"])
