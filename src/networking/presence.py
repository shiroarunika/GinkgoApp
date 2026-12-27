import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .sanitize import clean_str
from .shared import (MESSAGE_PORT, PING_TIMEOUT, PRESENCE_ACTIVE_INTERVAL,
                     PRESENCE_ACTIVE_MAX_INTERVAL, PRESENCE_ACTIVE_MIN_INTERVAL,
                     PRESENCE_FAIL_THRESHOLD, PRESENCE_INTERVAL,
                     PRESENCE_RETRY_DELAY, _send_framed_tcp, ip_reply_presence_enabled,
                     run_async, allow_ip_roaming)
from data import userdata as userdata


FOCUS_RECHECK_MIN_AGE = 12.0
PRESENCE_ACTIVITY_THROTTLE = 1.0


class PresenceService:
    def __init__(self, ctx, peers):
        self.ctx = ctx
        self.peers = peers
        self._active = None
        self._paused = False
        self._fails = {}
        self._waiters = {}
        self._waiters_lock = threading.Lock()
        self._checking = set()
        self._checking_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._last_check = {}
        self._last_activity = {}
        self._last_activity_mark = {}
        self._stable_checks = {}

    def start(self):
        self.ctx.spawn(self._loop)

    def message_handlers(self) -> dict:
        return {"pong": self.on_pong}

    def _active_interval(self, peer_id: str) -> float:
        with self._state_lock:
            stable = self._stable_checks.get(peer_id, 0)
        lo = float(PRESENCE_ACTIVE_MIN_INTERVAL)
        hi = max(lo, float(PRESENCE_ACTIVE_MAX_INTERVAL))
        if stable <= 0:
            return lo
        if stable == 1:
            return (lo + hi) * 0.5
        return hi

    def note_activity(self, peer_id: str, *, mark_online: bool = True):
        if not peer_id or peer_id == self.ctx.my_id:
            return
        now = time.monotonic()
        do_mark = False
        with self._state_lock:
            self._last_activity[peer_id] = now
            self._last_check[peer_id] = now
            if mark_online:
                last_mark = self._last_activity_mark.get(peer_id, 0.0)
                if now - last_mark >= PRESENCE_ACTIVITY_THROTTLE:
                    self._last_activity_mark[peer_id] = now
                    do_mark = True
        if do_mark:
            self._apply_replied(peer_id)

    def set_active_peer(self, peer_id):
        self._active = peer_id or None
        if self._active:
            with self._state_lock:
                self._stable_checks[self._active] = 0
        if self._active and self.ctx.running and not self._paused:
            run_async(self.check_peer, self._active)

    def set_paused(self, paused: bool):
        self._paused = bool(paused)
        if not self._paused:
            self.recheck_active()

    def recheck_active(self, min_age: float = FOCUS_RECHECK_MIN_AGE):
        peer_id = self._active
        if not peer_id or not self.ctx.running or self._paused:
            return
        with self._state_lock:
            last = self._last_check.get(peer_id)
        if last is not None and time.monotonic() - last < min_age:
            return
        run_async(self.check_peer, peer_id)

    def is_checking(self, peer_id) -> bool:
        with self._checking_lock:
            return peer_id in self._checking

    def _loop(self):
        while True:
            emergency = ip_reply_presence_enabled()
            wait_s = float(PRESENCE_INTERVAL if emergency else PRESENCE_ACTIVE_MIN_INTERVAL)
            try:
                if emergency:
                    self.check_now()
                else:
                    self._fails.clear()
                    active = self._active
                    if active and not self._paused:
                        interval = self._active_interval(active)
                        with self._state_lock:
                            last = self._last_check.get(active)
                        now = time.monotonic()
                        if last is None or now - last >= interval:
                            self.check_peer(active)
                            wait_s = self._active_interval(active)
                        else:
                            wait_s = max(0.5, interval - (now - last))
            except Exception as e:
                userdata.log_exception("Presence check failed", e, "WARN")
            if self.ctx.wait(wait_s):
                break

    def _ping(self, peer_id: str, ip: str) -> bool:
        nonce = uuid.uuid4().hex
        event = threading.Event()
        with self._waiters_lock:
            self._waiters[nonce] = (peer_id, ip, event)
        started = time.monotonic()
        try:
            payload = {"type": "ping", "id": self.ctx.my_id, "nonce": nonce}
            if not _send_framed_tcp(ip, MESSAGE_PORT, payload, timeout=PING_TIMEOUT, peer_id=peer_id):
                return False
            return event.wait(max(0.0, PING_TIMEOUT - (time.monotonic() - started)))
        finally:
            with self._waiters_lock:
                self._waiters.pop(nonce, None)

    def on_pong(self, packet, addr):
        nonce = clean_str(packet.get("nonce"), 64)
        with self._waiters_lock:
            waiter = self._waiters.get(nonce) if nonce else None
        if waiter is None:
            return
        peer_id, ip, event = waiter
        if packet.get("id") == peer_id and (addr[0] == ip or allow_ip_roaming()):
            event.set()

    def check_peer(self, peer_id: str):
        with self._checking_lock:
            if peer_id in self._checking:
                return
            self._checking.add(peer_id)
        try:
            prev_info = self.peers.get(peer_id)
            prev_status = (prev_info or {}).get("status")
            replied = False
            for attempt in range(PRESENCE_FAIL_THRESHOLD):
                info = self.peers.get(peer_id)
                ip = self.peers.reachable_ip(peer_id)
                if info is None or ip is None or peer_id == self.ctx.my_id:
                    return
                if self._ping(peer_id, ip):
                    replied = True
                    break
                if attempt + 1 < PRESENCE_FAIL_THRESHOLD and self.ctx.wait(PRESENCE_RETRY_DELAY):
                    return
            if replied:
                self._apply_replied(peer_id)
                new_status = "online"
            else:
                self._apply_failed(peer_id)
                new_status = "offline"
            with self._state_lock:
                if prev_status == new_status:
                    self._stable_checks[peer_id] = min(self._stable_checks.get(peer_id, 0) + 1, 10)
                else:
                    self._stable_checks[peer_id] = 0
        finally:
            with self._state_lock:
                self._last_check[peer_id] = time.monotonic()
            with self._checking_lock:
                self._checking.discard(peer_id)

    def check_now(self):
        targets = {pid: info["ip"] for pid, info in self.peers.snapshot().items()
                   if info.get("ip") and pid != self.ctx.my_id and not info.get("blocked")
                   and info.get("ip_state") != "expired"}
        if not targets:
            return
        with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
            futures = {pid: pool.submit(self._ping, pid, ip) for pid, ip in targets.items()}
            results = {pid: fut.result() for pid, fut in futures.items()}
        for peer_id, replied in results.items():
            if replied:
                self._fails.pop(peer_id, None)
                self._apply_replied(peer_id)
            else:
                fails = self._fails.get(peer_id, 0) + 1
                self._fails[peer_id] = fails
                if fails >= PRESENCE_FAIL_THRESHOLD:
                    self._apply_failed(peer_id)

    def _apply_replied(self, peer_id: str):
        callbacks = self.ctx.callbacks
        info = self.peers.get(peer_id)
        if info is None or info.get("blocked"):
            return
        username = info.get("username") or peer_id
        ip = info.get("ip") or ""
        if not ip:
            return
        _info, _new, was_offline, _changed = self.peers.mark_seen(peer_id, username, ip)
        if was_offline:
            self.peers.save()
            if callbacks.on_peer_status_changed:
                callbacks.on_peer_status_changed(peer_id, "online")

    def _apply_failed(self, peer_id: str):
        if self.peers.mark_offline(peer_id):
            self.peers.save()
            callback = self.ctx.callbacks.on_peer_left
            if callback:
                callback(peer_id)
