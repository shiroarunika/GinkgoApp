import time
from collections import namedtuple

from .shared import KEY_CONFLICT_RENOTIFY, fingerprint_hex, key_fingerprint

STATUS_ONLINE = "online"
STATUS_OFFLINE = "offline"

GROUP_FP_TTL = 24 * 3600.0
MAX_EXPECTED_FP = 2048

AdmitResult = namedtuple("AdmitResult", "verdict notify info is_new was_offline changed")


def rejected(verdict: str, notify: bool = False) -> AdmitResult:
    return AdmitResult(verdict, notify, None, False, False, False)


def conflict_locked(existing: dict, pk: str, xpk=None,
                    renotify_cooldown: float = KEY_CONFLICT_RENOTIFY) -> AdmitResult:
    now = time.monotonic()
    pending = existing.get("_pending_key")
    notify = False
    if pending is None:
        existing["_pending_key"] = pk
        existing["_pending_xpk"] = xpk
        existing["_pending_notified"] = now
        notify = True
    elif pending == pk:
        last_notified = existing.get("_pending_notified")
        if last_notified is None or now - last_notified >= renotify_cooldown:
            existing["_pending_notified"] = now
            notify = True
    return rejected("conflict", notify)


def id_change_locked(existing: dict, old_id: str, new_id: str, username: str, ip: str,
                     xpk=None, pp_ver=None, epk=None, ts=None, invited: bool = False,
                     renotify_cooldown: float = KEY_CONFLICT_RENOTIFY) -> AdmitResult:
    now = time.monotonic()
    pending = existing.get("_pending_id_change")
    notify = False
    if not isinstance(pending, dict) or pending.get("new_id") != new_id:
        existing["_pending_id_notified"] = now
        notify = True
    else:
        last_notified = existing.get("_pending_id_notified")
        if last_notified is None or now - last_notified >= renotify_cooldown:
            existing["_pending_id_notified"] = now
            notify = True
    existing["_pending_id_change"] = {
        "new_id": new_id,
        "username": username or existing.get("username") or new_id[:8],
        "ip": ip,
        "xpk": xpk,
        "pp_ver": pp_ver,
        "epk": epk,
        "ts": ts,
        "invited": bool(invited),
    }
    return AdmitResult("id_changed", notify, {"old_id": old_id, "new_id": new_id, "ip": ip}, False, False, False)


def promote_pending_locked(info: dict) -> None:
    info["pubkey"] = info["_pending_key"]
    info["key_state"] = "trusted"
    info.pop("key_verified", None)
    pending_xpk = info.pop("_pending_xpk", None)
    if pending_xpk:
        info["xpk"] = pending_xpk
    else:
        info.pop("xpk", None)
    info.pop("_pending_key", None)
    info.pop("_pending_notified", None)
    info.pop("_last_ts", None)


class PeerTrustManager:

    def __init__(self, peers: dict, lock):
        self._peers = peers
        self._lock = lock
        self._expected_fp = {}

    def fingerprint_of(self, peer_id: str) -> str:
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None or info.get("key_state") != "trusted" or not info.get("pubkey"):
                return ""
            return fingerprint_hex(info["pubkey"])

    def expect_fingerprints(self, inviter_id: str, mapping, ttl: float = GROUP_FP_TTL) -> list:
        mismatches = []
        if not isinstance(mapping, dict):
            return mismatches
        now = time.monotonic()
        with self._lock:
            for pid, fp in list(mapping.items())[:256]:
                if (not isinstance(pid, str) or not pid or len(pid) > 64 or pid == inviter_id
                        or not isinstance(fp, str) or len(fp) != 32
                        or any(c not in "0123456789abcdef" for c in fp)):
                    continue
                known = self._peers.get(pid)
                if known is not None and known.get("key_state") == "trusted" and known.get("pubkey"):
                    if fingerprint_hex(known["pubkey"]) != fp:
                        mismatches.append(pid)
                    continue
                bucket = self._expected_fp.setdefault(pid, {})
                bucket[inviter_id] = (fp, now + ttl)
            if len(self._expected_fp) > MAX_EXPECTED_FP:
                for key in [k for k, b in self._expected_fp.items() if all(exp < now for _f, exp in b.values())]:
                    del self._expected_fp[key]
                while len(self._expected_fp) > MAX_EXPECTED_FP:
                    del self._expected_fp[next(iter(self._expected_fp))]
        return mismatches

    def fp_expectation_ok_locked(self, peer_id: str, pk: str) -> bool:
        bucket = self._expected_fp.get(peer_id)
        if not bucket:
            return True
        now = time.monotonic()
        live = {fp for fp, exp in bucket.values() if exp >= now}
        if not live:
            del self._expected_fp[peer_id]
            return True
        if fingerprint_hex(pk) in live:
            del self._expected_fp[peer_id]
            return True
        return False

    def find_by_pubkey_locked(self, pk: str, exclude_id: str = ""):
        if not pk:
            return None, None
        best_id = None
        best_info = None
        best_seen = -1.0
        for pid, info in self._peers.items():
            if pid == exclude_id or info.get("pubkey") != pk:
                continue
            if info.get("blocked"):
                return pid, info
            if info.get("key_state") == "trusted":
                seen = float(info.get("last_seen") or 0.0)
                if best_info is None or seen > best_seen:
                    best_id, best_info, best_seen = pid, info, seen
        return best_id, best_info

    def get_key_info(self, peer_id: str):
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None:
                return None
            pubkey = info.get("pubkey")
            pending = info.get("_pending_key")
            pending_id = info.get("_pending_id_change")
            return {
                "username": info.get("username", ""),
                "state": info.get("key_state") or "unverified",
                "blocked": bool(info.get("blocked")),
                "fingerprint": key_fingerprint(pubkey) if pubkey else "",
                "pending_fingerprint": key_fingerprint(pending) if pending else "",
                "online": info.get("status") == STATUS_ONLINE,
                "ip": info.get("ip") or "",
                "pending_ip": info.get("_pending_ip") or "",
                "has_fs": bool(info.get("_epk")),
                "fs_bypass": bool(info.get("fs_bypass")),
                "fs_verify_failed": bool(info.get("_fs_verify_failed")),
                "has_xpk": bool(info.get("xpk")),
                "ip_valid": bool(info.get("ip")) and info.get("ip_state") != "expired",
                "epk_status": info.get("epk_status") or "unknown",
                "pending_fs_downgrade": bool(info.get("_pending_fs_downgrade")),
                "pending_id_change": dict(pending_id) if isinstance(pending_id, dict) else None,
            }

    def list_identity_peers(self) -> list:
        out = []
        with self._lock:
            for pid, info in self._peers.items():
                pubkey = info.get("pubkey")
                pending_key = info.get("_pending_key")
                pending_ip = info.get("_pending_ip")
                pending_dg = bool(info.get("_pending_fs_downgrade"))
                pending_id = info.get("_pending_id_change")
                if info.get("blocked"):
                    category = "blocked"
                elif pending_key or pending_ip or pending_dg or pending_id:
                    category = "pending"
                elif pubkey and info.get("key_state") == "trusted":
                    category = "trusted"
                else:
                    continue
                out.append({
                    "id": pid,
                    "name": info.get("username") or pid[:8],
                    "ip": info.get("ip") or "",
                    "category": category,
                    "online": info.get("status") == STATUS_ONLINE,
                    "fingerprint": key_fingerprint(pubkey) if pubkey else "",
                    "pending_fingerprint": key_fingerprint(pending_key) if pending_key else "",
                    "pending_ip": pending_ip or "",
                    "pending_fs_downgrade": pending_dg,
                    "pending_id_change": dict(pending_id) if isinstance(pending_id, dict) else None,
                    "verified": bool(info.get("key_verified")),
                    "has_fs": bool(info.get("_epk")),
                    "fs_bypass": bool(info.get("fs_bypass")),
                    "epk_status": info.get("epk_status") or "unknown",
                })
        return out

    def promote_pending(self, peer_id: str, fingerprint: str) -> bool:
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None or info.get("blocked"):
                return False
            pending = info.get("_pending_key")
            if not pending or key_fingerprint(pending) != fingerprint:
                return False
            promote_pending_locked(info)
            return True

    def verify_key(self, peer_id: str, fp_hex: str) -> str:
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None:
                return "no_peer"
            stored = info.get("pubkey")
            pending = info.get("_pending_key")
            if not stored and not pending:
                return "no_key"
            if pending and not info.get("blocked") and fingerprint_hex(pending) == fp_hex:
                promote_pending_locked(info)
                info["key_verified"] = True
                return "trusted_new_key"
            if stored and fingerprint_hex(stored) == fp_hex:
                was_blocked = bool(info.get("blocked"))
                info["blocked"] = False
                info["key_state"] = "trusted"
                info["key_verified"] = True
                if was_blocked:
                    return "unblocked"
                return "matches_old_key" if pending else "verified"
            return "mismatch"

    def block(self, peer_id: str):
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None:
                return False, False
            was_online = info.get("status") == STATUS_ONLINE
            info["blocked"] = True
            info["status"] = STATUS_OFFLINE
            info.pop("_pending_key", None)
            info.pop("_pending_xpk", None)
            info.pop("_pending_notified", None)
            info.pop("_pending_ip", None)
            info.pop("_pending_ip_notified", None)
            info.pop("_pending_id_change", None)
            info.pop("_pending_id_notified", None)
            return True, was_online

    def unblock(self, peer_id: str) -> bool:
        with self._lock:
            info = self._peers.get(peer_id)
            if info is None or not info.get("blocked"):
                return False
            info["blocked"] = False
            return True
