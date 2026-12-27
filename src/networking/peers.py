import threading
import time

from core import vault as vault

from .peer_presence import (IDLE_NEW, IP_EXPIRED, IP_VERIFIED,
                            PeerPresenceManager, ip_change_locked)
from .peer_store import PeerStore
from .peer_trust import (GROUP_FP_TTL, AdmitResult, PeerTrustManager,
                         conflict_locked, id_change_locked, rejected)
from .shared import (KEY_CONFLICT_RENOTIFY, MAX_PEERS, NEW_PEERS_GLOBAL, NEW_PEERS_PER_IP,
                     NEW_PEERS_PER_IP_WINDOW, PEERS_FILE)

EPK_PROBE_COOLDOWN = 60.0

STATUS_ONLINE = "online"
STATUS_OFFLINE = "offline"

_rejected = rejected


class PeerRegistry:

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

    def load(self):
        self._store.load()

    def save(self, immediate: bool = False):
        self._store.save(immediate=immediate)

    def flush(self):
        self._store.flush()

    def remove(self, peer_id: str) -> bool:
        with self.lock:
            if self.peers.pop(peer_id, None) is None:
                return False
        self.save(immediate=True)
        return True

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
        removed = self._presence.purge_stale(max_age_days * 86400)
        if removed:
            self.save(immediate=True)
        return removed

    def get(self, peer_id):
        with self.lock:
            info = self.peers.get(peer_id)
            return dict(info) if info is not None else None

    def snapshot(self) -> dict:
        with self.lock:
            return {pid: dict(info) for pid, info in self.peers.items()}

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
        candidates = self.keyed_peers_by_ip(ip)
        return candidates[0][0] if candidates else None

    def fingerprint_of(self, peer_id: str) -> str:
        return self._trust.fingerprint_of(peer_id)

    def expect_fingerprints(self, inviter_id: str, mapping, ttl: float = GROUP_FP_TTL) -> list:
        return self._trust.expect_fingerprints(inviter_id, mapping, ttl=ttl)

    def is_expected_peer(self, peer_id: str) -> bool:
        if not peer_id:
            return False
        now = time.monotonic()
        with self.lock:
            entry = self._trust._expected_fp.get(peer_id)
            return entry is not None and entry[1] >= now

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
        with self.lock:
            found = [(info.get("status") == STATUS_ONLINE, info.get("last_seen", 0), pid, info["xpk"])
                     for pid, info in self.peers.items() if info.get("xpk") and not info.get("blocked")]
        found.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [(pid, xpk) for _online, _seen, pid, xpk in found]

    def keyed_peers_by_ip(self, ip: str) -> list:
        with self.lock:
            found = [(info.get("status") == STATUS_ONLINE, info.get("last_seen", 0), pid, info["xpk"])
                     for pid, info in self.peers.items()
                     if info.get("ip") == ip and info.get("xpk") and not info.get("blocked")
                     and info.get("ip_state") != IP_EXPIRED]
        found.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [(pid, xpk) for _online, _seen, pid, xpk in found]

    def find_by_pubkey(self, pk: str, exclude_id: str = ""):
        with self.lock:
            pid, info = self._trust.find_by_pubkey_locked(pk, exclude_id=exclude_id)
            return (pid, dict(info)) if info is not None else (None, None)

    def admit(self, peer_id: str, username: str | None, ip: str, pp_ver=None,
              pk=None, ts=None, require_signed: bool = False, xpk=None,
              roaming: bool = False, ip_mismatch: bool = False,
              invited: bool = False, epk=None, fs_strict: bool = False,
              ignore_key_change: bool = False, id_change_mode: str = "ask") -> AdmitResult:
        low_id_notify = False
        with self.lock:
            existing = self.peers.get(peer_id)
            if existing is not None and existing.get("blocked"):
                return _rejected("blocked")
            stored = existing.get("pubkey") if existing is not None else None

            if existing is None and pk is not None:
                match_id, match_info = self._trust.find_by_pubkey_locked(pk, exclude_id=peer_id)
                if match_id is not None:
                    if match_info.get("blocked"):
                        return _rejected("blocked")
                    if id_change_mode == "notify":
                        now = time.monotonic()
                        last_n = match_info.get("_pending_id_notified")
                        if last_n is None or now - last_n >= KEY_CONFLICT_RENOTIFY:
                            match_info["_pending_id_notified"] = now
                            low_id_notify = True
                    else:
                        return id_change_locked(
                            match_info, match_id, peer_id, username or peer_id[:8], ip,
                            xpk=xpk, pp_ver=pp_ver, epk=epk, ts=ts, invited=invited,
                            renotify_cooldown=KEY_CONFLICT_RENOTIFY,
                        )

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
            return AdmitResult("ok", low_id_notify, dict(info), is_new, was_offline, changed)

    def publish_admission(self, peer_id: str, result: AdmitResult):
        if not result.changed:
            return
        self.save(immediate=result.is_new)
        callback = self.on_peer_admitted
        if callback:
            callback(peer_id, result)

    def depart(self, peer_id: str, pk: str, ts: int) -> bool:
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

    def resolve_id_change_update(self, old_id: str, expected_new_id: str):
        if not old_id or not expected_new_id or old_id == expected_new_id:
            return None
        with self.lock:
            old_info = self.peers.get(old_id)
            if old_info is None or old_info.get("blocked"):
                return None
            pending = old_info.get("_pending_id_change")
            if not isinstance(pending, dict) or pending.get("new_id") != expected_new_id:
                return None
            if expected_new_id in self.peers:
                old_info.pop("_pending_id_change", None)
                old_info.pop("_pending_id_notified", None)
                return None

            migrated = dict(old_info)
            for k in ("_pending_id_change", "_pending_id_notified", "_pending_ip",
                      "_pending_ip_notified", "_pending_key", "_pending_xpk",
                      "_pending_notified", "_last_ts"):
                migrated.pop(k, None)

            migrated["username"] = pending.get("username") or migrated.get("username") or expected_new_id[:8]
            new_ip = pending.get("ip") or migrated.get("ip") or ""
            migrated["ip"] = new_ip
            migrated["ip_state"] = IP_VERIFIED if new_ip else migrated.get("ip_state")
            if pending.get("xpk"):
                migrated["xpk"] = pending["xpk"]
            if pending.get("pp_ver") is not None:
                migrated["pp_ver"] = pending["pp_ver"]
            if pending.get("epk"):
                migrated["_epk"] = pending["epk"]
                migrated["epk_status"] = "epk"
            if pending.get("ts") is not None:
                migrated["_last_ts"] = pending["ts"]
            if pending.get("invited"):
                migrated["invited"] = True
            migrated["status"] = STATUS_ONLINE
            migrated["last_seen"] = time.time()

            del self.peers[old_id]
            self.peers[expected_new_id] = migrated
            if new_ip:
                self._presence.expire_ip_holders_locked(expected_new_id, new_ip)
            out = dict(migrated)
        self.save(immediate=True)
        return out

    def resolve_id_change_separate(self, old_id: str, expected_new_id: str):
        if not old_id or not expected_new_id or old_id == expected_new_id:
            return None
        with self.lock:
            old_info = self.peers.get(old_id)
            if old_info is None or old_info.get("blocked"):
                return None
            pending = old_info.get("_pending_id_change")
            if not isinstance(pending, dict) or pending.get("new_id") != expected_new_id:
                return None
            old_info.pop("_pending_id_change", None)
            old_info.pop("_pending_id_notified", None)

            extra = {"pubkey": old_info.get("pubkey"), "key_state": "trusted"}
            if pending.get("xpk"):
                extra["xpk"] = pending["xpk"]
            if pending.get("epk"):
                extra["epk_status"] = "epk"
            info, is_new, _was_off, _chg = self._presence.mark_seen_locked(
                expected_new_id,
                pending.get("username") or expected_new_id[:8],
                pending.get("ip") or "",
                pending.get("pp_ver"),
                extra,
                invited=bool(pending.get("invited")),
            )
            if is_new:
                info[IDLE_NEW] = True
            info["ip_state"] = IP_VERIFIED
            if pending.get("epk"):
                info["_epk"] = pending["epk"]
            if pending.get("ts") is not None:
                info["_last_ts"] = pending["ts"]
            if pending.get("ip"):
                self._presence.expire_ip_holders_locked(expected_new_id, pending["ip"])
            out = dict(info)
        self.save(immediate=True)
        return out

    def resolve_id_change_block(self, old_id: str, expected_new_id: str):
        found, was_online = self._trust.block(old_id)
        if not found:
            return False, False
        self.save(immediate=True)
        return True, was_online
