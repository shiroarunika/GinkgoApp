"""Routing paket masuk, verifikasi pengirim, deduplikasi, dan handler paket bawaan."""
import threading
import time
from collections import OrderedDict

from data import userdata as userdata
from data.fixed_groups import sanitize_group_settings

from .sanitize import (MAX_GROUP_MEMBERS, MAX_ID_LEN, MAX_NAME_LEN, MAX_TEXT_LEN,
                       clean_finite_float, clean_group_id, clean_id_list, clean_str, clean_text,
                       sanitize_reply_to)

INCOMING_DEDUP_SECONDS = 1800.0
INCOMING_DEDUP_MAX = 8192
TYPING_MIN_INTERVAL = 1.0
TYPING_TTL_SECONDS = 15.0
TYPING_MAX_ENTRIES = 512

GROUP_SENDER_FIELD = {
    "group_invite": "sender_id",
    "group_check": "id",
    "group_ack": "id",
    "group_update": "id",
    "group_message": "id",
    "leave_group": "id",
    "group_kick": "id",
    "group_poll": "id",
    "reaction": "id",
    "group_invite_request": "id",
    "message": "id",
    "file_offer": "id",
    "file_accept": "id",
    "file_reject": "id",
    "file_request": "id",
    "file_result": "id",
    "req_pp": "id",
    "message_ack": "id",
    "call_invite": "id",
    "call_accept": "id",
    "call_reject": "id",
    "call_end": "id",
    "call_report": "id",
    "typing": "id",
    "ping": "id",
    "pong": "id",
}

INTERACTION_TYPES = frozenset({
    "message", "group_invite", "group_message", "file_offer", "file_request", "call_invite"
})


class IncomingRouter:
    """Memverifikasi pengirim, mendeduplikasi pesan masuk, dan men-dispatch ke handler."""

    def __init__(self, ctx, peers, submit_fn, private_pool, send_ack_fn, send_pong_fn,
                 require_signed_fn, allow_roaming_fn, dedup_config_fn):
        self._ctx = ctx
        self._peers = peers
        self._submit = submit_fn
        self._private_pool = private_pool
        self._send_ack = send_ack_fn
        self._send_pong = send_pong_fn
        self._require_signed = require_signed_fn
        self._allow_roaming = allow_roaming_fn
        self._dedup_config = dedup_config_fn
        self.handlers = {}
        self._incoming_busy = set()
        self.incoming_seen = OrderedDict()
        self._incoming_lock = threading.Lock()
        self._typing_last = {}
        self._typing_lock = threading.Lock()

    def register_handler(self, msg_type: str, handler):
        if msg_type in self.handlers:
            raise ValueError(f"A handler for packet type {msg_type!r} is already registered.")
        self.handlers[msg_type] = handler

    def emit_security(self, kind: str, peer_id: str):
        username = (self._peers.get(peer_id) or {}).get("username", "")
        self._ctx.emit_security(kind, peer_id, username)

    def apply_roaming(self, peer_id: str, ip: str):
        """Catat IP baru peer dan segarkan daftar kontak."""
        if not self._peers.roam(peer_id, ip):
            return
        callback = self._ctx.callbacks.on_peer_status_changed
        if callback:
            try:
                callback(peer_id, (self._peers.get(peer_id) or {}).get("status") or "unknown")
            except Exception as e:
                userdata.log_exception("Callback on_peer_status_changed error", e, "ERROR")

    def verify_sender(self, claimed, addr, msg_type: str, authed_id=None):
        """Return id pengirim yang terverifikasi, atau None jika paket harus dibuang."""
        if not isinstance(claimed, str) or not claimed or len(claimed) > MAX_ID_LEN:
            userdata.log(f"[WARN] Packet {msg_type} from {addr[0]} has no valid sender id, dropped.")
            return None
        if claimed == self._ctx.my_id:
            userdata.log(f"[WARN] Packet {msg_type} from {addr[0]} uses our own id, dropped.")
            return None
        peer = self._peers.get(claimed)
        if peer is None:
            userdata.log(f"[WARN] Packet {msg_type} from {addr[0]}: the sender is not known yet (discovery has not arrived), dropped.")
            return None
        if peer.get("blocked"):
            return None
        if self._require_signed() and peer.get("key_state") != "trusted":
            userdata.log(f"[WARN] Packet {msg_type} from {addr[0]}: peer {claimed!r} is not verified "
                         "(no Ed25519 signature) and require_signed_discovery is on, dropped.")
            return None
        moved = peer.get("ip") != addr[0] or peer.get("ip_state") == "expired"
        if moved and authed_id == claimed and self._allow_roaming():
            self.apply_roaming(claimed, addr[0])
        elif peer.get("ip") != addr[0]:
            userdata.log(f"[SECURITY] Packet {msg_type} claims to be from {claimed!r} (registered IP {peer.get('ip')}) "
                         f"but came from {addr[0]}, dropped.")
            self.emit_security("sender_mismatch", claimed)
            return None
        return claimed

    def dispatch(self, packet, addr, authed_id=None):
        if not isinstance(packet, dict):
            userdata.log(f"[WARN] Packet from {addr[0]} is not a JSON object, ignored.")
            return
        msg_type = packet.get("type")
        handler = self.handlers.get(msg_type)
        if handler is None:
            userdata.log(f"[WARN] Unknown message type from {addr[0]}: {msg_type!r}")
            return
        field = GROUP_SENDER_FIELD.get(msg_type)
        if field is not None:
            if authed_id is not None and packet.get(field) != authed_id:
                userdata.log(f"[SECURITY] Packet {msg_type} from {addr[0]} claims id {packet.get(field)!r} but "
                             f"was encrypted by {authed_id!r}, dropped.")
                self.emit_security("sender_mismatch", authed_id)
                return
            sender_id = self.verify_sender(packet.get(field), addr, msg_type, authed_id)
            if sender_id is None:
                return
            packet["id"] = sender_id
            if field == "sender_id":
                packet["sender_id"] = sender_id
            if msg_type not in ("message_ack", "call_end", "call_reject"):
                self._ctx.note_peer_activity(sender_id)
            if msg_type in INTERACTION_TYPES and not (msg_type == "file_offer" and packet.get("is_pp")):
                self._peers.mark_engaged([sender_id])
        handler(packet, addr)

    def begin_incoming(self, sender_id: str, msg_id: str) -> str:
        """'new', 'duplicate', atau 'busy' untuk anti-duplikat pesan masuk."""
        key = (sender_id, msg_id)
        now = time.monotonic()
        dedup_seconds, dedup_max = self._dedup_config()
        with self._incoming_lock:
            while self.incoming_seen:
                oldest_key, seen_at = next(iter(self.incoming_seen.items()))
                if now - seen_at <= dedup_seconds and len(self.incoming_seen) <= dedup_max:
                    break
                del self.incoming_seen[oldest_key]
            if key in self.incoming_seen:
                return "duplicate"
            if key in self._incoming_busy:
                return "busy"
            self._incoming_busy.add(key)
            return "new"

    def finish_incoming(self, sender_id: str, msg_id: str, delivered: bool):
        key = (sender_id, msg_id)
        with self._incoming_lock:
            self._incoming_busy.discard(key)
            if delivered:
                self.incoming_seen[key] = time.monotonic()

    def deliver_incoming(self, sender_id: str, msg_id, ip: str, deliver):
        """Serahkan pesan ke UI lalu kirim ACK (duplikat tetap di-ACK tanpa tampil ulang)."""
        if msg_id:
            state = self.begin_incoming(sender_id, msg_id)
            if state == "duplicate":
                self._submit(self._private_pool, self._send_ack, ip, msg_id, sender_id)
                return
            if state == "busy":
                return
        try:
            deliver()
        except BaseException:
            if msg_id:
                self.finish_incoming(sender_id, msg_id, False)
            raise
        if msg_id:
            self.finish_incoming(sender_id, msg_id, True)
            self._submit(self._private_pool, self._send_ack, ip, msg_id, sender_id)

    def on_message(self, packet, addr):
        sender_id = packet.get("id")
        text = clean_text(packet.get("text"), MAX_TEXT_LEN)
        if text is None:
            userdata.log(f"[WARN] Message from {addr[0]} has no valid text, dropped.")
            return
        msg_id = clean_str(packet.get("msg_id"), MAX_ID_LEN) or None
        reply_to = sanitize_reply_to(packet.get("reply_to"))
        urgent = bool(packet.get("urgent"))

        def deliver():
            callback = self._ctx.callbacks.on_message
            if callback:
                callback(sender_id, text, msg_id=msg_id, reply_to=reply_to, urgent=urgent)

        self.deliver_incoming(sender_id, msg_id, addr[0], deliver)

    def on_ping(self, packet, addr):
        nonce = clean_str(packet.get("nonce"), 64)
        if not nonce:
            return
        self._submit(self._private_pool, self._send_pong, addr[0], nonce, packet.get("id"))

    def _prune_typing_locked(self, now: float):
        """Buang entri typing yang sudah kedaluwarsa (mis. paket stop hilang)."""
        cutoff = now - TYPING_TTL_SECONDS
        stale = [pid for pid, ts in self._typing_last.items() if ts < cutoff]
        for pid in stale:
            del self._typing_last[pid]
        if len(self._typing_last) > TYPING_MAX_ENTRIES:
            excess = len(self._typing_last) - TYPING_MAX_ENTRIES
            oldest = sorted(self._typing_last.items(), key=lambda kv: kv[1])[:excess]
            for pid, _ in oldest:
                del self._typing_last[pid]

    def on_typing(self, packet, addr):
        callback = self._ctx.callbacks.on_typing
        state = packet.get("state")
        if callback is None or state not in ("start", "stop"):
            return
        sender_id = packet["id"]
        with self._typing_lock:
            if state == "start":
                now = time.monotonic()
                self._prune_typing_locked(now)
                if now - self._typing_last.get(sender_id, -TYPING_MIN_INTERVAL) < TYPING_MIN_INTERVAL:
                    return
                self._typing_last[sender_id] = now
            else:
                self._typing_last.pop(sender_id, None)
        callback(sender_id, state == "start")

    def on_group_invite(self, packet, addr):
        sender_id = packet["id"]
        group_id = clean_group_id(packet.get("group_id"))
        members_ids = clean_id_list(packet.get("members_ids"), MAX_GROUP_MEMBERS)
        if not group_id or not members_ids:
            userdata.log(f"[WARN] Group invitation from {addr[0]} is invalid (id/members), dropped.")
            return
        if sender_id not in members_ids:
            userdata.log(f"[WARN] Group invitation from {addr[0]}: the inviter is not a group member, dropped.")
            return
        if self._ctx.my_id not in members_ids:
            return
        for peer_id in self._peers.expect_fingerprints(sender_id, packet.get("members_fp")):
            userdata.log(f"[SECURITY] Group invitation from {sender_id!r}: the key we stored for {peer_id!r} differs "
                         "from the one the inviter vouched for.")
            self.emit_security("group_key_mismatch", peer_id)
        callback = self._ctx.callbacks.on_group_invite
        if callback:
            group_type = "fixed" if packet.get("group_type") == "fixed" else "temporary"
            admin_id = clean_str(packet.get("admin_id"), MAX_ID_LEN).strip()
            if group_type == "fixed" and not admin_id:
                admin_id = sender_id
            callback({
                "group_id": group_id,
                "group_name": clean_str(packet.get("group_name"), MAX_NAME_LEN).strip() or "Group",
                "members_ids": members_ids,
                "sender_id": sender_id,
                "group_type": group_type,
                "admin_id": admin_id,
                "settings": sanitize_group_settings(packet.get("settings")),
                "admin_hb_ts": clean_finite_float(packet.get("admin_hb_ts")),
                "admin_hb_sig": clean_str(packet.get("admin_hb_sig"), 256),
            })

    def on_group_message(self, packet, addr):
        group_id = clean_group_id(packet.get("group_id"))
        text = clean_text(packet.get("text"), MAX_TEXT_LEN)
        if not group_id or text is None:
            userdata.log(f"[WARN] Group message from {addr[0]} is invalid (group id/text), dropped.")
            return
        sender_id = packet["id"]
        msg_id = clean_str(packet.get("msg_id"), MAX_ID_LEN) or None
        reply_to = sanitize_reply_to(packet.get("reply_to"))

        def deliver():
            callback = self._ctx.callbacks.on_group_message
            if callback:
                callback({
                    "group_id": group_id,
                    "id": sender_id,
                    "text": text,
                    "msg_id": msg_id,
                    "reply_to": reply_to,
                })

        self.deliver_incoming(sender_id, msg_id, addr[0], deliver)

    def on_group_leave(self, packet, addr):
        group_id = clean_group_id(packet.get("group_id"))
        if not group_id:
            userdata.log(f"[WARN] Leave-group packet from {addr[0]} has no valid group id, dropped.")
            return
        callback = self._ctx.callbacks.on_group_leave
        if callback:
            callback({"group_id": group_id, "id": packet["id"]})

    def on_group_kick(self, packet, addr):
        group_id = clean_group_id(packet.get("group_id"))
        kicked_id = clean_str(packet.get("kicked_id"), MAX_ID_LEN).strip()
        if not group_id or not kicked_id:
            return
        callback = self._ctx.callbacks.on_group_kick
        if callback:
            callback({"group_id": group_id, "id": packet["id"], "kicked_id": kicked_id})

    def on_group_invite_request(self, packet, addr):
        group_id = clean_group_id(packet.get("group_id"))
        new_members = clean_id_list(packet.get("new_member_ids"), MAX_GROUP_MEMBERS)
        if not group_id or not new_members:
            return
        callback = self._ctx.callbacks.on_group_invite_request
        if callback:
            callback({"group_id": group_id, "id": packet["id"], "new_member_ids": new_members})
