"""HistoryManager: baca/tulis histori chat terenkripsi berbasis SQLite WAL (HistoryStore).

Penulisan dilakukan di THREAD LATAR secara inkremental O(1) per pesan (append/update/delete)
dan digabung (debounce ~0.3 detik), sehingga chat puluhan ribu pesan tidak pernah menulis ulang
seluruh file JSON saat ada pesan baru atau perubahan status.

File histori `.json` versi lama di `HISTORY_DIR` otomatis dimigrasi sekali ke `history.db`
saat pertama kali dibuka.
"""
import atexit
import os
import threading
import time

from data import history_crypto as history_crypto
from data import userdata as userdata
from data.history_store import HistoryStore


SAVE_DELAY = 0.3   # detik: jeda penggabungan tulis berturut-turut ke chat yang sama


def _is_older(msg, cutoff: float) -> bool:
    """True kalau pesan punya waktu (epoch) dan lebih tua dari `cutoff`."""
    epoch = msg.get("epoch") if isinstance(msg, dict) else None
    return isinstance(epoch, (int, float)) and 0 < epoch < cutoff


class HistoryManager:
    def __init__(self, base_dir: str = userdata.HISTORY_DIR, on_error=None):
        self.base_dir = base_dir
        self._store = HistoryStore(base_dir)
        self._cache = {}             # target_id -> {"messages": [...]}
        self._seqs = {}              # target_id -> [seq, ...] sejajar dengan messages
        self._next_seq = {}          # target_id -> int seq berikutnya
        self._pending_ops = {}       # target_id -> list operasi SQLite tertunda
        self._unreadable = {}        # target_id -> pesan masuk saat DB/file sementara tak terbaca
        self._lock = threading.RLock()
        self.on_error = on_error
        self.last_error = ""
        # Urutan kunci SELALU: _io_lock -> _lock (tidak pernah sebaliknya).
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

    # ------------------------------------------------------------------
    # Muat
    def _read_disk_locked(self, target_id: str) -> bool:
        """Isi cache dari SQLite (otomatis migrasi legacy JSON jika ada)."""
        try:
            msgs, seqs = self._store.load_chat(target_id)
        except Exception as e:
            userdata.log(f"[WARN] History {target_id!r} cannot be read right now: {type(e).__name__}: {e}")
            self._unreadable.setdefault(target_id, [])
            self._cache.setdefault(target_id, {"messages": []})
            self._seqs.setdefault(target_id, [])
            self._next_seq.setdefault(target_id, 0)
            return False

        pending = self._unreadable.pop(target_id, [])
        next_seq = (seqs[-1] + 1) if seqs else 0
        for m in pending:
            msgs.append(m)
            seqs.append(next_seq)
            self._pending_ops.setdefault(target_id, []).append(("append", next_seq, m))
            next_seq += 1
        self._cache[target_id] = {"messages": msgs}
        self._seqs[target_id] = seqs
        self._next_seq[target_id] = next_seq
        if pending:
            self._schedule(target_id)
        return True

    def _ensure_loaded(self, target_id: str):
        with self._lock:
            if target_id in self._cache and target_id not in self._unreadable:
                return
        with self._io_lock:
            with self._lock:
                if target_id not in self._cache or target_id in self._unreadable:
                    self._read_disk_locked(target_id)

    def load(self, target_id: str):
        """Baca ulang dari SQLite (dipanggil saat chat dibuka). Perubahan tertunda di-flush dulu."""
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

    # ------------------------------------------------------------------
    # Simpan inkremental (di thread latar)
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

    def _snapshot_ops_locked(self, target_id: str):
        """Ambil dan salin dangkal operasi tertunda di bawah _lock agar enkripsi aman di luar _lock."""
        if target_id not in self._cache or target_id in self._unreadable:
            return None
        raw = self._pending_ops.pop(target_id, None)
        if not raw:
            return None
        snap = []
        for op in raw:
            kind = op[0]
            if kind in ("append", "update"):
                _, seq, msg = op
                snap.append((kind, seq, dict(msg) if isinstance(msg, dict) else msg))
            elif kind == "delete":
                snap.append(op)
            elif kind == "replace":
                msgs = list(self._cache[target_id].get("messages", ()))
                seqs = list(self._seqs.get(target_id, ()))
                snap.append(("replace", [(s, dict(m) if isinstance(m, dict) else m) for s, m in zip(seqs, msgs)]))
        return raw, snap

    def _flush_ids(self, ids) -> bool:
        all_ok = True
        for target_id in ids:
            with self._cond:
                self._dirty.discard(target_id)
            raw_ops = None
            try:
                with self._io_lock:
                    with self._lock:
                        taken = self._snapshot_ops_locked(target_id)
                    if taken is None:
                        continue
                    raw_ops, snap_ops = taken
                    prepared = HistoryStore.prepare_ops(snap_ops)   # enkripsi per-baris di luar _lock
                    history_crypto.write_serialized((self._store, target_id), prepared)
                with self._cond:
                    self._error_reported = False
            except Exception as e:
                all_ok = False
                if raw_ops:
                    with self._lock:
                        self._pending_ops[target_id] = raw_ops + self._pending_ops.get(target_id, [])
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
        """Tulis semua yang tertunda SEKARANG (sinkron). Dipanggil saat keluar."""
        with self._cond:
            ids = list(self._dirty)
        if ids:
            self._flush_ids(ids)
        deadline = time.monotonic() + 10.0
        with self._cond:
            while self._writing and time.monotonic() < deadline:
                self._cond.wait(0.1)

    def stop(self):
        """Tulis semua yang tertunda, hentikan penulis latar, lalu tutup koneksi SQLite."""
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
        with self._lock:
            if target_id not in self._cache:
                return
            needs_reload = target_id in self._unreadable
            if not needs_reload and not self._pending_ops.get(target_id):
                self._pending_ops[target_id] = [("replace", None)]
        if needs_reload:
            self._ensure_loaded(target_id)
            with self._lock:
                if target_id in self._unreadable:
                    return
                if not self._pending_ops.get(target_id):
                    self._pending_ops[target_id] = [("replace", None)]
        self._schedule(target_id)

    # ------------------------------------------------------------------
    # Akses
    def cached_messages(self, target_id: str) -> list:
        with self._lock:
            return list(self._cache.get(target_id, {}).get("messages", ()))

    def cached_message_count(self, target_id: str) -> int:
        with self._lock:
            return len(self._cache.get(target_id, {}).get("messages", ()))

    def messages(self, target_id: str) -> list:
        self._ensure_loaded(target_id)
        return self.cached_messages(target_id)

    def find_message(self, target_id: str, msg_id: str, *, newest_first: bool = False) -> dict | None:
        self._ensure_loaded(target_id)
        with self._lock:
            messages = self._cache.get(target_id, {}).get("messages", ())
            if newest_first:
                messages = reversed(messages)
            return next((msg for msg in messages if msg.get("msg_id") == msg_id), None)

    def find_cached_message(self, msg_id: str) -> tuple[str | None, dict | None]:
        with self._lock:
            for target_id, data in self._cache.items():
                for msg in data.get("messages", ()):
                    if msg.get("msg_id") == msg_id:
                        return target_id, msg
        return None, None

    def _find_seq_locked(self, target_id: str, msg: dict):
        msgs = self._cache.get(target_id, {}).get("messages", ())
        seqs = self._seqs.get(target_id, ())
        # Mayoritas update terjadi pada pesan terbaru -> scan mundur jauh lebih cepat
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i] is msg:
                return seqs[i] if i < len(seqs) else None
        return None

    def append(self, target_id: str, msg_data: dict) -> dict | None:
        self._ensure_loaded(target_id)
        with self._lock:
            history_list = self._cache[target_id]["messages"]
            previous = history_list[-1] if history_list else None
            seq = self._next_seq.get(target_id, 0)
            self._next_seq[target_id] = seq + 1
            history_list.append(msg_data)
            self._seqs.setdefault(target_id, []).append(seq)
            if target_id in self._unreadable:
                self._unreadable[target_id].append(msg_data)
            else:
                self._pending_ops.setdefault(target_id, []).append(("append", seq, msg_data))
                self._schedule(target_id)
            return previous

    def update_message(self, target_id: str, msg: dict, changes: dict, *,
                       remove: tuple[str, ...] = (), persist: bool = True) -> None:
        with self._lock:
            msg.update(changes)
            for key in remove:
                msg.pop(key, None)
            if persist and target_id in self._cache and target_id not in self._unreadable:
                seq = self._find_seq_locked(target_id, msg)
                if seq is not None:
                    self._pending_ops.setdefault(target_id, []).append(("update", seq, msg))
                else:
                    self._pending_ops[target_id] = [("replace", None)]
        if persist:
            self.save(target_id)

    def remove(self, target_id: str, msg_data: dict) -> bool:
        self._ensure_loaded(target_id)
        with self._lock:
            msgs = self._cache[target_id]["messages"]
            seqs = self._seqs.get(target_id, [])
            idx = None
            for i in range(len(msgs) - 1, -1, -1):
                if msgs[i] is msg_data or msgs[i] == msg_data:
                    idx = i
                    break
            if idx is None:
                return False
            msgs.pop(idx)
            seq = seqs.pop(idx) if idx < len(seqs) else None
            if target_id in self._unreadable:
                try:
                    self._unreadable[target_id].remove(msg_data)
                except ValueError:
                    pass
            elif seq is not None:
                self._pending_ops.setdefault(target_id, []).append(("delete", seq))
            else:
                self._pending_ops[target_id] = [("replace", None)]
        self.save(target_id)
        _cleanup_message_artifacts([msg_data])
        return True

    # ------------------------------------------------------------------
    # Retensi & pembersihan
    def purge_cached(self, cutoff: float) -> set:
        changed = set()
        dropped = []
        with self._lock:
            for target_id, data in self._cache.items():
                messages = data.get("messages", [])
                seqs = self._seqs.get(target_id, [])
                kept_msgs, kept_seqs, del_seqs = [], [], []
                for i, m in enumerate(messages):
                    seq = seqs[i] if i < len(seqs) else None
                    if _is_older(m, cutoff):
                        dropped.append(m)
                        if seq is not None:
                            del_seqs.append(seq)
                    else:
                        kept_msgs.append(m)
                        if seq is not None:
                            kept_seqs.append(seq)
                if len(kept_msgs) != len(messages):
                    messages[:] = kept_msgs
                    self._seqs[target_id] = kept_seqs
                    if del_seqs and len(kept_seqs) == len(kept_msgs):
                        ops = self._pending_ops.setdefault(target_id, [])
                        ops.extend(("delete", s) for s in del_seqs)
                    else:
                        self._pending_ops[target_id] = [("replace", None)]
                    changed.add(target_id)
                if target_id in self._unreadable:
                    self._unreadable[target_id] = [
                        m for m in self._unreadable[target_id] if not _is_older(m, cutoff)
                    ]
        for target_id in changed:
            self.save(target_id)
        if dropped:
            _cleanup_message_artifacts(dropped)
        return changed

    def purge_files(self, cutoff: float, should_continue=lambda: True) -> int:
        """Bersihkan pesan lama untuk chat yang TIDAK ada di memori via query SQLite terindeks."""
        if not should_continue():
            return 0
        removed = 0
        dropped = []
        with self._io_lock:
            with self._lock:
                cached_ids = set(self._cache.keys())
            try:
                cnt, db_dropped = self._store.purge_older_than(cutoff, exclude_targets=cached_ids)
                removed += cnt
                dropped.extend(db_dropped)
            except Exception as e:
                userdata.log_exception("SQLite history retention failed", e, "WARN")
        if dropped:
            _cleanup_message_artifacts(dropped)
        return removed

    def has_history(self, target_id: str) -> bool:
        self._ensure_loaded(target_id)
        with self._lock:
            return bool(self._cache.get(target_id, {}).get("messages")) or target_id in self._unreadable

    def purge_groups(self, keep_ids=None) -> int:
        """Hapus histori grup sementara di SQLite, cache, dan antrean dirty."""
        keep_stems = {userdata.file_stem_for_id(gid).lower() for gid in (keep_ids or ())}
        removed = 0
        with self._io_lock:
            with self._lock:
                for tid in list(self._cache.keys()):
                    stem = userdata.file_stem_for_id(tid).lower()
                    if stem.startswith("group-") and stem not in keep_stems:
                        self._cache.pop(tid, None)
                        self._seqs.pop(tid, None)
                        self._next_seq.pop(tid, None)
                        self._pending_ops.pop(tid, None)
                        self._unreadable.pop(tid, None)
                        with self._cond:
                            self._dirty.discard(tid)
            try:
                removed += self._store.purge_groups(keep_stems)
            except Exception as _exc:
                userdata.log_ignored("purge_groups", _exc)
            # Bersihkan juga file .json grup lama jika masih ada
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
        """Hapus SELURUH histori chat ini (cache, SQLite, dan artefak internal voicenotes/clipboard)."""
        dropped = []
        with self._io_lock:
            with self._cond:
                self._dirty.discard(target_id)
            with self._lock:
                cached = self._cache.pop(target_id, None)
                self._seqs.pop(target_id, None)
                self._next_seq.pop(target_id, None)
                self._pending_ops.pop(target_id, None)
                self._unreadable.pop(target_id, None)
                if cached and isinstance(cached.get("messages"), list):
                    dropped.extend(cached["messages"])
            try:
                deleted, db_dropped = self._store.delete_chat(target_id)
                if not dropped:
                    dropped.extend(db_dropped)
            except Exception as e:
                userdata.log(f"[WARN] Failed to delete history {target_id!r}: {type(e).__name__}: {e}")
                deleted = False
        if dropped:
            _cleanup_message_artifacts(dropped)
        return deleted


def _cleanup_message_artifacts(messages):
    """Hapus file internal milik pesan yang dihapus (hanya di dalam VOICE_DIR / CLIPBOARD_DIR)."""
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
                pass
