import os
import sqlite3
import threading

from core import vault as vault
from data import _history_native
from data import history_crypto as history_crypto
from data import userdata as userdata

DB_FILENAME = "history.db"
DB_SIDECARS = (DB_FILENAME, f"{DB_FILENAME}-wal", f"{DB_FILENAME}-shm", f"{DB_FILENAME}-journal")
INITIAL_CACHE_LIMIT = 15
CACHE_TTL_SECONDS = 5 * 60
MAX_CACHE_RAM_BYTES = 32 * 1024 * 1024


def _local_media(msg):
    """Resolve managed attachments from pre-migration history without rewriting chat text."""
    if not isinstance(msg, dict):
        return msg
    if msg.get("type") in {"image", "file", "voice", "voicenote", "folder"}:
        keys = ("content", "path", "filepath")
    else:
        keys = ("path", "filepath")
    for key in keys:
        value = msg.get(key)
        if not isinstance(value, str) or not os.path.isabs(value):
            continue
        try:
            rel = os.path.relpath(value, userdata.ROAMING_DIR)
        except ValueError:
            continue
        if os.path.normcase(rel.split(os.sep)[0]) in {"clipboard", "voicenotes", "downloads"}:
            msg[key] = os.path.join(userdata.DATA_DIR, rel)
    return msg


class HistoryStore:

    def __init__(self, base_dir: str = userdata.HISTORY_DIR,
                 initial_limit: int = INITIAL_CACHE_LIMIT,
                 ttl_seconds: int = CACHE_TTL_SECONDS,
                 max_ram_bytes: int = MAX_CACHE_RAM_BYTES):
        self.base_dir = base_dir
        self.db_path = os.path.join(base_dir, DB_FILENAME)
        self._initial_limit = int(initial_limit)
        self._ttl_seconds = int(ttl_seconds)
        self._max_ram_bytes = int(max_ram_bytes)
        self._lock = threading.RLock()
        self._eng = None
        self._active_peer = ""

    def _ensure_engine(self):
        with self._lock:
            if self._eng is not None:
                return self._eng
            os.makedirs(self.base_dir, exist_ok=True)
            credential = vault.history_credentials()
            self._eng = _history_native.engine_open(
                self.db_path,
                credential,
                self._initial_limit,
                self._ttl_seconds,
                self._max_ram_bytes,
                bool(vault.subkeys_enabled()),
            )
            if self._active_peer:
                _history_native.engine_set_active(self._eng, self._active_peer)
            return self._eng

    def close(self):
        with self._lock:
            eng, self._eng = self._eng, None
            if eng is not None:
                try:
                    _history_native.engine_close(eng)
                except Exception as _exc:
                    userdata.log_ignored("HistoryStore.close", _exc)

    def _legacy_json_candidates(self, target_id: str) -> list[str]:
        stem = userdata.file_stem_for_id(target_id)
        out = [os.path.join(self.base_dir, f"{stem}.json")]
        legacy = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(target_id))
        old_path = os.path.join(self.base_dir, f"{legacy}.json")
        if os.path.normcase(old_path) != os.path.normcase(out[0]):
            out.append(old_path)
        return out

    def _migrate_legacy_for_target(self, target_id: str):
        stem = userdata.file_stem_for_id(target_id)
        for path in self._legacy_json_candidates(target_id):
            if not os.path.isfile(path):
                continue
            data = history_crypto.load_history_decrypted(path)
            msgs = [m for m in (data.get("messages") or []) if isinstance(m, dict)]
            eng = self._ensure_engine()
            if msgs:
                next_seq = _history_native.engine_max_seq(eng, target_id) + 1
                ops = []
                for i, m in enumerate(msgs):
                    if m.get("deleted") is True:
                        dm = dict(m)
                        if not dm.get("purge_after"):
                            dm["purge_after"] = float(dm.get("deleted_at") or 0.0) + 7 * 86400.0
                        ops.append((_history_native.OP_SOFT_DELETE, next_seq + i, dm))
                    else:
                        ops.append((_history_native.OP_APPEND, next_seq + i, m))
                _history_native.engine_apply_ops(eng, target_id, stem, ops)
            try:
                os.remove(path)
            except OSError as _exc:
                userdata.log_ignored("HistoryStore.migrate_remove", _exc)

    def set_active_peer(self, target_id: str):
        with self._lock:
            self._active_peer = target_id or ""
            if self._eng is not None:
                _history_native.engine_set_active(self._eng, self._active_peer)

    def load_recent(self, target_id: str, limit: int = None) -> tuple[int, list[dict]]:
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            eng = self._ensure_engine()
            total, rows = _history_native.engine_get_recent(eng, target_id, int(limit or self._initial_limit))
            return int(total), [_local_media(m) for (_seq, m) in rows]

    def cached_messages(self, target_id: str) -> list[dict]:
        with self._lock:
            if self._eng is None:
                return []
            return [_local_media(m) for m in _history_native.engine_cached_messages(self._eng, target_id)]

    def cached_count(self, target_id: str) -> int:
        with self._lock:
            if self._eng is None:
                return 0
            return int(_history_native.engine_cached_count(self._eng, target_id))

    def total_count(self, target_id: str) -> int:
        with self._lock:
            if self._eng is None:
                return 0
            return int(_history_native.engine_total_count(self._eng, target_id))

    def find_cached_message(self, msg_id: str) -> tuple[str | None, dict | None]:
        with self._lock:
            if self._eng is None or not msg_id:
                return None, None
            peer, msg = _history_native.engine_find_cached_message(self._eng, str(msg_id))
            return peer, _local_media(msg)

    def find_message(self, target_id: str, msg_id: str, newest_first: bool = False) -> dict | None:
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            eng = self._ensure_engine()
            return _local_media(_history_native.engine_find_message(eng, target_id, str(msg_id), bool(newest_first)))

    def stage_append(self, target_id: str, msg: dict) -> tuple[int, dict | None]:
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            eng = self._ensure_engine()
            seq, prev = _history_native.engine_stage_append(eng, target_id, msg)
            return int(seq), prev

    def stage_update(self, target_id: str, old_msg_id: str, old_json: bytes, new_msg: dict) -> int:
        with self._lock:
            eng = self._ensure_engine()
            return int(_history_native.engine_stage_update(eng, target_id, old_msg_id or "", old_json or b"", new_msg))

    def stage_remove(self, target_id: str, msg: dict) -> int:
        with self._lock:
            eng = self._ensure_engine()
            return int(_history_native.engine_stage_remove(eng, target_id, msg))

    def load_older(self, target_id: str, limit: int = 30) -> tuple[int, list[dict]]:
        with self._lock:
            eng = self._ensure_engine()
            total, rows = _history_native.engine_load_older(eng, target_id, int(limit))
            return int(total), [_local_media(m) for (_seq, m) in rows]

    def load_until_msgid(self, target_id: str, msg_id: str, context_before: int = 5):
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            eng = self._ensure_engine()
            found, target_seq, total, rows = _history_native.engine_load_until_msgid(
                eng, target_id, str(msg_id), int(context_before),
            )
            return bool(found), int(target_seq), int(total), [_local_media(m) for (_seq, m) in rows]

    def load_window_msgid(self, target_id: str, msg_id: str, before: int = 15, after: int = 15):
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            eng = self._ensure_engine()
            found, target_seq, total, is_jump_window, rows = _history_native.engine_load_window_msgid(
                eng, target_id, str(msg_id), int(before), int(after),
            )
            return bool(found), int(target_seq), int(total), bool(is_jump_window), [_local_media(m) for (_seq, m) in rows]

    def search_disk(self, target_id: str, query: str, fuzzy: bool = False) -> list[tuple[int, str, dict]]:
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            eng = self._ensure_engine()
            hits = _history_native.engine_search_disk(eng, target_id, query, bool(fuzzy))
            return [(seq, mid, _local_media(msg)) for seq, mid, msg in hits]

    def gallery_disk(self, target_id: str) -> list[dict]:
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            eng = self._ensure_engine()
            rows = _history_native.engine_gallery_disk(eng, target_id)
            return [_local_media(m) for (_seq, m) in rows]

    def apply_ops(self, target_id: str, native_ops: list) -> None:
        if not native_ops:
            return
        stem = userdata.file_stem_for_id(target_id)
        with self._lock:
            eng = self._ensure_engine()
            _history_native.engine_apply_ops(eng, target_id, stem, native_ops)

    def evict(self, ttl_sec: int = -1, max_ram_bytes: int = 0) -> tuple[int, int]:
        with self._lock:
            if self._eng is None:
                return 0, 0
            return _history_native.engine_evict(self._eng, int(ttl_sec), int(max_ram_bytes))

    def wipe_cache(self, include_active: bool = True) -> tuple[int, int]:
        with self._lock:
            if self._eng is None:
                return 0, 0
            return _history_native.engine_wipe_cache(self._eng, bool(include_active))

    def stats(self) -> dict:
        with self._lock:
            if self._eng is None:
                return {"peers": 0, "ram_bytes": 0, "active_peer": "", "ram_protected": False}
            return dict(_history_native.engine_stats(self._eng))

    def purge_cached(self, cutoff: float) -> tuple[set[str], dict[str, list[int]], list[dict]]:
        with self._lock:
            if self._eng is None:
                return set(), {}, []
            return _history_native.engine_purge_cached(self._eng, float(cutoff))

    def purge_older_than(self, cutoff: float, exclude_targets=()) -> tuple[int, list[dict]]:
        with self._lock:
            eng = self._ensure_engine()
            cnt, dropped = _history_native.engine_purge_older(eng, float(cutoff), list(exclude_targets))
            return int(cnt), [_local_media(m) for m in dropped]

    def purge_groups(self, keep_stems: set[str]) -> int:
        with self._lock:
            eng = self._ensure_engine()
            return int(_history_native.engine_purge_groups(eng, list(keep_stems)))

    def delete_chat(self, target_id: str) -> tuple[bool, list[dict]]:
        with self._lock:
            self._migrate_legacy_for_target(target_id)
            eng = self._ensure_engine()
            deleted, dropped = _history_native.engine_delete_chat(eng, target_id)
            return bool(deleted), [_local_media(m) for m in dropped]

    def rename_target(self, old_id: str, new_id: str) -> bool:
        if not old_id or not new_id or old_id == new_id:
            return False
        with self._lock:
            self._migrate_legacy_for_target(old_id)
            if self._active_peer == old_id:
                self._active_peer = new_id
            if not os.path.isfile(self.db_path):
                return False
            new_stem = userdata.file_stem_for_id(new_id)
            eng = self._ensure_engine()
            renamed = bool(_history_native.engine_rename_target(eng, old_id, new_id, new_stem))
            if self._active_peer:
                _history_native.engine_set_active(eng, self._active_peer)
            return renamed

    def export_all_chats(self) -> list[tuple[str, bytes]]:
        if not os.path.isfile(self.db_path):
            return []
        with self._lock:
            eng = self._ensure_engine()
            chats = _history_native.engine_export_all(eng)
            return [
                (stem, _history_native.json_dumps({"messages": [_local_media(m) for m in msgs]}))
                for stem, msgs in chats
            ]

    def deferred_deleted_stats(self) -> dict:
        if not os.path.isfile(self.db_path):
            return {"count": 0, "oldest_deleted_at": 0.0, "next_purge_at": 0.0}
        with self._lock:
            eng = self._ensure_engine()
            return dict(_history_native.engine_deferred_deleted_stats(eng))

    def purge_expired_deleted(self, now_epoch: float) -> tuple[int, list[dict]]:
        if not os.path.isfile(self.db_path):
            return 0, []
        with self._lock:
            eng = self._ensure_engine()
            cnt, dropped = _history_native.engine_purge_expired_deleted(eng, float(now_epoch))
            return int(cnt), [_local_media(m) for m in dropped]

    def purge_all_deleted(self) -> tuple[int, list[dict]]:
        if not os.path.isfile(self.db_path):
            return 0, []
        with self._lock:
            eng = self._ensure_engine()
            cnt, dropped = _history_native.engine_purge_all_deleted(eng)
            return int(cnt), [_local_media(m) for m in dropped]

    def update_deleted_retention(self, new_days: int, now_epoch: float) -> tuple[int, list[dict]]:
        if not os.path.isfile(self.db_path):
            return 0, []
        with self._lock:
            eng = self._ensure_engine()
            cnt, dropped = _history_native.engine_update_deleted_retention(eng, int(new_days), float(now_epoch))
            return int(cnt), [_local_media(m) for m in dropped]
