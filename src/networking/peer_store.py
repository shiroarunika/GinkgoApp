"""Persistensi daftar peer (`peers.json`) dengan debounced write dan pemulihan galat baca."""
import json
import os
import threading
import time

from core import vault as vault
from data import userdata as userdata

SAVE_DEBOUNCE_SECONDS = 2.0
LOAD_RETRY_SECONDS = 15.0

STATUS_OFFLINE = "offline"
STATUS_UNKNOWN = "unknown"
IDLE_NEW = "idle_new"


class PeerStore:
    """Mengelola baca/tulis terenkripsi `peers.json` secara aman dan ter-debounce."""

    def __init__(self, peers_file: str, peers: dict, lock: threading.Lock):
        self._file = peers_file
        self._peers = peers
        self._lock = lock
        # _save_lock hanya melindungi flag/timer ini, TERPISAH dari self._lock,
        # jadi save() aman dipanggil dari kode yang sedang memegang self._lock.
        self._save_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._dirty = False
        self._timer = None
        self._load_failed = False
        self._load_warned = 0.0

    def _read_saved(self) -> dict:
        payload, _legacy = vault.read_file(self._file)
        saved = json.loads(payload.decode("utf-8-sig"))
        if not isinstance(saved, dict):
            raise ValueError("isi peers.json bukan objek JSON")
        return saved

    def _quarantine_unreadable(self, exc: Exception):
        moved = userdata.quarantine_corrupt(self._file, f"{type(exc).__name__}: {exc}")
        userdata.add_notice(
            "peers.json is corrupted, so the peer list was started empty"
            + (f" (the old file was saved as {os.path.basename(moved)})" if moved else "")
            + ". The peer identity keys and the block list stored there were lost: "
              "please review the peers you had blocked.")

    def load(self):
        """Muat daftar peer dari disk. Membedakan file rusak (karantina) dan gagal baca sementara."""
        try:
            saved = self._read_saved()
        except FileNotFoundError:
            return
        except OSError as e:
            self._load_failed = True
            userdata.log(f"[WARN] peers.json cannot be read right now ({type(e).__name__}: {e}); "
                         "saving is postponed until the file can be read, so the old data is not overwritten.")
            return
        except Exception as e:
            self._quarantine_unreadable(e)
            return
        with self._lock:
            self._merge_saved_locked(saved)

    def _merge_saved_locked(self, saved: dict):
        """Gabungkan isi peers.json ke memori. Pemanggil memegang self._lock."""
        for peer_id, disk in saved.items():
            if not isinstance(peer_id, str) or not isinstance(disk, dict):
                continue
            disk = dict(disk)
            disk["status"] = STATUS_OFFLINE if disk.get("blocked") else STATUS_UNKNOWN
            mem = self._peers.get(peer_id)
            if mem is None:
                self._peers[peer_id] = disk
                continue
            merged = dict(disk)
            still_idle = bool(disk.get(IDLE_NEW) and mem.get(IDLE_NEW))
            disk_pk, mem_pk = disk.get("pubkey"), mem.get("pubkey")
            if not disk_pk or not mem_pk or disk_pk == mem_pk:
                merged.update(mem)
                merged["blocked"] = bool(disk.get("blocked") or mem.get("blocked"))
                if merged["blocked"]:
                    merged["status"] = STATUS_OFFLINE
            else:
                merged["_pending_key"] = mem_pk
                merged["_pending_xpk"] = mem.get("xpk")
                userdata.log(f"[SECURITY] Peer {peer_id!r}: the key seen while peers.json was unreadable "
                             "differs from the stored key; the stored key is kept.")
            if still_idle:
                merged[IDLE_NEW] = True
            else:
                merged.pop(IDLE_NEW, None)
            self._peers[peer_id] = merged

    def _recover_load(self) -> bool:
        """Coba baca peers.json yang tadinya tidak terbaca. True kalau aman menulis sekarang."""
        try:
            saved = self._read_saved()
        except FileNotFoundError:
            self._load_failed = False
            return True
        except OSError:
            return False
        except Exception as e:
            self._quarantine_unreadable(e)
            self._load_failed = False
            return True
        with self._lock:
            self._merge_saved_locked(saved)
        self._load_failed = False
        userdata.log("[INFO] peers.json could be read again; the peer list was merged with the new data.")
        return True

    def _write_now(self):
        with self._io_lock:
            if self._load_failed and not self._recover_load():
                now = time.monotonic()
                with self._save_lock:
                    self._dirty = True
                    if self._timer is None:
                        self._timer = threading.Timer(LOAD_RETRY_SECONDS, self._timer_fired)
                        self._timer.daemon = True
                        self._timer.start()
                if now - self._load_warned > 60.0:
                    self._load_warned = now
                    userdata.log("[WARN] peers.json still cannot be read; peer changes have not been saved.")
                return
            with self._save_lock:
                self._dirty = False
            with self._lock:
                data = {pid: {k: v for k, v in info.items() if not k.startswith("_")}
                        for pid, info in self._peers.items()}
            try:
                vault.write_file(self._file, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            except Exception as e:
                with self._save_lock:
                    self._dirty = True
                userdata.log(f"[WARN] Failed to save peers.json: {type(e).__name__}: {e}")

    def _timer_fired(self):
        with self._save_lock:
            self._timer = None
            dirty = self._dirty
        if dirty:
            self._write_now()

    def save(self, immediate: bool = False):
        """Minta peers.json disimpan (ter-debounce atau langsung bila immediate=True)."""
        if immediate:
            with self._save_lock:
                timer, self._timer = self._timer, None
            if timer is not None:
                timer.cancel()
            self._write_now()
            return
        with self._save_lock:
            self._dirty = True
            if self._timer is None:
                self._timer = threading.Timer(SAVE_DEBOUNCE_SECONDS, self._timer_fired)
                self._timer.daemon = True
                self._timer.start()

    def flush(self):
        """Tulis sekarang kalau ada perubahan yang belum disimpan."""
        with self._save_lock:
            timer, self._timer = self._timer, None
            dirty = self._dirty
        if timer is not None:
            timer.cancel()
        if dirty:
            self._write_now()
