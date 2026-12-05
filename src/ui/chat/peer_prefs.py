"""Pengaturan per kontak untuk chat pribadi: Show Notification (toast + kedip taskbar),
Hide Windows Toast (hentikan toast saja), dan Notification sound.

Disimpan di DATA_DIR/peer_prefs.json, terpisah dari peers.json (yang ditulis ulang oleh lapisan
jaringan). Default keduanya hidup, sama dengan perilaku sebelum ada pengaturan ini. Saklar utama
di Settings tetap berlaku: kalau notifikasi dimatikan di sana, pengaturan di sini tidak berpengaruh."""
import json
import os
import threading

from data import userdata as userdata

PREFS_FILE = os.path.join(userdata.DATA_DIR, "peer_prefs.json")
DEFAULTS = {"notify": True, "hide_toast": False, "sound": True}

_lock = threading.Lock()
_cache = None          # {peer_id: {kunci: bool}}; hanya kontak yang punya nilai berbeda dari default


def _load() -> dict:
    global _cache
    if _cache is None:
        data = {}
        try:
            with open(PREFS_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                data = {str(pid): {k: bool(v) for k, v in entry.items() if k in DEFAULTS}
                        for pid, entry in raw.items() if isinstance(entry, dict)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            userdata.log(f"[WARN] peer_prefs.json could not be read, using defaults: {e}")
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
        data = _load()
        entry = {**DEFAULTS, **data.get(peer_id, {}), key: bool(value)}
        if entry == DEFAULTS:
            data.pop(peer_id, None)
        else:
            data[peer_id] = entry
        userdata.atomic_write_text(PREFS_FILE, json.dumps(data, indent=1, sort_keys=True))
