"""PeerRegistry: daftar peer + lock + facade untuk persistensi, kepercayaan TOFU, dan presence/IP."""
import threading
import time

from core import vault as vault

from .peer_presence import (IDLE_NEW, IP_EXPIRED, IP_VERIFIED,
                            PeerPresenceManager, ip_change_locked)
from .peer_store import PeerStore
from .peer_trust import (GROUP_FP_TTL, AdmitResult, PeerTrustManager,
                         conflict_locked, rejected)
from .shared import (KEY_CONFLICT_RENOTIFY, MAX_PEERS, NEW_PEERS_GLOBAL, NEW_PEERS_PER_IP,
                     NEW_PEERS_PER_IP_WINDOW, PEERS_FILE)

EPK_PROBE_COOLDOWN = 60.0

STATUS_ONLINE = "online"
STATUS_OFFLINE = "offline"

_rejected = rejected


class PeerRegistry:
    """Pintu tunggal untuk state peer: menyimpan dict `peers` & `lock` bersama,
    lalu mendelegasikan persistensi (`PeerStore`), kepercayaan (`PeerTrustManager`),
    dan status/IP (`PeerPresenceManager`)."""

    def __init__(self, peers_file: str = PEERS_FILE):
        self.peers = {}
        self.lock = threading.Lock()
        self.on_peer_admitted = None
        self._store = PeerStore(peers_file, self.peers, self.lock)
        self._trust = PeerTrustManager(self.peers, self.lock)
        self._presence = PeerPresenceManager(self.peers, self.lock)
        self.load()

    @property
    def lan_provider(self):
        return self._presence.lan_provider

    @lan_provider.setter
    def lan_provider(self, provider):
        self._presence.lan_provider = provider

    @property
    def _expected_fp(self):
        return self._trust._expected_fp

    @property
    def _load_failed(self):
        return self._store._load_failed

    # ------------------------------------------------------------------
    # Penyimpanan
    def load(self):
        self._store.load()

    def save(self, immediate: bool = False):
        self._store.save(immediate=immediate)

    def flush(self):
        self._store.flush()

    def remove(self, peer_id: str) -> bool:
        """Hapus peer dari daftar (memori + peers.json)."""
        with self.lock:
            if self.peers.pop(peer_id, None) is None:
                return False
        self.save(immediate=True)
        return True

    # ------------------------------------------------------------------
    # Peer baru tanpa interaksi (hapus otomatis)
    def mark_engaged(self, peer_ids):
        if self._presence.mark_engaged(peer_ids):
            self.save(immediate=True)

    def is_idle_new(self, peer_id: str) -> bool:
        return self._presence.is_idle_new(peer_id)

    def idle_new_ids(self) -> list:
        return self._presence.idle_new_ids()

    def remove_idle(self, peer_id: str, require_offline: bool = True, seen_since: float = 0.0) -> bool:
        if not self._presence.remove_idle(peer_id, require_offline=require_offline, seen_since=seen_since):
            return False
        self.save(immediate=True)
        return True

    def purge_stale(self, max_age_days: int = 30) -> list:
        """Hapus peer non-blocked yang tidak terlihat lebih dari `max_age_days` hari."""
        removed = self._presence.purge_stale(max_age_days * 86400)
        if removed:
            self.save(immediate=True)
        return removed

    # ------------------------------------------------------------------
    # Akses
    def get(self, peer_id):
        """Salinan info satu peer, atau None kalau tidak dikenal."""
        with self.lock:
            info = self.peers.get(peer_id)
            return dict(info) if info is not None else None

    def snapshot(self) -> dict:
        with self.lock:
            return {pid: dict(info) for pid, info in self.peers.items()}

    # ------------------------------------------------------------------
    # Peer lewat VPN & resolusi IP
    def mark_invited(self, peer_id: str, ip: str) -> bool:
        changed, should_save = self._presence.mark_invited(peer_id, ip)
        if should_save:
            self.save()
        return changed

    def view(self) -> dict:
        return self._presence.view()

    def resolve_ips(self, peer_ids, exclude_id=None):
        return self._presence.resolve_ips(peer_ids, exclude_id=exclude_id)

    def resolve_targets(self, peer_ids, exclude_id=None):
        return self._presence.resolve_targets(peer_ids, exclude_id=exclude_id)

    def peer_for_ip(self, ip: str):
        """id peer yang SAAT INI sah di `ip`, atau None."""
        candidates = self.keyed_peers_by_ip(ip)
        return candidates[0][0] if candidates else None

    # ------------------------------------------------------------------
    # Perkenalan anggota grup & kunci TOFU
    def fingerprint_of(self, peer_id: str) -> str:
        return self._trust.fingerprint_of(peer_id)

    def expect_fingerprints(self, inviter_id: str, mapping, ttl: float = GROUP_FP_TTL) -> list:
        return self._trust.expect_fingerprints(inviter_id, mapping, ttl=ttl)

    def is_expected_peer(self, peer_id: str) -> bool:
        """True if `peer_id` has an active fingerprint expectation (from an invite token or group)."""
        if not peer_id:
            return False
        now = time.monotonic()
        with self.lock:
            entry = self._trust._expected_fp.get(peer_id)
            return entry is not None and entry[1] >= now

    # ------------------------------------------------------------------
    # Dipakai DiscoveryService & PresenceService
    def mark_seen(self, peer_id: str, username: str, ip: str, pp_ver=None):
        return self._presence.mark_seen(peer_id, username, ip, pp_ver=pp_ver)

    def reachable_ip(self, peer_id: str):
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("blocked") or info.get("ip_state") == IP_EXPIRED:
                return None
            return info.get("ip") or None

    def roam(self, peer_id: str, ip: str) -> bool:
        if not self._presence.roam(peer_id, ip):
            return False
        self.save()
        return True

    def all_keyed_peers(self) -> list:
        """[(peer_id, xpk_base64)] semua peer tak-diblokir yang punya X25519 key."""
        with self.lock:
            found = [(info.get("status") == STATUS_ONLINE, info.get("last_seen", 0), pid, info["xpk"])
                     for pid, info in self.peers.items() if info.get("xpk") and not info.get("blocked")]
        found.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [(pid, xpk) for _online, _seen, pid, xpk in found]

    def keyed_peers_by_ip(self, ip: str) -> list:
        """[(peer_id, xpk_base64)] peer tak-diblokir di `ip` yang punya X25519 key."""
        with self.lock:
            found = [(info.get("status") == STATUS_ONLINE, info.get("last_seen", 0), pid, info["xpk"])
                     for pid, info in self.peers.items()
                     if info.get("ip") == ip and info.get("xpk") and not info.get("blocked")
                     and info.get("ip_state") != IP_EXPIRED]
        found.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [(pid, xpk) for _online, _seen, pid, xpk in found]

    def admit(self, peer_id: str, username: str | None, ip: str, pp_ver=None,
              pk=None, ts=None, require_signed: bool = False, xpk=None,
              roaming: bool = False, ip_mismatch: bool = False,
              invited: bool = False, epk=None, fs_strict: bool = False,
              ignore_key_change: bool = False) -> AdmitResult:
        """Gerbang TOFU + mark_seen dalam SATU operasi atomik di bawah lock."""
        with self.lock:
            existing = self.peers.get(peer_id)
            if existing is not None and existing.get("blocked"):
                return _rejected("blocked")
            stored = existing.get("pubkey") if existing is not None else None

            if pk is None:
                if require_signed:
                    return _rejected("unsigned_rejected")
                if stored:
                    return _rejected("downgrade")
                extra = None if (existing and existing.get("key_state")) else {"key_state": "unverified"}
            else:
                if stored is not None and stored != pk:
                    if not ignore_key_change:
                        return conflict_locked(existing, pk, xpk, renotify_cooldown=KEY_CONFLICT_RENOTIFY)
                    # Low security preset: accept new Ed25519 key silently without warning.
                    for field in ("_pending_key", "_pending_xpk", "_pending_notified",
                                  "key_verified", "_last_ts"):
                        existing.pop(field, None)
                    if xpk is None:
                        existing.pop("xpk", None)
                if ip_mismatch:
                    return _rejected("ip_mismatch")
                if stored is None and not self._trust.fp_expectation_ok_locked(peer_id, pk):
                    return _rejected("group_key_mismatch", notify=True)
                last_ts = existing.get("_last_ts") if existing is not None else None
                if ts is not None and last_ts is not None and ts < last_ts:
                    return _rejected("stale")
                if (roaming and ts is not None and last_ts is not None and ts == last_ts
                        and existing.get("ip") != ip):
                    return _rejected("stale")
                if (not roaming and stored is not None and existing.get("ip")
                        and existing.get("ip") != ip):
                    return ip_change_locked(existing, ip, renotify_cooldown=KEY_CONFLICT_RENOTIFY,
                                            invited=invited)
                extra = {"pubkey": pk, "key_state": "trusted"}
                if xpk is not None:
                    extra["xpk"] = xpk
                if epk is not None:
                    extra["epk_status"] = "epk"
                else:
                    prev_status = (existing or {}).get("epk_status") or "unknown"
                    if prev_status == "epk":
                        if fs_strict and not (existing or {}).get("fs_bypass"):
                            now = time.monotonic()
                            prev_dg = existing.get("_pending_fs_downgrade")
                            existing["_pending_fs_downgrade"] = True
                            notify = False
                            if not prev_dg:
                                existing["_pending_fs_downgrade_notified"] = now
                                notify = True
                            elif now - existing.get("_pending_fs_downgrade_notified", now) >= KEY_CONFLICT_RENOTIFY:
                                existing["_pending_fs_downgrade_notified"] = now
                                notify = True
                            return _rejected("fs_downgrade", notify=notify)
                    else:
                        extra["epk_status"] = "legacy"

            gone = self._presence._auto_removed.get(peer_id) if existing is None else None
            if gone is not None and gone[0] == pk:
                if ts is not None and gone[1] is not None and ts < gone[1]:
                    return _rejected("stale")
            elif existing is None and not self._presence.allow_new_peer_locked(
                    ip, max_peers=MAX_PEERS, new_global=NEW_PEERS_GLOBAL,
                    new_per_ip=NEW_PEERS_PER_IP, window=NEW_PEERS_PER_IP_WINDOW):
                return _rejected("limited")

            if username is None:
                # Pertahankan nama dari discovery UDP saat menerima TCP EPK.
                username = (existing or {}).get("username") or peer_id[:8]
            info, is_new, was_offline, changed = self._presence.mark_seen_locked(
                peer_id, username, ip, pp_ver, extra, invited=invited)
            if is_new:
                info[IDLE_NEW] = True
                self._presence._auto_removed.pop(peer_id, None)
            if info.get("ip_state") != IP_VERIFIED:
                info["ip_state"] = IP_VERIFIED
                changed = True
            if self._presence.expire_ip_holders_locked(peer_id, ip):
                changed = True
            info.pop("_pending_ip", None)
            info.pop("_pending_ip_notified", None)
            info.pop("_pending_invite_ip", None)
            if pk is not None and epk is not None:
                cur_epk = info.get("_epk")
                if cur_epk and cur_epk != epk:
                    info["_prev_epk"] = cur_epk
                info["_epk"] = epk
                info.pop("_fs_verify_failed", None)
                info.pop("_pending_fs_downgrade", None)
                info.pop("_pending_fs_downgrade_notified", None)
                info.pop("_epk_probe_failed_at", None)
            if pk is not None and ts is not None:
                info["_last_ts"] = ts
            return AdmitResult("ok", False, dict(info), is_new, was_offline, changed)

    def publish_admission(self, peer_id: str, result: AdmitResult):
        """Simpan perubahan discovery dan laporkan ke UI setelah lock admit dilepas."""
        if not result.changed:
            return
        # Pin TOFU pada kontak pertama harus langsung ditulis.
        self.save(immediate=result.is_new)
        callback = self.on_peer_admitted
        if callback:
            callback(peer_id, result)

    def depart(self, peer_id: str, pk: str, ts: int) -> bool:
        """Peer menyiarkan 'bye'. True kalau status berubah ke offline."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("blocked"):
                return False
            if not pk or info.get("pubkey") != pk:
                return False
            last_ts = info.get("_last_ts")
            if last_ts is not None and ts < last_ts:
                return False
            info["_last_ts"] = ts
            if info.get("status") == STATUS_OFFLINE:
                return False
            info["status"] = STATUS_OFFLINE
            info["last_checked"] = time.time()
            return True

    def promote_pending_ip(self, peer_id: str, ip: str) -> bool:
        return self._presence.promote_pending_ip(peer_id, ip)

    def mark_offline(self, peer_id: str) -> bool:
        return self._presence.mark_offline(peer_id)

    def set_field(self, peer_id: str, key: str, value) -> bool:
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                return False
            info[key] = value
            return True

    def get_epk_status(self, peer_id: str) -> str:
        with self.lock:
            info = self.peers.get(peer_id)
            return (info.get("epk_status") or "unknown") if info is not None else "unknown"

    def can_probe_epk(self, peer_id: str, cooldown: float = EPK_PROBE_COOLDOWN) -> bool:
        """True only if peer may be probed via TCP for epk (never for legacy, 60s negative-cached)."""
        now = time.monotonic()
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("blocked"):
                return False
            if (info.get("epk_status") or "unknown") == "legacy":
                return False
            if info.get("_epk") or info.get("fs_bypass"):
                return False
            failed_at = info.get("_epk_probe_failed_at")
            if failed_at is not None and (now - failed_at) < cooldown:
                return False
            return True

    def mark_epk_probe_failed(self, peer_id: str):
        with self.lock:
            info = self.peers.get(peer_id)
            if info is not None:
                info["_epk_probe_failed_at"] = time.monotonic()

    def allow_fs_downgrade(self, peer_id: str) -> bool:
        """Accept a peer that downgraded from epk -> non-FS (sets fs_bypass=True)."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                return False
            info["fs_bypass"] = True
            info.pop("_pending_fs_downgrade", None)
            info.pop("_pending_fs_downgrade_notified", None)
            info.pop("_fs_verify_failed", None)
        self.save(immediate=True)
        return True

    def get_fs_info(self, peer_id: str) -> tuple:
        """Return (epk_b64, prev_epk_b64, fs_bypass, trusted)."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                return (None, None, False, False)
            return (
                info.get("_epk"),
                info.get("_prev_epk"),
                bool(info.get("fs_bypass")),
                info.get("key_state") == "trusted",
            )

    def set_fs_bypass(self, peer_id: str, enabled: bool) -> bool:
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                return False
            if enabled:
                info["fs_bypass"] = True
                info.pop("_fs_verify_failed", None)
            else:
                info.pop("fs_bypass", None)
        self.save(immediate=True)
        return True

    def set_fs_verify_failed(self, peer_id: str, failed: bool) -> bool:
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                return False
            if failed:
                info["_fs_verify_failed"] = True
            else:
                info.pop("_fs_verify_failed", None)
            return True

    def apply_epk_bundle(self, bundle: dict, ip: str, require_signed: bool = False,
                         allow_roaming: bool = True, ignore_key_change: bool = False) -> bool:
        """Admit a peer from a verified TCP epk_bundle and update its RAM-only _epk."""
        if not isinstance(bundle, dict):
            return False
        peer_id = bundle.get("id")
        pk = bundle.get("pk")
        xpk = bundle.get("xpk")
        epk = bundle.get("epk")
        ts = bundle.get("ts")
        if not peer_id or not pk or not epk:
            return False
        res = self.admit(
            peer_id, None, ip, pk=pk, ts=ts,
            require_signed=require_signed, xpk=xpk,
            roaming=allow_roaming, epk=epk,
            ignore_key_change=ignore_key_change,
        )
        if res.verdict != "ok":
            return False
        self.publish_admission(peer_id, res)
        return True

    # ------------------------------------------------------------------
    # Kunci & blokir (dipanggil UI lewat LANMessenger)
    def get_key_info(self, peer_id: str):
        return self._trust.get_key_info(peer_id)

    def list_identity_peers(self) -> list:
        return self._trust.list_identity_peers()

    def promote_pending(self, peer_id: str, fingerprint: str) -> bool:
        return self._trust.promote_pending(peer_id, fingerprint)

    def verify_key(self, peer_id: str, fp_hex: str) -> str:
        return self._trust.verify_key(peer_id, fp_hex)

    def block(self, peer_id: str):
        return self._trust.block(peer_id)

    def unblock(self, peer_id: str) -> bool:
        return self._trust.unblock(peer_id)
