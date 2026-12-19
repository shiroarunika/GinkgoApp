"""Polling Fixed Group: anggota mengirim permintaan ke Admin, Admin menyebarkan hasil resmi."""
import uuid

from PySide6.QtCore import QTimer

from ..dialogs import ListDialog
from ..poll_widgets import CreatePollDialog, clean_choices, clean_poll


POLL_ACK_TIMEOUT_MS = 5000   # tanpa balasan Admin selama ini, bubble dikembalikan


class PollMixin:
    def _pending_polls(self) -> dict:
        """req_id -> {gid, poll_id, choices} yang belum di-ACK Admin."""
        if not hasattr(self, "_poll_pending"):
            self._poll_pending = {}
        return self._poll_pending

    def _pending_choices(self, gid, poll_id):
        for item in self._pending_polls().values():
            if item["gid"] == gid and item["poll_id"] == poll_id and item["choices"] is not None:
                return item["choices"]
        return None

    def _poll_group(self, gid):
        info = self.active_groups.get(gid)
        return info if info and info.get("group_type") == "fixed" and info.get("admin_id") else None

    def _poll_online(self, gid) -> bool:
        info = self._poll_group(gid)
        if not info:
            return False
        if info["admin_id"] == self.net.my_id:
            return True
        return (self.net.get_peers().get(info["admin_id"]) or {}).get("status") == "online"

    def _find_poll(self, gid, poll_id):
        for msg in self.history.messages(gid):
            if msg.get("type") == "poll" and msg.get("poll", {}).get("id") == poll_id:
                return msg
        return None

    def _poll_view(self, gid, poll_id) -> tuple:
        """Data tampilan bubble: (my_id, admin_online, pilihan_tertunda, jumlah_anggota)."""
        info = self.active_groups.get(gid) or {}
        return (self.net.my_id, self._poll_online(gid), self._pending_choices(gid, poll_id),
                len(info.get("members", ())))

    # ---- aksi dari UI
    def _open_create_poll(self):
        self._set_folder_mode(False)
        gid = self.active_peer_id
        if not self._poll_group(gid):
            return
        if not self._poll_online(gid):
            self._show_error("Admin is offline", "Polls can only be created while the group Admin is online.")
            return
        poll = CreatePollDialog(self.window()).exec()
        if poll and self._poll_group(gid) is not None:
            self._submit_poll(gid, "create", {"poll": poll})

    def _vote_poll(self, msg, choices):
        gid = self.active_peer_id
        poll_id = msg["poll"]["id"]
        # Satu permintaan per polling sampai ada ACK: klik tidak saling menimpa atau tiba terbalik.
        if self._poll_online(gid) and self._pending_choices(gid, poll_id) is None:
            self._submit_poll(gid, "vote", {"poll_id": poll_id, "choices": choices})
        # Ditunda: widget yang memicu klik ini akan diganti saat render ulang.
        QTimer.singleShot(0, self, lambda g=gid, p=poll_id: self._redraw_poll(g, p))

    def _submit_poll(self, gid, action, data):
        info = self._poll_group(gid)
        if not info:
            return
        admin_id = info["admin_id"]
        if admin_id == self.net.my_id:
            self._admin_handle_poll(gid, self.net.my_id, action, data)
            return
        req = uuid.uuid4().hex
        self._pending_polls()[req] = {"gid": gid, "poll_id": data.get("poll_id"), "choices": data.get("choices")}
        QTimer.singleShot(POLL_ACK_TIMEOUT_MS, self, lambda r=req: self._poll_timeout(r))
        self.net.send_group_poll(gid, [admin_id], action, dict(data, req=req))

    def _redraw_poll(self, gid, poll_id):
        """Perbarui satu bubble polling yang sedang tampil (kalau ada)."""
        if self.active_peer_id != gid:
            return
        bubble = self.bubble_by_msg_id.get(f"poll-{poll_id}")
        if bubble is not None:
            bubble.update_poll(self._poll_view(gid, poll_id))

    def _poll_timeout(self, req):
        item = self._pending_polls().pop(req, None)
        if item is None:          # sudah di-ACK
            return
        gid = item["gid"]
        self._redraw_poll(gid, item["poll_id"])
        if self.active_peer_id == gid:
            self._sync_polls(gid)     # kalau hanya ACK-nya yang hilang, hasil Admin menyusul lewat sini
        self._show_error("Poll not updated", "The Admin did not confirm your vote. It has been reverted."
                         if item["poll_id"] else "The Admin did not confirm your poll. Please create it again.")

    def _show_poll_votes(self, msg):
        poll = msg["poll"]
        rows = []
        for index, option in enumerate(poll["options"]):
            names = [self.username if v == self.net.my_id else self._peer_name(v)
                     for v, picks in poll["votes"].items() if index in picks]
            rows.append({"main": option, "note": ", ".join(names) or "No votes"})
        ListDialog(self.window(), poll["question"], rows, subtitle=f"{len(poll['votes'])} voted").exec()

    def _sync_polls(self, gid):
        """Minta hasil terbaru dari Admin (saat chat dibuka / Admin kembali online)."""
        info = self._poll_group(gid)
        if not info or info["admin_id"] == self.net.my_id or not self._poll_online(gid):
            return
        known = {m["poll"]["id"]: m["poll"]["rev"] for m in self.history.messages(gid) if m.get("type") == "poll"}
        self.net.send_group_poll(gid, [info["admin_id"]], "sync", {"known": known})

    def _refresh_poll_availability(self, peer_id):
        """Dipanggil saat status peer berubah: perbarui kunci/buka polling kalau dia Admin chat aktif."""
        gid = self.active_peer_id
        info = self._poll_group(gid)
        if not info or info["admin_id"] != peer_id:
            return
        online = self._poll_online(gid)
        state = (gid, online)
        prev = getattr(self, "_poll_admin_state", None)
        self._poll_admin_state = state
        # Selalu redraw ketika status berubah ATAU saat chat baru dibuka (prev != state),
        # dan sinkronisasi saat admin online.
        if state != prev or online:
            for msg in self.history.messages(gid):
                if msg.get("type") == "poll":
                    self._redraw_poll(gid, msg["poll"]["id"])
            if online:
                self._sync_polls(gid)

    # ---- paket masuk
    def _handle_group_poll(self, packet):
        gid, sender, action, data = (packet.get(k) for k in ("group_id", "id", "action", "data"))
        info = self._poll_group(gid)
        if not info or self._group_member(gid, sender) is None:
            return
        if action == "state":
            poll = clean_poll(data.get("poll"))
            if poll and sender == info["admin_id"]:         # hanya Admin yang boleh menetapkan hasil
                acked = self._pending_polls().pop(str(data.get("ack")), None)
                self._store_poll(gid, poll)
                if acked:
                    self._redraw_poll(gid, poll["id"])
        elif info["admin_id"] == self.net.my_id:
            self._admin_handle_poll(gid, sender, action, data)

    def _admin_handle_poll(self, gid, sender, action, data):
        others = [p for p in self.active_groups[gid]["members"] if p != self.net.my_id]
        if action == "sync":
            known = data.get("known") if isinstance(data.get("known"), dict) else {}
            for msg in self.history.messages(gid):
                if msg.get("type") == "poll" and known.get(msg["poll"]["id"]) != msg["poll"]["rev"]:
                    self.net.send_group_poll(gid, [sender], "state", {"poll": msg["poll"]})
            return
        if action == "create":
            poll = clean_poll(data.get("poll"))
            if not poll:
                return
            existing = self._find_poll(gid, poll["id"])
            if existing:
                self._send_poll_state(gid, sender, others, existing["poll"], data.get("req"))
                return
            poll.update(creator=sender, votes={}, rev=1)
        else:
            msg = self._find_poll(gid, data.get("poll_id"))
            if not msg:
                return
            old = msg["poll"]
            picks = clean_choices(data.get("choices"), len(old["options"]), old["multi"])
            votes = dict(old["votes"])
            votes.pop(sender, None)
            if picks:
                votes[sender] = picks
            poll = dict(old, votes=votes, rev=old["rev"] + 1)
        self._store_poll(gid, poll)
        self._send_poll_state(gid, sender, others, poll, data.get("req"))

    def _send_poll_state(self, gid, sender, others, poll, req):
        """Sebarkan hasil resmi; salinan untuk pengirim membawa ACK permintaannya."""
        rest = [p for p in others if p != sender]
        if rest:
            self.net.send_group_poll(gid, rest, "state", {"poll": poll})
        if sender != self.net.my_id:
            self.net.send_group_poll(gid, [sender], "state", {"poll": poll, "ack": req})

    def _store_poll(self, gid, poll):
        msg = self._find_poll(gid, poll["id"])
        if msg is None:
            mine = poll["creator"] == self.net.my_id
            name = self.username if mine else self._peer_name(poll["creator"])
            self._append_message(gid, name, "poll", poll["question"], is_me=mine, track_status=False,
                                 force_sender_id=None if mine else poll["creator"],
                                 msg_id=f"poll-{poll['id']}", extra={"poll": poll})
            if not mine:
                self._notify_new_message(gid, f"{name} in {self.active_groups[gid]['name']}",
                                         f"📊 {poll['question']}")
        elif poll["rev"] > msg["poll"]["rev"]:
            self.history.update_message(gid, msg, {"poll": poll})
            self._redraw_poll(gid, poll["id"])
