"""MessageService: listener TCP + dispatcher paket + kirim private/group/broadcast.

Service ini mengorkestrasi tiga komponen:
  - `MessageTransport` (`msg_transport.py`): socket listener, framing, batas koneksi, roaming.
  - `IncomingRouter` (`msg_incoming.py`): verifikasi pengirim, deduplikasi, dan handler paket masuk.
  - `DeliveryTracker` (`msg_delivery.py`): antrean pengiriman per peer, ACK/reaper, status grup.
"""
import uuid
from concurrent.futures import ThreadPoolExecutor

from data import userdata as userdata

from .msg_delivery import (ACK_REAPER_INTERVAL, ACK_TIMEOUT_SECONDS, GROUP_DELIVERY_KEEP,
                           LATE_ACK_GRACE_SECONDS, MAX_SEND_ATTEMPTS, OFFLINE_BACKOFF_SECONDS,
                           DeliveryTracker, Outgoing, PendingAck)
from .msg_incoming import (GROUP_SENDER_FIELD, INCOMING_DEDUP_MAX, INCOMING_DEDUP_SECONDS,
                           INTERACTION_TYPES, TYPING_MIN_INTERVAL, IncomingRouter)
from .msg_transport import (LISTEN_BACKLOG, LISTEN_MAX_ACCEPT_ERRORS, LISTEN_RETRY_MAX,
                            LISTEN_RETRY_MIN, ROAMING_FAIL_WINDOW, ROAMING_FAILS_PER_IP,
                            ROAMING_FAILS_TOTAL, ROAMING_MAX_FRAME, ROAMING_MAX_PARALLEL,
                            STALE_LOG_INTERVAL, MessageTransport, recv_exact_by)
from .peers import STATUS_ONLINE
from .sanitize import MAX_NAME_LEN, attach_reply_fields
from .shared import (MESSAGE_PORT, _send_framed_tcp, allow_ip_roaming,
                     require_signed_discovery)

PRIVATE_SEND_WORKERS = 8
FANOUT_SEND_WORKERS = 32
RECV_WORKERS = 32

_GROUP_SENDER_FIELD = GROUP_SENDER_FIELD
_INTERACTION_TYPES = INTERACTION_TYPES
_Outgoing = Outgoing
_PendingAck = PendingAck


class MessageService:
    def __init__(self, ctx, peers):
        self.ctx = ctx
        self.peers = peers
        self._private_pool = ThreadPoolExecutor(
            max_workers=PRIVATE_SEND_WORKERS, thread_name_prefix="msg-private")
        self._fanout_pool = ThreadPoolExecutor(
            max_workers=FANOUT_SEND_WORKERS, thread_name_prefix="msg-fanout")
        self._recv_pool = ThreadPoolExecutor(
            max_workers=RECV_WORKERS, thread_name_prefix="msg-recv")

        self._delivery = DeliveryTracker(
            ctx, peers,
            submit_fn=lambda pool, fn, *args: self._submit(pool, fn, *args),
            private_pool=self._private_pool,
            fanout_pool=self._fanout_pool,
            allow_roaming_fn=lambda: allow_ip_roaming(),
            config_fn=lambda: (ACK_TIMEOUT_SECONDS, MAX_SEND_ATTEMPTS,
                               LATE_ACK_GRACE_SECONDS, OFFLINE_BACKOFF_SECONDS,
                               GROUP_DELIVERY_KEEP),
            lane_done_cb=lambda pid, item: self._lane_done(pid, item),
        )
        self._incoming = IncomingRouter(
            ctx, peers,
            submit_fn=lambda pool, fn, *args: self._submit(pool, fn, *args),
            private_pool=self._private_pool,
            send_ack_fn=self._send_ack,
            send_pong_fn=self._send_pong,
            require_signed_fn=lambda: require_signed_discovery(),
            allow_roaming_fn=lambda: allow_ip_roaming(),
            dedup_config_fn=lambda: (INCOMING_DEDUP_SECONDS, INCOMING_DEDUP_MAX),
        )
        self._incoming.handlers.update({
            "message": self._incoming.on_message,
            "group_invite": self._incoming.on_group_invite,
            "group_message": self._incoming.on_group_message,
            "leave_group": self._incoming.on_group_leave,
            "group_kick": self._incoming.on_group_kick,
            "group_invite_request": self._incoming.on_group_invite_request,
            "message_ack": self._delivery.on_message_ack,
            "typing": self._incoming.on_typing,
            "ping": self._incoming.on_ping,
        })
        self._transport = MessageTransport(
            ctx, peers,
            submit_fn=lambda pool, fn, *args: self._submit(pool, fn, *args),
            recv_pool=self._recv_pool,
            on_packet=lambda packet, addr, authed_id: self._dispatch(packet, addr, authed_id),
            allow_roaming_fn=lambda: allow_ip_roaming(),
        )

    @property
    def _handlers(self):
        return self._incoming.handlers

    @property
    def _incoming_seen(self):
        return self._incoming.incoming_seen

    @property
    def _pending_acks(self):
        return self._delivery.pending_acks

    @property
    def _late_failed(self):
        return self._delivery.late_failed

    def register_handler(self, msg_type: str, handler):
        """Daftarkan penanganan untuk satu tipe paket. handler(packet, addr)."""
        self._incoming.register_handler(msg_type, handler)

    def start(self):
        self.ctx.spawn(self._transport.listen)
        self.ctx.spawn(self._delivery.ack_reaper)

    def stop(self):
        """Hentikan pool. Panggil dari proses shutdown aplikasi."""
        for pool in (self._private_pool, self._fanout_pool, self._recv_pool):
            pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _guarded(fn, *args):
        try:
            fn(*args)
        except Exception as e:
            userdata.log_exception("Error in the message worker", e, "ERROR")

    def _submit(self, pool, fn, *args) -> bool:
        try:
            pool.submit(self._guarded, fn, *args)
            return True
        except RuntimeError:
            return False

    # ------------------------------------------------------------------
    # Delegasi internal (dipakai unit test & hook)
    _recv_exact_by = staticmethod(recv_exact_by)

    def _open_packet(self, ip: str, data: bytes):
        return self._transport.open_packet(ip, data)

    def _dispatch(self, packet, addr, authed_id=None):
        return self._incoming.dispatch(packet, addr, authed_id)

    def _verify_sender(self, claimed, addr, msg_type: str, authed_id=None):
        return self._incoming.verify_sender(claimed, addr, msg_type, authed_id)

    def _begin_incoming(self, sender_id: str, msg_id: str) -> str:
        return self._incoming.begin_incoming(sender_id, msg_id)

    def _finish_incoming(self, sender_id: str, msg_id: str, delivered: bool):
        return self._incoming.finish_incoming(sender_id, msg_id, delivered)

    def _deliver_incoming(self, sender_id: str, msg_id, ip: str, deliver):
        return self._incoming.deliver_incoming(sender_id, msg_id, ip, deliver)

    def _on_message(self, packet, addr):
        return self._incoming.on_message(packet, addr)

    def _on_message_ack(self, packet, addr):
        return self._delivery.on_message_ack(packet, addr)

    def _on_typing(self, packet, addr):
        return self._incoming.on_typing(packet, addr)

    def _on_ping(self, packet, addr):
        return self._incoming.on_ping(packet, addr)

    def _on_group_invite(self, packet, addr):
        return self._incoming.on_group_invite(packet, addr)

    def _on_group_message(self, packet, addr):
        return self._incoming.on_group_message(packet, addr)

    def _on_group_leave(self, packet, addr):
        return self._incoming.on_group_leave(packet, addr)

    def _lane_done(self, peer_id: str, item: _Outgoing):
        return self._delivery.lane_done(peer_id, item)

    def _ack_reaper(self):
        return self._delivery.ack_reaper()

    def _on_ack_timeout(self, peer_id: str, pending: _PendingAck, now: float):
        return self._delivery.on_ack_timeout(peer_id, pending, now)

    def _send_ack(self, target_ip: str, msg_id: str, peer_id: str = None):
        _send_framed_tcp(target_ip, MESSAGE_PORT,
                         {"type": "message_ack", "id": self.ctx.my_id, "msg_id": msg_id}, peer_id=peer_id)

    def _send_pong(self, target_ip: str, nonce: str, peer_id: str = None):
        _send_framed_tcp(target_ip, MESSAGE_PORT,
                         {"type": "pong", "id": self.ctx.my_id, "nonce": nonce}, timeout=3.0, peer_id=peer_id)

    def _send_to_peer(self, peer_id: str, payload: dict, timeout: float = 5.0) -> bool:
        ip = self.peers.reachable_ip(peer_id)
        if ip is None:
            return False
        return _send_framed_tcp(ip, MESSAGE_PORT, payload, timeout=timeout, peer_id=peer_id)

    # ------------------------------------------------------------------
    # API Publik
    def send_typing(self, peer_id: str, active: bool):
        peer = self.peers.get(peer_id)
        if not peer or peer.get("blocked") or peer.get("status") != STATUS_ONLINE:
            return
        payload = {"type": "typing", "id": self.ctx.my_id, "state": "start" if active else "stop"}
        self._submit(self._private_pool, self._send_to_peer, peer_id, payload)

    def get_group_delivery(self, msg_id: str):
        return self._delivery.get_group_delivery(msg_id)

    def prepare_message_id(self, peer_id: str):
        if self.peers.get(peer_id) is None:
            return None
        return uuid.uuid4().hex

    def send_message(self, peer_id: str, text: str, msg_id: str = None, reply_to: dict = None, urgent: bool = False):
        if self.peers.get(peer_id) is None:
            return None
        if msg_id is None:
            msg_id = uuid.uuid4().hex
        payload = {"type": "message", "id": self.ctx.my_id, "text": text}
        if urgent:
            payload["urgent"] = True
        attach_reply_fields(payload, msg_id, reply_to)
        if not self._delivery.enqueue(peer_id, _Outgoing(msg_id, payload, "private")):
            return None
        return msg_id

    def _members_fingerprints(self, members_ids) -> dict:
        out = {}
        for pid in members_ids:
            if isinstance(pid, str) and pid != self.ctx.my_id:
                fp = self.peers.fingerprint_of(pid)
                if fp:
                    out[pid] = fp
        return out

    def send_group_invite(self, group_id: str, group_name: str, members_ids: list, target_ids: list = None,
                          group_type: str = "temporary", admin_id: str = "", settings: dict = None,
                          admin_hb_ts: float = 0.0, admin_hb_sig: str = ""):
        members_ids = list(dict.fromkeys(members_ids))
        targets = list(dict.fromkeys(target_ids)) if target_ids is not None else members_ids
        payload = {
            "type": "group_invite",
            "group_id": group_id,
            "group_name": group_name,
            "members_ids": members_ids,
            "sender_id": self.ctx.my_id,
            "group_type": "fixed" if group_type == "fixed" else "temporary",
        }
        if admin_id:
            payload["admin_id"] = admin_id
        if isinstance(settings, dict):
            payload["settings"] = settings
        if admin_hb_ts and admin_hb_sig:
            payload["admin_hb_ts"] = float(admin_hb_ts)
            payload["admin_hb_sig"] = admin_hb_sig
        fingerprints = self._members_fingerprints(members_ids)
        if fingerprints:
            payload["members_fp"] = fingerprints
        self._delivery.send_control(targets, payload)

    def send_control(self, target_ids: list, payload: dict):
        self._delivery.send_control(target_ids, payload)

    def send_group_kick(self, group_id: str, target_id: str, kicked_id: str):
        payload = {
            "type": "group_kick",
            "group_id": group_id,
            "id": self.ctx.my_id,
            "kicked_id": kicked_id,
        }
        self._delivery.send_control([target_id], payload)

    def send_group_invite_request(self, group_id: str, admin_id: str, new_member_ids: list):
        payload = {
            "type": "group_invite_request",
            "group_id": group_id,
            "id": self.ctx.my_id,
            "new_member_ids": list(dict.fromkeys(new_member_ids)),
        }
        self._delivery.send_control([admin_id], payload)

    def send_group_message(self, group_id: str, members_ids: list, text: str,
                           msg_id: str = None, reply_to: dict = None):
        msg_id = msg_id or uuid.uuid4().hex
        payload = {
            "type": "group_message",
            "group_id": group_id,
            "id": self.ctx.my_id,
            "text": text,
        }
        attach_reply_fields(payload, msg_id, reply_to)
        self._delivery.send_multi(msg_id, group_id, members_ids, payload)
        return msg_id

    def send_leave_group(self, group_id: str, members_ids: list):
        payload = {
            "type": "leave_group",
            "group_id": group_id,
            "id": self.ctx.my_id,
        }
        self._delivery.send_control(members_ids, payload)

    def send_broadcast_message(self, target_ips: list, text: str,
                               msg_id: str = None, reply_to: dict = None):
        msg_id = msg_id or uuid.uuid4().hex
        payload = {"type": "message", "id": self.ctx.my_id, "text": text}
        attach_reply_fields(payload, msg_id, reply_to)
        ids = []
        for ip in dict.fromkeys(target_ips):
            if ip == self.ctx.local_ip:
                continue
            peer_id = self.peers.peer_for_ip(ip)
            if peer_id is None:
                userdata.log(f"[WARN] Broadcast to {ip} skipped: no peer with a verified key at that IP.")
                continue
            ids.append(peer_id)
        self._delivery.send_multi(msg_id, "BROADCAST", ids, payload)
        return msg_id
