"""Pengaturan per kontak untuk chat pribadi: Show Notification (toast + kedip taskbar),
Hide Windows Toast (hentikan toast saja), dan Notification sound.

Disimpan di DATA_DIR/peer_prefs.json, terpisah dari peers.json (yang ditulis ulang oleh lapisan
jaringan). Default keduanya hidup, sama dengan perilaku sebelum ada pengaturan ini. Saklar utama
di Settings tetap berlaku: kalau notifikasi dimatikan di sana, pengaturan di sini tidak berpengaruh."""
import json
import os
import threading

from core import vault as vault
from data import userdata as userdata

PREFS_FILE = os.path.join(userdata.DATA_DIR, "peer_prefs.json")
DEFAULTS = {"notify": True, "hide_toast": False, "sound": True}

_lock = threading.Lock()
_cache = None          # {peer_id: {kunci: bool}}; hanya kontak yang punya nilai berbeda dari default


def _load(strict: bool = False) -> dict:
    global _cache
    if _cache is None:
        data = {}
        try:
            raw_bytes, legacy = vault.read_file(PREFS_FILE)
            raw = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(raw, dict):
                data = {str(pid): {k: bool(v) for k, v in entry.items() if k in DEFAULTS}
                        for pid, entry in raw.items() if isinstance(entry, dict)}
            if legacy and raw_bytes.strip():
                try:
                    vault.write_file(PREFS_FILE, json.dumps(data, indent=1, sort_keys=True).encode("utf-8"))
                except OSError as _exc:
                    userdata.log_ignored("peer_prefs._load", _exc)
        except FileNotFoundError:
            pass
        except OSError as e:
            # I/O sementara (file sedang terkunci / permission): jangan karantina file yang sehat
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
    """{"notify", "hide_toast", "sound"} (bool) untuk satu kontak (default bila belum pernah diatur)."""
    with _lock:
        return {**DEFAULTS, **_load().get(peer_id, {})}


def set_pref(peer_id: str, key: str, value: bool):
    """Simpan satu pengaturan. Entri yang kembali ke default dihapus agar file tetap kecil."""
    if key not in DEFAULTS:
        raise KeyError(key)
    with _lock:
        data = _load(strict=True)
        updated = dict(data)
        entry = {**DEFAULTS, **updated.get(peer_id, {}), key: bool(value)}
        if entry == DEFAULTS:
            updated.pop(peer_id, None)
        else:
            updated[peer_id] = entry
        vault.write_file(PREFS_FILE, json.dumps(updated, indent=1, sort_keys=True).encode("utf-8"))
        data.clear()
        data.update(updated)
