import threading
import time
import uuid

from data.handled_log import log_handled as _log_handled

from data import userdata as userdata

from .sanitize import MAX_ID_LEN, MAX_TEXT_LEN, clean_str, clean_text, sanitize_reply_to
from .shared import MESSAGE_PORT, _send_framed_tcp, run_async

INCOGNITO_PING_INTERVAL = 5.0
INCOGNITO_PING_TIMEOUT = 2.5
INCOGNITO_MAX_FAILS = 2
INCOGNITO_INVITE_TIMEOUT = 60.0
MAX_SESSION_ID_LEN = 48


class IncognitoService:

    def __init__(self, ctx, peers):
        self.ctx = ctx
        self.peers = peers
        self._lock = threading.Lock()
        self._session = None
        self._pong_lock = threading.Lock()
        self._pong_waiters = {}
        self._wake = threading.Event()

    def message_handlers(self) -> dict:
        return {
            "incognito_invite": self.on_invite,
            "incognito_accept": self.on_accept,
            "incognito_reject": self.on_reject,
            "incognito_message": self.on_message,
            "incognito_ping": self.on_ping,
            "incognito_pong": self.on_pong,
            "incognito_end": self.on_end,
        }

    def start(self):
        self._wake.clear()
        self.ctx.spawn(self._heartbeat_loop)

    def stop(self):
        with self._lock:
            sess = self._session
            self._session = None
        self._wake.set()
        self._clear_pong_waiters()
        if sess is not None:
            ip = self.peers.reachable_ip(sess["peer_id"])
            if ip:
                try:
                    _send_framed_tcp(
                        ip, MESSAGE_PORT,
                        {"type": "incognito_end", "id": self.ctx.my_id,
                         "session_id": sess["session_id"], "reason": "offline"},
                        timeout=1.5, peer_id=sess["peer_id"],
                    )
                except Exception:
                    _log_handled("[INCOGNITO] stop | Could not send offline notice")

    def _emit(self, event: dict):
        cb = self.ctx.callbacks.on_incognito_event
        if cb:
            try:
                cb(event)
            except Exception as e:
                userdata.log_exception("Callback on_incognito_event error", e, "ERROR")

    def _clear_pong_waiters(self):
        with self._pong_lock:
            for ev in self._pong_waiters.values():
                ev.set()
            self._pong_waiters.clear()

    def current_session(self):
        with self._lock:
            return dict(self._session) if self._session is not None else None

    def is_active_with(self, session_id: str, peer_id: str) -> bool:
        if not session_id or not peer_id:
            return False
        with self._lock:
            s = self._session
            return bool(s and s["state"] == "active"
                        and s["session_id"] == session_id and s["peer_id"] == peer_id)

    def _send_ctrl(self, peer_id: str, payload: dict, ip_override: str = None):
        ip = ip_override or self.peers.reachable_ip(peer_id)
        if not ip:
            return False
        return _send_framed_tcp(ip, MESSAGE_PORT, payload, timeout=5.0, peer_id=peer_id)

    def start_invite(self, peer_id: str):
        if not peer_id or peer_id == self.ctx.my_id:
            return None, "invalid_peer"
        ip = self.peers.reachable_ip(peer_id)
        if not ip:
            return None, "offline"
        with self._lock:
            if self._session is not None:
                return None, "busy"
            sid = uuid.uuid4().hex[:16]
            self._session = {
                "session_id": sid,
                "peer_id": peer_id,
                "state": "pending_out",
                "fails": 0,
                "created_at": time.monotonic(),
            }
        self._wake.set()

        def _deliver():
            ok = self._send_ctrl(peer_id, {
                "type": "incognito_invite",
                "id": self.ctx.my_id,
                "session_id": sid,
            }, ip_override=ip)
            if not ok:
                with self._lock:
                    if self._session and self._session["session_id"] == sid and self._session["state"] == "pending_out":
                        self._session = None
                        lost = True
                    else:
                        lost = False
                if lost:
                    self._emit({"event": "rejected", "session_id": sid, "peer_id": peer_id, "reason": "unreachable"})

        run_async(_deliver)
        return sid, ""

    def accept_invite(self, session_id: str) -> bool:
        with self._lock:
            s = self._session
            if not s or s["state"] != "pending_in" or s["session_id"] != session_id:
                return False
            s["state"] = "active"
            s["fails"] = 0
            peer_id = s["peer_id"]
        self._wake.set()
        run_async(self._send_ctrl, peer_id, {
            "type": "incognito_accept",
            "id": self.ctx.my_id,
            "session_id": session_id,
        })
        self._emit({"event": "started", "session_id": session_id, "peer_id": peer_id})
        return True

    def reject_invite(self, session_id: str, reason: str = "declined") -> bool:
        with self._lock:
            s = self._session
            if not s or s["state"] != "pending_in" or s["session_id"] != session_id:
                return False
            peer_id = s["peer_id"]
            self._session = None
        run_async(self._send_ctrl, peer_id, {
            "type": "incognito_reject",
            "id": self.ctx.my_id,
            "session_id": session_id,
            "reason": reason,
        })
        return True

    def end_session(self, session_id: str = None, reason: str = "ended", notify_peer: bool = True) -> bool:
        with self._lock:
            s = self._session
            if s is None:
                return False
            if session_id and s["session_id"] != session_id:
                return False
            self._session = None
            sid = s["session_id"]
            peer_id = s["peer_id"]
        self._wake.set()
        self._clear_pong_waiters()
        if notify_peer:
            run_async(self._send_ctrl, peer_id, {
                "type": "incognito_end",
                "id": self.ctx.my_id,
                "session_id": sid,
                "reason": reason,
            })
        self._emit({"event": "ended", "session_id": sid, "peer_id": peer_id, "reason": reason})
        return True

    def on_peer_offline(self, peer_id: str):
        if not peer_id:
            return
        with self._lock:
            s = self._session
            if not s or s["peer_id"] != peer_id:
                return
            sid = s["session_id"]
        self.end_session(sid, reason="offline", notify_peer=False)

    def on_network_lost(self):
        with self._lock:
            s = self._session
            if s is None:
                return
            sid = s["session_id"]
        self.end_session(sid, reason="offline", notify_peer=False)

    def send_message(self, session_id: str, text: str, msg_id: str = None, reply_to=None):
        with self._lock:
            s = self._session
            if not s or s["state"] != "active" or s["session_id"] != session_id:
                return None
            peer_id = s["peer_id"]
        mid = msg_id or uuid.uuid4().hex
        payload = {
            "type": "incognito_message",
            "id": self.ctx.my_id,
            "session_id": session_id,
            "msg_id": mid,
            "text": text,
        }
        clean_rt = sanitize_reply_to(reply_to)
        if clean_rt:
            payload["reply_to"] = clean_rt

        def _send():
            ok = self._send_ctrl(peer_id, payload)
            cb = self.ctx.callbacks.on_message_status
            if cb:
                try:
                    cb(mid, "delivered" if ok else "failed")
                except Exception as e:
                    userdata.log_exception("Callback on_message_status error", e, "ERROR")

        run_async(_send)
        return mid

    def on_invite(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        sid = clean_str(packet.get("session_id"), MAX_SESSION_ID_LEN)
        if not sender_id or not sid:
            return
        with self._lock:
            if self._session is not None:
                busy = True
            else:
                self._session = {
                    "session_id": sid,
                    "peer_id": sender_id,
                    "state": "pending_in",
                    "fails": 0,
                    "created_at": time.monotonic(),
                }
                busy = False
        if busy:
            run_async(self._send_ctrl, sender_id, {
                "type": "incognito_reject",
                "id": self.ctx.my_id,
                "session_id": sid,
                "reason": "busy",
            }, addr[0])
            return
        self._emit({"event": "invite", "session_id": sid, "peer_id": sender_id})

    def on_accept(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        sid = clean_str(packet.get("session_id"), MAX_SESSION_ID_LEN)
        if not sender_id or not sid:
            return
        with self._lock:
            s = self._session
            if not s or s["state"] != "pending_out" or s["session_id"] != sid or s["peer_id"] != sender_id:
                return
            s["state"] = "active"
            s["fails"] = 0
        self._wake.set()
        self._emit({"event": "started", "session_id": sid, "peer_id": sender_id})

    def on_reject(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        sid = clean_str(packet.get("session_id"), MAX_SESSION_ID_LEN)
        reason = clean_str(packet.get("reason"), 24) or "declined"
        if not sender_id or not sid:
            return
        with self._lock:
            s = self._session
            if not s or s["state"] != "pending_out" or s["session_id"] != sid or s["peer_id"] != sender_id:
                return
            self._session = None
        self._wake.set()
        self._emit({"event": "rejected", "session_id": sid, "peer_id": sender_id, "reason": reason})

    def on_message(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        sid = clean_str(packet.get("session_id"), MAX_SESSION_ID_LEN)
        text = clean_text(packet.get("text"), MAX_TEXT_LEN)
        if not sender_id or not sid or text is None:
            return
        if not self.is_active_with(sid, sender_id):
            run_async(self._send_ctrl, sender_id, {
                "type": "incognito_end",
                "id": self.ctx.my_id,
                "session_id": sid,
                "reason": "ended",
            }, addr[0])
            return
        mid = clean_str(packet.get("msg_id"), MAX_ID_LEN) or uuid.uuid4().hex
        reply_to = sanitize_reply_to(packet.get("reply_to"))
        self._emit({
            "event": "message",
            "session_id": sid,
            "peer_id": sender_id,
            "msg_id": mid,
            "text": text,
            "reply_to": reply_to,
        })

    def on_ping(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        sid = clean_str(packet.get("session_id"), MAX_SESSION_ID_LEN)
        nonce = clean_str(packet.get("nonce"), 64)
        if not sender_id or not sid or not nonce:
            return
        if self.is_active_with(sid, sender_id):
            run_async(self._send_ctrl, sender_id, {
                "type": "incognito_pong",
                "id": self.ctx.my_id,
                "session_id": sid,
                "nonce": nonce,
            }, addr[0])
        else:
            run_async(self._send_ctrl, sender_id, {
                "type": "incognito_end",
                "id": self.ctx.my_id,
                "session_id": sid,
                "reason": "ended",
            }, addr[0])

    def on_pong(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        sid = clean_str(packet.get("session_id"), MAX_SESSION_ID_LEN)
        nonce = clean_str(packet.get("nonce"), 64)
        if not sender_id or not sid or not nonce:
            return
        if not self.is_active_with(sid, sender_id):
            return
        with self._pong_lock:
            ev = self._pong_waiters.get((sid, nonce))
        if ev is not None:
            ev.set()

    def on_end(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        sid = clean_str(packet.get("session_id"), MAX_SESSION_ID_LEN)
        reason = clean_str(packet.get("reason"), 24) or "ended"
        if not sender_id or not sid:
            return
        with self._lock:
            s = self._session
            if not s or s["session_id"] != sid or s["peer_id"] != sender_id:
                return
            self._session = None
        self._wake.set()
        self._clear_pong_waiters()
        self._emit({"event": "ended", "session_id": sid, "peer_id": sender_id, "reason": reason})

    def _ping_once(self, session_id: str, peer_id: str) -> bool:
        ip = self.peers.reachable_ip(peer_id)
        if not ip:
            return False
        nonce = uuid.uuid4().hex[:16]
        ev = threading.Event()
        key = (session_id, nonce)
        with self._pong_lock:
            self._pong_waiters[key] = ev
        try:
            ok = _send_framed_tcp(
                ip, MESSAGE_PORT,
                {"type": "incognito_ping", "id": self.ctx.my_id,
                 "session_id": session_id, "nonce": nonce},
                timeout=INCOGNITO_PING_TIMEOUT, peer_id=peer_id,
            )
            if not ok:
                return False
            return ev.wait(timeout=INCOGNITO_PING_TIMEOUT)
        finally:
            with self._pong_lock:
                self._pong_waiters.pop(key, None)

    def _heartbeat_loop(self):
        while self.ctx.running:
            sess = self.current_session()
            if sess is None:
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue

            if sess["state"] == "pending_out":
                if time.monotonic() - sess["created_at"] >= INCOGNITO_INVITE_TIMEOUT:
                    with self._lock:
                        cur = self._session
                        if cur and cur["session_id"] == sess["session_id"] and cur["state"] == "pending_out":
                            self._session = None
                            expired = True
                        else:
                            expired = False
                    if expired:
                        self._emit({
                            "event": "rejected",
                            "session_id": sess["session_id"],
                            "peer_id": sess["peer_id"],
                            "reason": "timeout",
                        })
                else:
                    self._wake.wait(timeout=1.0)
                    self._wake.clear()
                continue

            if sess["state"] != "active":
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue

            self._wake.wait(timeout=INCOGNITO_PING_INTERVAL)
            self._wake.clear()
            if not self.ctx.running:
                return
            cur = self.current_session()
            if not cur or cur["state"] != "active" or cur["session_id"] != sess["session_id"]:
                continue

            alive = self._ping_once(cur["session_id"], cur["peer_id"])
            if not self.ctx.running:
                return
            should_end = False
            with self._lock:
                live = self._session
                if not live or live["state"] != "active" or live["session_id"] != cur["session_id"]:
                    continue
                if alive:
                    live["fails"] = 0
                else:
                    live["fails"] += 1
                    userdata.log(f"[INFO] Incognito heartbeat failed ({live['fails']}/{INCOGNITO_MAX_FAILS}) "
                                 f"for peer {live['peer_id']!r}.")
                    if live["fails"] >= INCOGNITO_MAX_FAILS:
                        should_end = True
            if should_end:
                self.end_session(cur["session_id"], reason="offline", notify_peer=True)
