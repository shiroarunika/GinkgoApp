"""Manajemen transfer foto profil (permintaan, pengiriman, cooldown, dan pembersihan)."""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from config import reader as configreader
from data import userdata as userdata

from .ft_helpers import (PP_PUSH_WORKERS, PP_REQUEST_COOLDOWN, PP_SERVE_COOLDOWN,
                         PP_SERVE_WORKERS, remove_stale_profile_files)
from .sanitize import find_peer_photo
from .shared import MESSAGE_PORT, _send_framed_tcp, run_async


class ProfilePhotoManager:
    """Mengelola sinkronisasi foto profil antar peer dengan cooldown dan pool terpisah."""

    def __init__(self, ctx, peers, send_file_fn, send_file_to_ip_fn):
        self._ctx = ctx
        self._peers = peers
        self._send_file = send_file_fn
        self._send_file_to_ip = send_file_to_ip_fn
        self._pp_last_request = {}
        self._pp_checked = set()
        self._pp_retried_missing = set()
        self._pp_served = {}
        self._pp_lock = threading.Lock()
        self._pp_pool = ThreadPoolExecutor(max_workers=PP_SERVE_WORKERS, thread_name_prefix="pp-serve")
        self._pp_push_pool = ThreadPoolExecutor(max_workers=PP_PUSH_WORKERS, thread_name_prefix="pp-push")

    def stop(self):
        for pool in (self._pp_pool, self._pp_push_pool):
            pool.shutdown(wait=False, cancel_futures=True)

    def on_req_pp(self, packet, addr):
        sender_id = packet.get("id")
        path = configreader.my_pp_path
        if not path or not os.path.exists(path):
            return
        now = time.monotonic()
        with self._pp_lock:
            if now - self._pp_served.get(sender_id, -PP_SERVE_COOLDOWN) < PP_SERVE_COOLDOWN:
                return
            self._pp_served[sender_id] = now
        try:
            self._pp_pool.submit(self.serve_pp, addr[0], path, sender_id)
        except RuntimeError:
            pass

    def serve_pp(self, target_ip: str, path: str, peer_id=None):
        try:
            outcome = self._send_file_to_ip(target_ip, path, is_pp=True, peer_id=peer_id)
        except Exception as e:
            userdata.log(f"[WARN] Failed to send the profile photo to {target_ip}: {type(e).__name__}: {e}")
            return
        if outcome != "done":
            userdata.log(f"[WARN] Profile photo to {target_ip} was not delivered ({outcome}).")

    def request_pp(self, peer_id: str):
        ip = self._peers.reachable_ip(peer_id)
        if ip is None:
            return
        payload = {"type": "req_pp", "id": self._ctx.my_id}
        run_async(_send_framed_tcp, ip, MESSAGE_PORT, payload, 5.0, peer_id)

    def request_pp_if_stale(self, peer_id: str):
        now = time.monotonic()
        with self._pp_lock:
            if now - self._pp_last_request.get(peer_id, -PP_REQUEST_COOLDOWN) < PP_REQUEST_COOLDOWN:
                return
            self._pp_checked.add(peer_id)
            self._pp_last_request[peer_id] = now
        self.request_pp(peer_id)

    def retry_missing_pp_once(self, peer_id: str) -> bool:
        """Minta ulang foto profil peer maksimal 1x jika file fotonya belum ada di disk.
        Jika sudah pernah dicoba ulang (atau sudah ada), langsung diabaikan."""
        if not peer_id or find_peer_photo(peer_id):
            return False
        with self._pp_lock:
            if peer_id in self._pp_retried_missing:
                return False
            self._pp_retried_missing.add(peer_id)
            self._pp_last_request[peer_id] = time.monotonic()
        self.request_pp(peer_id)
        return True

    def broadcast_pp_update(self):
        path = configreader.my_pp_path
        if not path or not os.path.exists(path):
            return
        for peer_id, info in self._peers.snapshot().items():
            if info.get("blocked") or info.get("status") != "online":
                continue
            try:
                self._pp_push_pool.submit(self._send_file, peer_id, path, True)
            except RuntimeError:
                return

    def forget_peer(self, peer_id: str):
        with self._pp_lock:
            self._pp_checked.discard(peer_id)
            self._pp_retried_missing.discard(peer_id)
            self._pp_last_request.pop(peer_id, None)
            self._pp_served.pop(peer_id, None)
        remove_stale_profile_files(peer_id, keep_path="")
