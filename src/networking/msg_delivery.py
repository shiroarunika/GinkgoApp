"""Antrean pengiriman per-peer (lane), pelacakan ACK, reaper timeout, dan delivery grup."""
import threading
import time
from collections import OrderedDict, deque

from data import userdata as userdata

from .sanitize import MAX_ID_LEN, clean_str
from .shared import MESSAGE_PORT, _send_framed_tcp

ACK_TIMEOUT_SECONDS = 8.0
MAX_SEND_ATTEMPTS = 2
LATE_ACK_GRACE_SECONDS = 120.0
ACK_REAPER_INTERVAL = 1.0
OFFLINE_BACKOFF_SECONDS = 15.0
GROUP_DELIVERY_KEEP = 500


class Outgoing:
    """Satu pesan keluar untuk SATU peer (kind: "private" | "multi")."""
    __slots__ = ("msg_id", "payload", "kind", "attempt")

    def __init__(self, msg_id: str, payload: dict, kind: str):
        self.msg_id, self.payload, self.kind, self.attempt = msg_id, payload, kind, 0


class PendingAck:
    __slots__ = ("ip", "sent", "item")

    def __init__(self, ip: str, sent: float, item: Outgoing):
        self.ip, self.sent, self.item = ip, sent, item


class DeliveryTracker:
    """Mengelola antrean pengiriman per peer, ACK/timeout, backoff offline, dan status grup."""

    def __init__(self, ctx, peers, submit_fn, private_pool, fanout_pool,
                 allow_roaming_fn, config_fn, lane_done_cb=None):
        self._ctx = ctx
        self._peers = peers
        self._submit = submit_fn
        self._private_pool = private_pool
        self._fanout_pool = fanout_pool
        self._allow_roaming = allow_roaming_fn
        self._config = config_fn
        self._lane_done_cb = lane_done_cb
        self._offline_until = {}
        self._offline_lock = threading.Lock()
        self.pending_acks = {}
        self.late_failed = OrderedDict()
        self._ack_lock = threading.Lock()
        self._lanes = {}
        self._lane_lock = threading.Lock()
        self._group_deliveries = OrderedDict()
        self._group_lock = threading.Lock()

    def pool_for(self, item: Outgoing):
        return self._private_pool if item.kind == "private" else self._fanout_pool

    def report_status(self, msg_id: str, status: str):
        callback = self._ctx.callbacks.on_message_status
        if callback:
            try:
                callback(msg_id, status)
            except Exception as e:
                userdata.log_exception("Callback on_message_status error", e, "ERROR")

    def is_backed_off(self, ip: str, now: float) -> bool:
        with self._offline_lock:
            until = self._offline_until.get(ip)
            if until is None:
                return False
            if now >= until:
                self._offline_until.pop(ip, None)
                return False
            return True

    def enqueue(self, peer_id: str, item: Outgoing) -> bool:
        first = None
        with self._lane_lock:
            lane = self._lanes.setdefault(peer_id, {"queue": deque(), "active": None})
            lane["queue"].append(item)
            if lane["active"] is None:
                first = lane["active"] = lane["queue"].popleft()
        if first is not None and not self._submit(self.pool_for(first), self.attempt, peer_id, first):
            self.lane_done(peer_id, first)
            return False
        return True

    def lane_done(self, peer_id: str, item: Outgoing):
        while True:
            nxt = None
            with self._lane_lock:
                lane = self._lanes.get(peer_id)
                if lane is None or lane["active"] is not item:
                    return
                if lane["queue"]:
                    nxt = lane["active"] = lane["queue"].popleft()
                else:
                    del self._lanes[peer_id]
                    return
            if self._submit(self.pool_for(nxt), self.attempt, peer_id, nxt):
                return
            if nxt.kind == "private":
                self.report_status(nxt.msg_id, "failed")
            else:
                self.group_member_result(nxt.msg_id, peer_id, "failed", "submit_failed")
            item = nxt

    def settle(self, peer_id: str, item: Outgoing, status: str, reason: str = ""):
        try:
            if item.kind == "private":
                self.report_status(item.msg_id, status)
            else:
                self.group_member_result(item.msg_id, peer_id, status, reason)
        finally:
            if self._lane_done_cb is not None:
                self._lane_done_cb(peer_id, item)
            else:
                self.lane_done(peer_id, item)

    def attempt(self, peer_id: str, item: Outgoing):
        if item.attempt == 0 and item.kind == "private":
            self.report_status(item.msg_id, "pending")
        ip = self._peers.reachable_ip(peer_id)
        if ip is None:
            self.settle(peer_id, item, "failed", "unreachable")
            return
        if item.kind == "multi" and item.attempt == 0 and self.is_backed_off(ip, time.monotonic()):
            self.settle(peer_id, item, "failed", "offline")
            return
        key = (item.msg_id, peer_id)
        pending = PendingAck(ip, time.monotonic(), item)
        with self._ack_lock:
            item.attempt += 1
            self.pending_acks[key] = pending
        if _send_framed_tcp(ip, MESSAGE_PORT, item.payload, peer_id=peer_id):
            with self._offline_lock:
                self._offline_until.pop(ip, None)
            return
        _, _, _, backoff_secs, _ = self._config()
        if item.kind == "multi" and backoff_secs > 0:
            with self._offline_lock:
                self._offline_until[ip] = time.monotonic() + backoff_secs
        with self._ack_lock:
            owned = self.pending_acks.get(key) is pending
            if owned:
                del self.pending_acks[key]
        if owned:
            self.settle(peer_id, item, "failed", "send_failed")

    def on_message_ack(self, packet, addr):
        msg_id = clean_str(packet.get("msg_id"), MAX_ID_LEN)
        if not msg_id:
            return
        peer_id = packet.get("id")
        key = (msg_id, peer_id)
        now = time.monotonic()
        _, _, late_grace, _, _ = self._config()
        entry = late = None
        with self._ack_lock:
            pending = self.pending_acks.get(key)
            if pending is not None:
                if pending.ip != addr[0] and not self._allow_roaming():
                    return
                del self.pending_acks[key]
                entry = pending
            else:
                late = self.late_failed.get(key)
                if (late is None or (late[0] != addr[0] and not self._allow_roaming())
                        or now - late[1] > late_grace):
                    return
                del self.late_failed[key]
        if entry is not None:
            self._ctx.note_peer_activity(peer_id)
            self.settle(peer_id, entry.item, "delivered")
        else:
            self._ctx.note_peer_activity(peer_id)
            self.apply_late_delivery(peer_id, late[2])

    def apply_late_delivery(self, peer_id: str, item: Outgoing):
        if item.kind == "private":
            self.report_status(item.msg_id, "delivered")
        else:
            self.group_member_result(item.msg_id, peer_id, "delivered")

    def ack_reaper(self):
        while self._ctx.running:
            if self._ctx.wait(ACK_REAPER_INTERVAL):
                return
            now = time.monotonic()
            ack_timeout, _, late_grace, _, _ = self._config()
            expired = []
            with self._ack_lock:
                for key, pending in list(self.pending_acks.items()):
                    if now - pending.sent >= ack_timeout:
                        del self.pending_acks[key]
                        expired.append((key, pending))
                while self.late_failed:
                    oldest_key, (_ip, at, _item) = next(iter(self.late_failed.items()))
                    if now - at <= late_grace and len(self.late_failed) <= 1024:
                        break
                    del self.late_failed[oldest_key]
            for (_msg_id, peer_id), pending in expired:
                try:
                    self.on_ack_timeout(peer_id, pending, now)
                except Exception as e:
                    userdata.log_exception("ACK timeout handling failed", e, "WARN")

    def on_ack_timeout(self, peer_id: str, pending: PendingAck, now: float):
        item = pending.item
        _, max_attempts, _, _, _ = self._config()
        if item.attempt < max_attempts:
            if self._submit(self.pool_for(item), self.attempt, peer_id, item):
                return
        with self._ack_lock:
            self.late_failed[(item.msg_id, peer_id)] = (pending.ip, now, item)
        self.settle(peer_id, item, "failed", "no_ack")

    def _delivery_event_locked(self, rec: dict, msg_id: str, peer_id: str) -> dict:
        members = rec["members"]
        delivered = sum(1 for m in members.values() if m["status"] == "delivered")
        pending = sum(1 for m in members.values() if m["status"] == "pending")
        m = members[peer_id]
        return {"msg_id": msg_id, "group_id": rec["group_id"], "id": peer_id, "status": m["status"],
                "reason": m["reason"], "delivered": delivered, "total": len(members), "pending": pending}

    def _emit_delivery(self, event: dict):
        callback = self._ctx.callbacks.on_group_delivery
        if callback:
            try:
                callback(event)
            except Exception as e:
                userdata.log_exception("Callback on_group_delivery error", e, "ERROR")

    def group_member_result(self, msg_id: str, peer_id: str, status: str, reason: str = ""):
        agg = None
        with self._group_lock:
            rec = self._group_deliveries.get(msg_id)
            if rec is None:
                return
            m = rec["members"].get(peer_id)
            if m is None or m["status"] == "delivered":
                return
            m["status"], m["reason"], m["ts"] = status, reason, time.time()
            event = self._delivery_event_locked(rec, msg_id, peer_id)
            if event["pending"] == 0:
                new_agg = "delivered" if event["delivered"] else "failed"
                if rec["agg"] != new_agg:
                    rec["agg"] = agg = new_agg
        self._emit_delivery(event)
        if agg:
            self.report_status(msg_id, agg)

    def get_group_delivery(self, msg_id: str):
        with self._group_lock:
            rec = self._group_deliveries.get(msg_id)
            if rec is None:
                return None
            members = [{"id": pid, "status": m["status"], "reason": m["reason"], "ts": m["ts"]}
                       for pid, m in rec["members"].items()]
            group_id = rec["group_id"]
        for m in members:
            m["username"] = (self._peers.get(m["id"]) or {}).get("username", "")
        delivered = sum(1 for m in members if m["status"] == "delivered")
        pending = sum(1 for m in members if m["status"] == "pending")
        return {"msg_id": msg_id, "group_id": group_id, "delivered": delivered, "total": len(members),
                "pending": pending, "members": members}

    def send_multi(self, msg_id: str, label: str, member_ids, payload: dict):
        targets = [pid for pid in dict.fromkeys(m for m in member_ids if isinstance(m, str))
                   if pid != self._ctx.my_id]
        if not targets:
            return
        now = time.time()
        members, runnable, failed_now = {}, [], []
        for pid in targets:
            info = self._peers.get(pid)
            if info is None:
                members[pid] = {"status": "failed", "reason": "unknown", "ts": now}
            elif info.get("blocked"):
                members[pid] = {"status": "failed", "reason": "blocked", "ts": now}
            else:
                members[pid] = {"status": "pending", "reason": "", "ts": now}
                runnable.append(pid)
                continue
            failed_now.append(pid)
        events = []
        _, _, _, _, keep = self._config()
        with self._group_lock:
            rec = {"group_id": label, "members": members, "agg": None, "created": now}
            self._group_deliveries[msg_id] = rec
            self._group_deliveries.move_to_end(msg_id)
            while len(self._group_deliveries) > keep:
                self._group_deliveries.popitem(last=False)
            for pid in failed_now:
                events.append(self._delivery_event_locked(rec, msg_id, pid))
            all_failed = not runnable
            if all_failed:
                rec["agg"] = "failed"
        self.report_status(msg_id, "pending")
        for event in events:
            self._emit_delivery(event)
        if all_failed:
            self.report_status(msg_id, "failed")
            return
        for pid in runnable:
            item = Outgoing(msg_id, payload, "multi")
            if not self.enqueue(pid, item):
                self.group_member_result(msg_id, pid, "failed", "shutdown")

    def send_one(self, peer_id: str, ip: str, payload: dict):
        ok = _send_framed_tcp(ip, MESSAGE_PORT, payload, peer_id=peer_id)
        _, _, _, backoff_secs, _ = self._config()
        with self._offline_lock:
            if ok:
                self._offline_until.pop(ip, None)
            elif backoff_secs > 0:
                self._offline_until[ip] = time.monotonic() + backoff_secs

    def send_control(self, member_ids, payload: dict):
        pairs, missing = self._peers.resolve_targets(member_ids, exclude_id=self._ctx.my_id)
        if missing:
            userdata.log(f"[WARN] {len(missing)} group member(s) have no known IP, skipped.")
        for peer_id, ip in pairs:
            if ip == self._ctx.local_ip:
                continue
            self._submit(self._fanout_pool, self.send_one, peer_id, ip, payload)
