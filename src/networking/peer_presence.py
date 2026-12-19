"""Manajemen status online/offline, IP, VPN, roaming, anti-banjir peer baru, dan idle_new."""
import time
from collections import deque

from data import userdata as userdata

from .peer_trust import AdmitResult, rejected
from .shared import (KEY_CONFLICT_RENOTIFY, MAX_PEERS, NEW_PEERS_GLOBAL, NEW_PEERS_PER_IP,
                     NEW_PEERS_PER_IP_WINDOW, is_lan_ip, is_vpn_ip)

STATUS_ONLINE = "online"
STATUS_OFFLINE = "offline"

IP_VERIFIED = "verified"
IP_EXPIRED = "expired"

IDLE_NEW = "idle_new"
MAX_REMEMBERED_REMOVALS = 512


def is_idle_new_entry(info: dict) -> bool:
    """Boleh dihapus otomatis: peer baru tanpa interaksi, tidak diblokir, tanpa pending key."""
    return bool(info.get(IDLE_NEW) and not info.get("blocked") and not info.get("_pending_key"))


def ip_change_locked(existing: dict, ip: str,
                     renotify_cooldown: float = KEY_CONFLICT_RENOTIFY,
                     invited: bool = False) -> AdmitResult:
    """Catat IP baru sebagai `_pending_ip`. Pemanggil memegang lock."""
    now = time.monotonic()
    previous = existing.get("_pending_ip")
    existing["_pending_ip"] = ip
    if invited:
        existing["_pending_invite_ip"] = ip
    else:
        existing.pop("_pending_invite_ip", None)
    notify = False
    if previous is None:
        existing["_pending_ip_notified"] = now
        notify = True
    elif now - existing.get("_pending_ip_notified", now) >= renotify_cooldown:
        existing["_pending_ip_notified"] = now
        notify = True
    return rejected("ip_changed", notify)


class PeerPresenceManager:
    """Mengelola status, IP/VPN, roaming, batas banjir peer baru, dan penghapusan idle_new."""

    def __init__(self, peers: dict, lock):
        self._peers = peers
        self._lock = lock
        self._new_by_ip = {}
        self._new_global = deque()
        self._auto_removed = {}
        self._invited_pending = {}
        self.lan_provider = None
        self.all_lan_provider = None

    def lan_info(self):
        """Ambil (local_ip, netmask) saat ini dari lan_provider."""
        provider = self.lan_provider
        if provider is None:
            return "", ""
        try:
            local_ip, netmask = provider()
            return local_ip or "", netmask or ""
        except Exception as e:
            userdata.log_ignored("lan_provider", e)
            return "", ""

    def _is_on_lan(self, ip, local_ip: str, netmask: str) -> bool:
        if is_lan_ip(ip, local_ip, netmask):
            return True
        provider = self.all_lan_provider
        if provider is not None and ip:
            try:
                return bool(provider(ip))
            except Exception:
                return False
        return False

    def observe_ip_locked(self, info: dict) -> bool:
        """Perbarui klasifikasi VPN peer. Pemanggil memegang lock."""
        local_ip, netmask = self.lan_info()
        ip, invite_ip = info.get("ip"), info.get("invite_ip")
        if self._is_on_lan(ip, local_ip, netmask):
            info.pop("invite_ip", None)
            vpn = False
        else:
            vpn = bool(invite_ip) or is_vpn_ip(ip, local_ip, netmask)
        changed = bool(info.get("vpn")) != vpn
        info["vpn"] = vpn
        return changed

    def mark_invited(self, peer_id: str, ip: str) -> tuple:
        """Tandai peer terhubung via invite token. Return (changed, should_save)."""
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None:
                self._invited_pending.pop(peer_id, None)
                while len(self._invited_pending) >= 64:
                    self._invited_pending.pop(next(iter(self._invited_pending)))
                self._invited_pending[peer_id] = ip
                return False, False
            info["invite_ip"] = ip
            changed = self.observe_ip_locked(info)
        return changed, True

    def view(self) -> dict:
        """Salinan semua peer untuk UI dengan `is_vpn` terhitung tanpa memodifikasi data tersimpan."""
        local_ip, netmask = self.lan_info()
        with self._lock:
            out = {}
            for pid, info in self._peers.items():
                item = dict(info)
                if self._is_on_lan(info.get("ip"), local_ip, netmask):
                    item["is_vpn"] = False
                elif info.get("status") == STATUS_ONLINE:
                    item["is_vpn"] = bool(info.get("invite_ip")) or is_vpn_ip(info.get("ip"), local_ip, netmask)
                else:
                    item["is_vpn"] = bool(info.get("vpn"))
                out[pid] = item
            return out

    def _resolve_locked(self, peer_ids, exclude_id, include_id: bool):
        """Helper bersama untuk resolve_ips dan resolve_targets. Pemanggil memegang lock."""
        found, missing = [], []
        for pid in dict.fromkeys(p for p in peer_ids if isinstance(p, str)):
            if pid == exclude_id:
                continue
            info = self._peers.get(pid) or {}
            if info.get("blocked"):
                continue
            ip = info.get("ip")
            if ip and info.get("ip_state") != IP_EXPIRED:
                found.append((pid, ip) if include_id else ip)
            else:
                missing.append(pid)
        return found, missing

    def resolve_ips(self, peer_ids, exclude_id=None):
        """Ubah daftar id peer menjadi (ips, missing_ids)."""
        with self._lock:
            return self._resolve_locked(peer_ids, exclude_id, include_id=False)

    def resolve_targets(self, peer_ids, exclude_id=None):
        """Ubah daftar id peer menjadi ([(peer_id, ip)], missing_ids)."""
        with self._lock:
            return self._resolve_locked(peer_ids, exclude_id, include_id=True)

    def expire_ip_holders_locked(self, peer_id: str, ip: str) -> bool:
        """Tandai peer lain yang masih tercatat di `ip` sebagai expired + offline."""
        changed = False
        now = time.time()
        for other_id, other in self._peers.items():
            if other_id == peer_id or other.get("ip") != ip or other.get("ip_state") == IP_EXPIRED:
                continue
            other["ip_state"] = IP_EXPIRED
            if other.get("status") == STATUS_ONLINE:
                other["status"] = STATUS_OFFLINE
                other["last_checked"] = now
            changed = True
        return changed

    def mark_seen_locked(self, peer_id, username, ip, pp_ver=None, extra=None, invited: bool = False):
        """Perbarui entri peer saat terlihat online. Pemanggil memegang lock."""
        existing = self._peers.get(peer_id)
        is_new = existing is None
        was_offline = existing is not None and existing.get("status") != STATUS_ONLINE
        changed = (is_new or was_offline
                   or existing.get("username") != username
                   or existing.get("ip") != ip
                   or (pp_ver is not None and existing.get("pp_ver") != pp_ver))
        info = dict(existing) if existing else {}
        now = time.time()
        info.update({
            "username": username,
            "ip": ip,
            "last_seen": now,
            "last_checked": now,
            "status": STATUS_ONLINE,
        })
        if pp_ver is not None:
            info["pp_ver"] = pp_ver
        for key, value in (extra or {}).items():
            if info.get(key) != value:
                info[key] = value
                changed = True
        pending = self._invited_pending.pop(peer_id, None)
        if invited and ip:
            if info.get("invite_ip") != ip:
                info["invite_ip"] = ip
                changed = True
        elif pending:
            info["invite_ip"] = pending
        if self.observe_ip_locked(info):
            changed = True
        self._peers[peer_id] = info
        return info, is_new, was_offline, changed

    def mark_seen(self, peer_id: str, username: str, ip: str, pp_ver=None):
        """Catat peer baru saja terlihat online (mengabaikan yang diblokir/expired/auto_removed)."""
        with self._lock:
            existing = self._peers.get(peer_id)
            if existing is None and peer_id in self._auto_removed:
                return {}, False, False, False
            if existing is not None and (existing.get("blocked") or existing.get("ip_state") == IP_EXPIRED):
                return dict(existing), False, False, False
            info, is_new, was_offline, changed = self.mark_seen_locked(peer_id, username, ip, pp_ver)
            return dict(info), is_new, was_offline, changed

    def allow_new_peer_locked(self, ip: str, max_peers: int = MAX_PEERS,
                              new_global: int = NEW_PEERS_GLOBAL,
                              new_per_ip: int = NEW_PEERS_PER_IP,
                              window: float = NEW_PEERS_PER_IP_WINDOW) -> bool:
        """Batas kemunculan id baru (anti-banjir). Pemanggil memegang lock."""
        if len(self._peers) >= max_peers:
            return False
        now = time.monotonic()
        while self._new_global and now - self._new_global[0] > window:
            self._new_global.popleft()
        recent = self._new_by_ip.get(ip)
        if recent is not None:
            while recent and now - recent[0] > window:
                recent.popleft()
        if len(self._new_global) >= new_global or (recent is not None and len(recent) >= new_per_ip):
            return False
        self._new_global.append(now)
        self._new_by_ip.setdefault(ip, deque()).append(now)
        if len(self._new_by_ip) > 4096:
            self._new_by_ip = {k: v for k, v in self._new_by_ip.items() if v and now - v[-1] <= window}
        return True

    def roam(self, peer_id: str, ip: str) -> bool:
        """Pindahkan IP peer setelah identitasnya terverifikasi lewat enkripsi."""
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None or info.get("blocked"):
                return False
            had_pending = "_pending_ip" in info
            if info.get("ip") == ip and info.get("ip_state") != IP_EXPIRED and not had_pending:
                return False
            info["ip"] = ip
            info["ip_state"] = IP_VERIFIED
            info.pop("_pending_ip", None)
            info.pop("_pending_ip_notified", None)
            self.observe_ip_locked(info)
            self.expire_ip_holders_locked(peer_id, ip)
        return True

    def promote_pending_ip(self, peer_id: str, ip: str) -> bool:
        """User menerima IP baru yang menunggu konfirmasi."""
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None or info.get("blocked"):
                return False
            if not ip or info.get("_pending_ip") != ip:
                return False
            info["ip"] = ip
            info["ip_state"] = IP_VERIFIED
            info.pop("_pending_ip", None)
            info.pop("_pending_ip_notified", None)
            if info.pop("_pending_invite_ip", None) == ip:
                info["invite_ip"] = ip
            self.observe_ip_locked(info)
            self.expire_ip_holders_locked(peer_id, ip)
            return True

    def mark_offline(self, peer_id: str) -> bool:
        """Tandai peer offline. True jika status berubah."""
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None or info.get("status") == STATUS_OFFLINE:
                return False
            info["status"] = STATUS_OFFLINE
            info["last_checked"] = time.time()
            return True

    def mark_engaged(self, peer_ids) -> bool:
        """Hapus tanda `idle_new` pada peer yang sudah berinteraksi. True jika ada perubahan."""
        changed = False
        with self._lock:
            for peer_id in peer_ids:
                info = self._peers.get(peer_id)
                if info is not None and info.pop(IDLE_NEW, None) is not None:
                    changed = True
        return changed

    def is_idle_new(self, peer_id: str) -> bool:
        with self._lock:
            info = self._peers.get(peer_id)
            return info is not None and is_idle_new_entry(info)

    def idle_new_ids(self) -> list:
        with self._lock:
            return [pid for pid, info in self._peers.items() if is_idle_new_entry(info)]

    def remove_idle(self, peer_id: str, require_offline: bool = True, seen_since: float = 0.0) -> bool:
        """Hapus peer hanya jika masih `idle_new` dan memenuhi syarat offline/seen_since."""
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None or not is_idle_new_entry(info):
                return False
            if require_offline and info.get("status") != STATUS_OFFLINE:
                return False
            if info.get("last_seen", 0) < seen_since:
                return False
            del self._peers[peer_id]
            self._auto_removed[peer_id] = (info.get("pubkey"), info.get("_last_ts"))
            while len(self._auto_removed) > MAX_REMEMBERED_REMOVALS:
                del self._auto_removed[next(iter(self._auto_removed))]
        return True

    def purge_stale(self, max_age_seconds: float) -> list:
        """Hapus peer non-blocked yang `last_seen`-nya lebih tua dari `max_age_seconds`.
        Peer yang diblokir tetap dipertahankan di daftar blocked."""
        cutoff = time.time() - max_age_seconds
        removed = []
        with self._lock:
            for pid, info in list(self._peers.items()):
                if info.get("blocked"):
                    continue
                last_seen = info.get("last_seen")
                if isinstance(last_seen, (int, float)) and last_seen > 0 and last_seen < cutoff:
                    del self._peers[pid]
                    removed.append(pid)
        return removed
