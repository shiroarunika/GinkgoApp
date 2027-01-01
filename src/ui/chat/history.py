import atexit
import os
import threading
import time

from data.handled_log import log_handled as _log_handled

from data import _history_native
from data import history_crypto as history_crypto
from data import userdata as userdata
from data.history_store import (
    CACHE_TTL_SECONDS,
    INITIAL_CACHE_LIMIT,
    MAX_CACHE_RAM_BYTES,
    HistoryStore,
)


SAVE_DELAY = 0.3


class HistoryManager:
    def __init__(self, base_dir: str = userdata.HISTORY_DIR, on_error=None,
                 initial_limit: int = INITIAL_CACHE_LIMIT,
                 ttl_seconds: int = CACHE_TTL_SECONDS,
                 max_ram_bytes: int = MAX_CACHE_RAM_BYTES):
        self.base_dir = base_dir
        self._initial_limit = int(initial_limit)
        self._ttl_seconds = int(ttl_seconds)
        self._max_ram_bytes = int(max_ram_bytes)
        self._store = HistoryStore(
            base_dir,
            initial_limit=self._initial_limit,
            ttl_seconds=self._ttl_seconds,
            max_ram_bytes=self._max_ram_bytes,
        )
        self._pending_ops = {}
        self._unreadable = {}
        self._ephemeral = _history_native.ephemeral_new()
        self._lock = threading.RLock()
        self.on_error = on_error
        self.last_error = ""
        self._io_lock = threading.Lock()
        self._cond = threading.Condition(threading.Lock())
        self._dirty = set()
        self._dirty_gen = 0
        self._stopping = False
        self._writing = False
        self._writing_ids = set()
        self._writer = None
        self._error_reported = False
        atexit.register(self.flush)

    def set_active_peer(self, target_id: str):
        self._store.set_active_peer(target_id or "")
        self.evict_idle()

    def evict_idle(self, ttl_seconds: int = None, max_ram_bytes: int = None) -> int:
        ttl = self._ttl_seconds if ttl_seconds is None else int(ttl_seconds)
        cap = self._max_ram_bytes if max_ram_bytes is None else int(max_ram_bytes)
        evicted, _ram = self._store.evict(ttl_sec=ttl, max_ram_bytes=cap)
        return int(evicted)

    def wipe_ram_cache(self, include_active: bool = True) -> int:
        self.flush()
        with self._io_lock:
            evicted, _ram = self._store.wipe_cache(include_active=include_active)
            return int(evicted)

    def cache_stats(self) -> dict:
        stats = self._store.stats()
        eph = _history_native.ephemeral_stats(self._ephemeral)
        stats["ephemeral_chats"] = int(eph.get("chats", 0))
        stats["ephemeral_messages"] = int(eph.get("messages", 0))
        stats["ephemeral_ram_protected"] = bool(eph.get("ram_protected", False))
        return stats

    def _read_disk_locked(self, target_id: str) -> bool:
        try:
            self._store.load_recent(target_id, self._initial_limit)
        except Exception as e:
            userdata.log(f"[WARN] History {target_id!r} cannot be read right now: {type(e).__name__}: {e}")
            self._unreadable.setdefault(target_id, [])
            return False

        pending = self._unreadable.pop(target_id, [])
        for m in pending:
            seq, _prev = self._store.stage_append(target_id, m)
            self._pending_ops.setdefault(target_id, []).append((_history_native.OP_APPEND, seq, dict(m)))
        if pending:
            self._schedule(target_id)
        return True

    @staticmethod
    def is_ephemeral(target_id: str) -> bool:
        return isinstance(target_id, str) and target_id.startswith("INCOGNITO-")

    def _ensure_loaded(self, target_id: str):
        if self.is_ephemeral(target_id):
            return
        with self._lock:
            if self._store.cached_count(target_id) > 0 and target_id not in self._unreadable:
                return
        with self._io_lock:
            with self._lock:
                if self._store.cached_count(target_id) == 0 or target_id in self._unreadable:
                    self._read_disk_locked(target_id)

    def load(self, target_id: str):
        if self.is_ephemeral(target_id):
            return
        deadline = time.monotonic() + 10.0
        with self._cond:
            while target_id in self._writing_ids and time.monotonic() < deadline:
                self._cond.wait(timeout=max(0.01, deadline - time.monotonic()))
            still_writing = target_id in self._writing_ids
            is_dirty = target_id in self._dirty
        if still_writing:
            return
        if is_dirty and not self._flush_ids([target_id]):
            return
        with self._io_lock:
            with self._cond:
                if target_id in self._dirty or target_id in self._writing_ids:
                    return
            with self._lock:
                self._read_disk_locked(target_id)

    def load_older(self, target_id: str, limit: int = 30) -> int:
        if self.is_ephemeral(target_id):
            return 0
        self._ensure_loaded(target_id)
        with self._io_lock:
            _total, added = self._store.load_older(target_id, int(limit))
            return len(added)

    def load_until_message(self, target_id: str, msg_id: str, context_before: int = 5):
        if not target_id or not msg_id:
            return None
        if self.is_ephemeral(target_id):
            msgs = self.cached_messages(target_id)
            for i in range(len(msgs) - 1, -1, -1):
                if msgs[i].get("msg_id") == msg_id:
                    return i
            return None
        self._ensure_loaded(target_id)
        msgs = self._store.cached_messages(target_id)
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("msg_id") == msg_id:
                return i
        with self._io_lock:
            found, _tseq, _total, _added = self._store.load_until_msgid(
                target_id, msg_id, int(context_before),
            )
            if not found:
                return None
            msgs = self._store.cached_messages(target_id)
            for i in range(len(msgs) - 1, -1, -1):
                if msgs[i].get("msg_id") == msg_id:
                    return i
        return None

    def load_window_around_message(self, target_id: str, msg_id: str, before: int = 15, after: int = 15):
        if not target_id or not msg_id:
            return False, False, []
        if self.is_ephemeral(target_id):
            found = any(m.get("msg_id") == msg_id for m in self.cached_messages(target_id))
            return found, False, []
        self._ensure_loaded(target_id)
        with self._io_lock:
            found, _tseq, _total, is_jump_window, window_msgs = self._store.load_window_msgid(
                target_id, msg_id, int(before), int(after),
            )
            return bool(found), bool(is_jump_window), window_msgs

    def search_messages(self, target_id: str, query: str, fuzzy: bool = False) -> list[dict]:
        if not target_id or not (query or "").strip():
            return []
        if self.is_ephemeral(target_id):
            return _history_native.ephemeral_search(self._ephemeral, target_id, query.strip(), bool(fuzzy))
        with self._cond:
            is_dirty = target_id in self._dirty
        if is_dirty:
            self._flush_ids([target_id])
        with self._io_lock:
            hits = self._store.search_disk(target_id, query, fuzzy=bool(fuzzy))
        return [msg for (_seq, _mid, msg) in hits]

    def gallery_messages(self, target_id: str) -> list[dict]:
        if not target_id:
            return []
        if self.is_ephemeral(target_id):
            return [m for m in self.cached_messages(target_id) if m.get("type") in ("image", "file")]
        with self._cond:
            is_dirty = target_id in self._dirty
        if is_dirty:
            self._flush_ids([target_id])
        with self._io_lock:
            return self._store.gallery_disk(target_id)

    def _schedule(self, target_id: str):
        with self._cond:
            if self._stopping:
                return
            self._dirty.add(target_id)
            self._dirty_gen += 1
            if self._writer is None or not self._writer.is_alive():
                self._writer = threading.Thread(target=self._writer_loop, name="history-writer", daemon=True)
                self._writer.start()
            self._cond.notify_all()

    def _writer_loop(self):
        retry_delay = 0.0
        failed_gen = -1
        while True:
            with self._cond:
                while not self._dirty and not self._stopping:
                    self._cond.wait()
                if self._stopping and not self._dirty:
                    return
                stopping_now = self._stopping
                if not stopping_now:
                    if retry_delay > 0.0 and self._dirty_gen == failed_gen:
                        deadline = time.monotonic() + retry_delay
                        while not self._stopping and self._dirty_gen == failed_gen:
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                break
                            self._cond.wait(rem)
                    else:
                        self._cond.wait(SAVE_DELAY)
                    stopping_now = self._stopping
                batch = list(self._dirty)
                self._dirty.clear()
                self._writing = True
                self._writing_ids.update(batch)
                batch_gen = self._dirty_gen
            try:
                ok = self._flush_ids(batch)
            finally:
                with self._cond:
                    self._writing_ids.difference_update(batch)
                    self._writing = False
                    self._cond.notify_all()
            if ok:
                retry_delay = 0.0
                failed_gen = -1
            else:
                if stopping_now:
                    return
                retry_delay = min(10.0, retry_delay * 2.0 if retry_delay > 0.0 else 0.5)
                failed_gen = batch_gen

    def _flush_ids(self, ids) -> bool:
        all_ok = True
        for target_id in ids:
            with self._cond:
                self._dirty.discard(target_id)
            taken = None
            try:
                with self._io_lock:
                    with self._lock:
                        if target_id in self._unreadable:
                            continue
                        taken = self._pending_ops.pop(target_id, None)
                    if not taken:
                        continue
                    history_crypto.write_serialized((self._store, target_id), taken)
                with self._cond:
                    self._error_reported = False
            except Exception as e:
                all_ok = False
                if taken:
                    with self._lock:
                        self._pending_ops[target_id] = taken + self._pending_ops.get(target_id, [])
                err_msg = f"{type(e).__name__}: {e}"
                userdata.log(f"[WARN] Failed to save history {target_id!r}: {err_msg}")
                notify_cb = None
                with self._cond:
                    self.last_error = err_msg
                    self._dirty.add(target_id)
                    if self.on_error and not self._error_reported:
                        self._error_reported = True
                        notify_cb = self.on_error
                if notify_cb is not None:
                    try:
                        notify_cb(f"Chat history could not be saved ({err_msg}). "
                                  "Check the disk space and the data folder permissions.")
                    except Exception as _exc:
                        userdata.log_ignored("_flush_ids", _exc)
        return all_ok

    def flush(self):
        with self._cond:
            ids = list(self._dirty)
        if ids:
            self._flush_ids(ids)
        deadline = time.monotonic() + 10.0
        with self._cond:
            while self._writing and time.monotonic() < deadline:
                self._cond.wait(0.1)

    def stop(self):
        atexit.unregister(self.flush)
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            writer = self._writer
        if writer is not None and writer.is_alive() and writer is not threading.current_thread():
            writer.join(5.0)
        self.flush()
        self._store.close()

    def save(self, target_id: str):
        if self.is_ephemeral(target_id):
            return
        with self._lock:
            needs_reload = target_id in self._unreadable
            has_ops = bool(self._pending_ops.get(target_id))
        if needs_reload:
            self._ensure_loaded(target_id)
            with self._lock:
                has_ops = bool(self._pending_ops.get(target_id)) and target_id not in self._unreadable
        if has_ops:
            self._schedule(target_id)

    def cached_messages(self, target_id: str) -> list:
        if self.is_ephemeral(target_id):
            return _history_native.ephemeral_messages(self._ephemeral, target_id)
        with self._lock:
            if target_id in self._unreadable:
                return list(self._unreadable[target_id])
        return self._store.cached_messages(target_id)

    def cached_message_count(self, target_id: str) -> int:
        if self.is_ephemeral(target_id):
            return int(_history_native.ephemeral_count(self._ephemeral, target_id))
        with self._lock:
            if target_id in self._unreadable:
                return len(self._unreadable[target_id])
        return self._store.cached_count(target_id)

    def total_message_count(self, target_id: str) -> int:
        if self.is_ephemeral(target_id):
            return int(_history_native.ephemeral_count(self._ephemeral, target_id))
        with self._lock:
            if target_id in self._unreadable:
                return len(self._unreadable[target_id])
        return self._store.total_count(target_id)

    def messages(self, target_id: str) -> list:
        self._ensure_loaded(target_id)
        return self.cached_messages(target_id)

    def find_message(self, target_id: str, msg_id: str, *, newest_first: bool = False) -> dict | None:
        if not target_id or not msg_id:
            return None
        if self.is_ephemeral(target_id):
            return _history_native.ephemeral_find(self._ephemeral, target_id, str(msg_id), bool(newest_first))
        self._ensure_loaded(target_id)
        with self._lock:
            if target_id in self._unreadable:
                seq_iter = reversed(self._unreadable[target_id]) if newest_first else self._unreadable[target_id]
                return next((m for m in seq_iter if m.get("msg_id") == msg_id), None)
        return self._store.find_message(target_id, msg_id, newest_first=newest_first)

    def find_cached_message(self, msg_id: str) -> tuple[str | None, dict | None]:
        if msg_id:
            tid, found = _history_native.ephemeral_find_any(self._ephemeral, str(msg_id))
            if found is not None:
                return tid, found
        return self._store.find_cached_message(msg_id)

    def append(self, target_id: str, msg_data: dict) -> dict | None:
        if self.is_ephemeral(target_id):
            return _history_native.ephemeral_append(self._ephemeral, target_id, msg_data)
        self._ensure_loaded(target_id)
        with self._lock:
            if target_id in self._unreadable:
                lst = self._unreadable[target_id]
                prev = lst[-1] if lst else None
                lst.append(msg_data)
                return prev
            seq, prev = self._store.stage_append(target_id, msg_data)
            self._pending_ops.setdefault(target_id, []).append((_history_native.OP_APPEND, seq, dict(msg_data)))
            self._schedule(target_id)
            return prev

    def update_message(self, target_id: str, msg: dict, changes: dict, *,
                       remove: tuple[str, ...] = (), persist: bool = True) -> None:
        if self.is_ephemeral(target_id):
            if not isinstance(msg, dict):
                return
            old_mid = str(msg.get("msg_id") or "")
            old_json = b"" if old_mid else _history_native.json_dumps(msg)
            msg.update(changes)
            for key in remove:
                msg.pop(key, None)
            _history_native.ephemeral_update(self._ephemeral, target_id, old_mid, old_json, msg)
            return
        with self._lock:
            old_mid = str(msg.get("msg_id") or "") if isinstance(msg, dict) else ""
            old_json = b"" if old_mid else (_history_native.json_dumps(msg) if isinstance(msg, dict) else b"")
            msg.update(changes)
            for key in remove:
                msg.pop(key, None)
            if target_id not in self._unreadable:
                seq = self._store.stage_update(target_id, old_mid, old_json, msg)
                if seq >= 0:
                    self._pending_ops.setdefault(target_id, []).append((_history_native.OP_UPDATE, seq, dict(msg)))
        if persist:
            self.save(target_id)

    def _effective_deferred_delete_days(self) -> int:
        try:
            from config import reader as configreader
            if configreader.get_clear_inactive_chat():
                return 0
            return int(configreader.get_deleted_msg_retention_days())
        except Exception:
            return 0

    def remove(self, target_id: str, msg_data: dict) -> bool:
        if self.is_ephemeral(target_id):
            if not isinstance(msg_data, dict):
                return False
            return bool(_history_native.ephemeral_remove(self._ephemeral, target_id, msg_data))
        self._ensure_loaded(target_id)
        defer_days = self._effective_deferred_delete_days()
        with self._lock:
            if target_id in self._unreadable:
                try:
                    self._unreadable[target_id].remove(msg_data)
                    return True
                except ValueError:
                    return False
            seq = self._store.stage_remove(target_id, msg_data)
            if seq < 0:
                return False
            if defer_days > 0:
                now = time.time()
                deferred_msg = dict(msg_data)
                deferred_msg["deleted"] = True
                deferred_msg["deleted_at"] = now
                deferred_msg["purge_after"] = now + defer_days * 86400.0
                self._pending_ops.setdefault(target_id, []).append(
                    (_history_native.OP_SOFT_DELETE, seq, deferred_msg)
                )
            else:
                self._pending_ops.setdefault(target_id, []).append((_history_native.OP_DELETE, seq))
        self.save(target_id)
        if defer_days <= 0:
            _cleanup_message_artifacts([msg_data])
        return True

    def deferred_deleted_stats(self) -> dict:
        self.flush()
        with self._io_lock:
            try:
                return self._store.deferred_deleted_stats()
            except Exception as e:
                userdata.log_ignored("HistoryManager.deferred_deleted_stats", e)
                return {"count": 0, "oldest_deleted_at": 0.0, "next_purge_at": 0.0}

    def purge_expired_deleted(self, now: float | None = None) -> int:
        self.flush()
        ts = time.time() if now is None else float(now)
        dropped = []
        removed = 0
        with self._io_lock:
            try:
                removed, dropped = self._store.purge_expired_deleted(ts)
            except Exception as e:
                userdata.log_exception("Deferred deleted message purge failed", e, "WARN")
        if dropped:
            _cleanup_message_artifacts(dropped)
        return removed

    def purge_all_deleted(self) -> int:
        self.flush()
        dropped = []
        removed = 0
        with self._io_lock:
            try:
                removed, dropped = self._store.purge_all_deleted()
            except Exception as e:
                userdata.log_exception("Manual purge of deferred deleted messages failed", e, "WARN")
        if dropped:
            _cleanup_message_artifacts(dropped)
        return removed

    def update_deleted_retention(self, new_days: int, *, purge_now_if_zero: bool = True) -> int:
        self.flush()
        days = int(new_days)
        if days <= 0 and not purge_now_if_zero:
            return 0
        dropped = []
        removed = 0
        with self._io_lock:
            try:
                removed, dropped = self._store.update_deleted_retention(days, time.time())
            except Exception as e:
                userdata.log_exception("Updating deferred deleted retention failed", e, "WARN")
        if dropped:
            _cleanup_message_artifacts(dropped)
        return removed

    def purge_cached(self, cutoff: float) -> set:
        affected, del_seqs_map, dropped = self._store.purge_cached(cutoff)
        with self._lock:
            for tid, seqs in del_seqs_map.items():
                ops = self._pending_ops.setdefault(tid, [])
                ops.extend((_history_native.OP_DELETE, int(s)) for s in seqs)
            for tid, msgs in list(self._unreadable.items()):
                kept = [m for m in msgs if not (isinstance(m.get("epoch"), (int, float)) and 0 < m["epoch"] < cutoff)]
                if len(kept) != len(msgs):
                    self._unreadable[tid] = kept
                    affected.add(tid)
        for tid in affected:
            self.save(tid)
        if dropped:
            _cleanup_message_artifacts(dropped)
        return affected

    def purge_files(self, cutoff: float, should_continue=lambda: True) -> int:
        if not should_continue():
            return 0
        removed = 0
        dropped = []
        with self._io_lock:
            with self._lock:
                exclude_ids = set(self._unreadable.keys())
            try:
                cnt, db_dropped = self._store.purge_older_than(cutoff, exclude_targets=exclude_ids)
                removed += cnt
                dropped.extend(db_dropped)
            except Exception as e:
                userdata.log_exception("SQLite history retention failed", e, "WARN")
        if dropped:
            _cleanup_message_artifacts(dropped)
        return removed

    def has_history(self, target_id: str) -> bool:
        if self.is_ephemeral(target_id):
            return False
        self._ensure_loaded(target_id)
        return self.total_message_count(target_id) > 0

    def purge_groups(self, keep_ids=None) -> int:
        keep_stems = {userdata.file_stem_for_id(gid).lower() for gid in (keep_ids or ())}
        removed = 0
        with self._io_lock:
            with self._lock:
                for tid in list(self._pending_ops.keys()):
                    stem = userdata.file_stem_for_id(tid).lower()
                    if stem.startswith("group-") and stem not in keep_stems:
                        self._pending_ops.pop(tid, None)
                        self._unreadable.pop(tid, None)
                        with self._cond:
                            self._dirty.discard(tid)
            try:
                removed += self._store.purge_groups(keep_stems)
            except Exception as _exc:
                userdata.log_ignored("purge_groups", _exc)
            try:
                for name in os.listdir(self.base_dir):
                    low = name.lower()
                    if low.startswith("group-") and low.endswith(".json"):
                        if os.path.splitext(low)[0] in keep_stems:
                            continue
                        try:
                            os.remove(os.path.join(self.base_dir, name))
                            removed += 1
                        except OSError as _exc:
                            userdata.log_ignored("purge_groups", _exc)
            except OSError as _exc:
                userdata.log_ignored("purge_groups", _exc)
        return removed

    def delete(self, target_id: str) -> bool:
        if self.is_ephemeral(target_id):
            return bool(_history_native.ephemeral_delete(self._ephemeral, target_id))
        dropped = []
        with self._io_lock:
            with self._cond:
                self._dirty.discard(target_id)
            with self._lock:
                self._pending_ops.pop(target_id, None)
                unread = self._unreadable.pop(target_id, None)
                if unread:
                    dropped.extend(unread)
            try:
                deleted, db_dropped = self._store.delete_chat(target_id)
                dropped.extend(db_dropped)
            except Exception as e:
                userdata.log(f"[WARN] Failed to delete history {target_id!r}: {type(e).__name__}: {e}")
                deleted = False
        if dropped:
            _cleanup_message_artifacts(dropped)
        return deleted

    def rename_target(self, old_id: str, new_id: str) -> bool:
        if not old_id or not new_id or old_id == new_id:
            return False
        if self.is_ephemeral(old_id) or self.is_ephemeral(new_id):
            return bool(_history_native.ephemeral_rename(self._ephemeral, old_id, new_id))
        self.flush()
        with self._io_lock:
            with self._lock:
                if old_id in self._unreadable:
                    self._unreadable.setdefault(new_id, []).extend(self._unreadable.pop(old_id))
            try:
                return self._store.rename_target(old_id, new_id)
            except Exception as e:
                userdata.log(f"[WARN] Failed to rename history {old_id!r} -> {new_id!r}: {type(e).__name__}: {e}")
                return False


def _cleanup_message_artifacts(messages):
    managed = []
    for base in (userdata.VOICE_DIR, userdata.CLIPBOARD_DIR):
        if base:
            managed.append(os.path.normcase(os.path.abspath(base)))
    for m in messages:
        if not isinstance(m, dict):
            continue
        keys = ("content", "path", "filepath") if m.get("type") in ("file", "image", "voice", "voicenote") else ("path", "filepath")
        for key in keys:
            raw = m.get(key)
            if not isinstance(raw, str) or not raw:
                continue
            try:
                norm = os.path.normcase(os.path.abspath(raw))
                if any(os.path.commonpath([norm, b]) == b for b in managed) and os.path.isfile(raw):
                    os.remove(raw)
            except (OSError, ValueError):
                _log_handled("[HISTORY] _cleanup_message_artifacts | Could not remove message artifact")
