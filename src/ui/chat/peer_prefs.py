import json
import os
import threading

from data.handled_log import log_handled as _log_handled

from core import vault as vault
from data import userdata as userdata

PREFS_FILE = os.path.join(userdata.DATA_DIR, "peer_prefs.json")
MAX_NOTE_LEN = 2000
DEFAULTS = {
    "notify": True,
    "hide_toast": False,
    "sound": True,
    "quick_reply": True,
    "note": "",
}

_lock = threading.Lock()
_cache = None


def _normalize(key: str, value):
    if key == "note":
        if value is None:
            return ""
        text = str(value).replace("\r\n", "\n").replace("\r", "\n")
        return text[:MAX_NOTE_LEN]
    return bool(value)


def _load(strict: bool = False) -> dict:
    global _cache
    if _cache is None:
        data = {}
        try:
            raw_bytes, legacy = vault.read_file(PREFS_FILE, domain="state")
            raw = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(raw, dict):
                data = {
                    str(pid): {k: _normalize(k, v) for k, v in entry.items() if k in DEFAULTS}
                    for pid, entry in raw.items()
                    if isinstance(entry, dict)
                }
            if legacy and raw_bytes.strip():
                try:
                    vault.write_file(
                        PREFS_FILE,
                        json.dumps(data, indent=1, sort_keys=True).encode("utf-8"),
                        domain="state",
                    )
                except OSError as _exc:
                    userdata.log_ignored("peer_prefs._load", _exc)
        except FileNotFoundError:
            _log_handled("[PEER_PREFS] _load | Using default preferences", "DEBUG")
        except OSError as e:
            userdata.log(f"[WARN] peer_prefs.json temporarily unreadable: {type(e).__name__}: {e}")
            if strict:
                raise
            return {}
        except (ValueError, vault.VaultError) as e:
            userdata.log(f"[WARN] peer_prefs.json corrupt, using defaults: {type(e).__name__}")
            userdata.quarantine_corrupt(PREFS_FILE, "unreadable")
        _cache = data
    return _cache


def get(peer_id: str) -> dict:
    with _lock:
        return {**DEFAULTS, **_load().get(peer_id, {})}


def set_pref(peer_id: str, key: str, value):
    if key not in DEFAULTS:
        raise KeyError(key)
    norm = _normalize(key, value)
    with _lock:
        data = _load(strict=True)
        updated = dict(data)
        entry = {**DEFAULTS, **updated.get(peer_id, {}), key: norm}
        if entry == DEFAULTS:
            updated.pop(peer_id, None)
        else:
            updated[peer_id] = entry
        vault.write_file(
            PREFS_FILE,
            json.dumps(updated, indent=1, sort_keys=True).encode("utf-8"),
            domain="state",
        )
        data.clear()
        data.update(updated)


def rename_peer(old_id: str, new_id: str) -> bool:
    if not old_id or not new_id or old_id == new_id:
        return False
    with _lock:
        data = _load()
        if old_id not in data:
            return False
        updated = dict(data)
        entry = updated.pop(old_id)
        updated.setdefault(new_id, entry)
        try:
            vault.write_file(
                PREFS_FILE,
                json.dumps(updated, indent=1, sort_keys=True).encode("utf-8"),
                domain="state",
            )
        except OSError as exc:
            userdata.log(f"[WARN] Could not save renamed peer_prefs: {exc}")
            return False
        data.clear()
        data.update(updated)
        return True
