"""Encrypted persistence and policy helpers for Fixed Groups."""

from __future__ import annotations

import json
import time

from core import vault as vault
from data import userdata as userdata

ADMIN_EXPIRY_DAYS = 30
ADMIN_EXPIRY_SECONDS = ADMIN_EXPIRY_DAYS * 86400
EXPIRY_CHECK_INTERVAL = 86400
SLOW_MODE_COOLDOWN = 5

DEFAULT_GROUP_SETTINGS = {
    "allow_members_invite": True,
    "allow_file_sharing": True,
    "slow_mode": False,
    "max_file_size_mb": None,
}


def sanitize_group_settings(raw: dict | None) -> dict:
    """Return a normalized group settings dictionary with safe defaults."""
    data = raw if isinstance(raw, dict) else {}
    max_mb = data.get("max_file_size_mb")
    clean_max: float | None = None
    if max_mb is not None and max_mb != "":
        try:
            val = float(max_mb)
            if val > 0:
                clean_max = int(val) if val.is_integer() else round(val, 2)
        except (TypeError, ValueError):
            clean_max = None
    return {
        "allow_members_invite": bool(data.get("allow_members_invite", True)),
        "allow_file_sharing": bool(data.get("allow_file_sharing", True)),
        "slow_mode": bool(data.get("slow_mode", False)),
        "max_file_size_mb": clean_max,
    }


def _clean_group_entry(entry: dict) -> dict | None:
    if not isinstance(entry, dict) or entry.get("group_type") != "fixed":
        return None
    admin_id = str(entry.get("admin_id") or "").strip()
    if not admin_id:
        return None
    raw_members = entry.get("members")
    members = []
    if isinstance(raw_members, list):
        for pid in raw_members:
            s = str(pid or "").strip()
            if s and s not in members:
                members.append(s)
    if admin_id not in members:
        members.insert(0, admin_id)
    return {
        "name": str(entry.get("name") or "Group").strip() or "Group",
        "members": members,
        "group_type": "fixed",
        "admin_id": admin_id,
        "settings": sanitize_group_settings(entry.get("settings")),
        "admin_hb_ts": float(entry.get("admin_hb_ts") or 0.0),
        "admin_hb_sig": str(entry.get("admin_hb_sig") or ""),
        "created_at": float(entry.get("created_at") or time.time()),
    }


def load_fixed_groups() -> dict[str, dict]:
    """Load and decrypt persisted fixed groups from vault storage."""
    try:
        raw, _legacy = vault.read_file(userdata.FIXED_GROUPS_FILE, allow_plaintext=False)
    except FileNotFoundError:
        return {}  # first run: no fixed groups saved yet
    except vault.VaultError as exc:
        userdata.log(f"[WARN] Rejected invalid or unencrypted fixed_groups.json: {type(exc).__name__}")
        return {}
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        userdata.log(f"[WARN] Failed to parse fixed_groups.json: {type(exc).__name__}")
        return {}
    if not isinstance(parsed, dict):
        return {}
    result: dict[str, dict] = {}
    for gid, entry in parsed.items():
        if not isinstance(gid, str) or not gid.strip():
            continue
        cleaned = _clean_group_entry(entry)
        if cleaned:
            result[gid] = cleaned
    return result


def save_fixed_groups(groups: dict[str, dict]) -> None:
    """Encrypt and save fixed groups to vault storage."""
    payload: dict[str, dict] = {}
    for gid, entry in (groups or {}).items():
        if not isinstance(gid, str) or not gid.strip():
            continue
        cleaned = _clean_group_entry(entry)
        if cleaned:
            payload[gid] = cleaned
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    vault.write_file(userdata.FIXED_GROUPS_FILE, encoded)


def expired_group_ids(groups: dict[str, dict], my_id: str, now: float | None = None) -> list[str]:
    """Return fixed group IDs whose Admin has had no heartbeat for 30 days."""
    current = time.time() if now is None else float(now)
    expired: list[str] = []
    for gid, entry in (groups or {}).items():
        if not isinstance(entry, dict) or entry.get("group_type") != "fixed":
            continue
        admin_id = entry.get("admin_id", "")
        if not admin_id or admin_id == my_id:
            continue
        last_seen = float(entry.get("admin_hb_ts") or entry.get("created_at") or 0.0)
        if last_seen > 0.0 and (current - last_seen) >= ADMIN_EXPIRY_SECONDS:
            expired.append(gid)
    return expired
