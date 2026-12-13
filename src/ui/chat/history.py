"""HistoryManager: baca/tulis histori chat (terenkripsi lewat history_crypto).

Penulisan dilakukan di THREAD LATAR dan digabung (debounce ~0.3 detik): thread UI hanya menandai
chat "kotor", sedangkan serialisasi, enkripsi, dan fsync terjadi di thread penulis. Tanpa itu,
setiap pesan masuk dan setiap perubahan status (pending, delivered) menulis ulang seluruh file di
thread UI. flush()/stop() menulis semua yang tertunda dan WAJIB dipanggil saat aplikasi keluar
(sudah dipasang ke aboutToQuit dan atexit). Kalau proses mati paksa, paling banyak ~0.3 detik
terakhir yang hilang.

Aturan penting: histori sebuah chat SELALU dimuat dari disk sebelum diubah. Dulu append()
membuat cache kosong bila chat belum dibuka sejak aplikasi start, lalu menyimpannya, sehingga
satu pesan masuk menimpa seluruh histori lama (3 pesan jadi 1).
"""
import atexit
import time
import os
import threading

from data import history_crypto as history_crypto
from data import userdata as userdata


SAVE_DELAY = 0.3   # detik: jeda penggabungan tulis berturut-turut ke chat yang sama


def _is_older(msg, cutoff: float) -> bool:
    """True kalau pesan punya waktu (epoch) dan lebih tua dari `cutoff`. Pesan tanpa waktu (histori
    versi lama) tidak pernah dianggap tua karena umurnya tidak diketahui."""
    epoch = msg.get("epoch") if isinstance(msg, dict) else None
    return isinstance(epoch, (int, float)) and 0 < epoch < cutoff


class HistoryManager:
    def __init__(self, base_dir: str = userdata.HISTORY_DIR, on_error=None):
        self.base_dir = base_dir
        # target_id -> {"messages": [...]}. Diakses langsung oleh LanChatUI
        # lewat property `chat_histories` (kompromi: pemisahan file, belum
        # enkapsulasi penuh).
        self._cache = {}
        # target_id -> pesan yang masuk saat file histori tidak bisa DIBACA (mis. terkunci).
        # Disimpan di memori, lalu digabung ke isi file begitu file bisa dibaca lagi.
        # Selama itu file TIDAK ditulis, supaya histori yang sehat tidak tertimpa.
        self._unreadable = {}
        self._lock = threading.RLock()
        self.on_error = on_error          # fungsi(str) untuk memberi tahu UI bila simpan gagal
        self.last_error = ""
        # Penulis latar. Urutan kunci SELALU: _io_lock -> _lock (tidak pernah sebaliknya).
        self._io_lock = threading.Lock()  # menyerialkan tulis/hapus file histori
        self._cond = threading.Condition(threading.Lock())   # melindungi _dirty / _stopping
        self._dirty = set()               # target_id yang belum tertulis ke disk
        self._stopping = False
        self._writing = False             # penulis latar sedang menulis satu batch (sudah keluar dari _dirty)
        self._writer = None
        self._error_reported = False
        atexit.register(self.flush)

    def _filepath(self, target_id: str) -> str:
        os.makedirs(self.base_dir, exist_ok=True)
        path = os.path.join(self.base_dir, f"{userdata.file_stem_for_id(target_id)}.json")
        if not os.path.exists(path):
            self._adopt_legacy_file(target_id, path)
        return path

    def _adopt_legacy_file(self, target_id: str, new_path: str):
        """Versi lama menamai file dari id dengan mempertahankan huruf besar/kecil
        (mis. BROADCAST-ALL.json). Kalau file bernama lama ada, ganti namanya SEKALI ke
        nama baru supaya histori lama tetap terbaca. Tidak pernah menimpa file baru."""
        legacy = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(target_id))
        old_path = os.path.join(self.base_dir, f"{legacy}.json")
        if old_path == new_path:
            return
        # NTFS tidak membedakan huruf besar/kecil: pastikan itu benar-benar file lain
        # dengan nama sama persis di daftar folder, bukan new_path sendiri.
        try:
            if legacy + ".json" in os.listdir(self.base_dir) and not os.path.exists(new_path):
                os.replace(old_path, new_path)
                userdata.log(f"[INFO] History {legacy}.json was renamed to {os.path.basename(new_path)}")
        except OSError as e:
            userdata.log(f"[WARN] Failed to move the old history {old_path!r}: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------
    # Muat
    def _read_disk_locked(self, target_id: str) -> bool:
        """Isi cache dari disk. False kalau file ada tetapi tidak bisa dibaca."""
        try:
            data = history_crypto.load_history_decrypted(self._filepath(target_id))
        except OSError as e:
            userdata.log(f"[WARN] History {target_id!r} cannot be read right now: {type(e).__name__}: {e}")
            self._unreadable.setdefault(target_id, [])
            self._cache.setdefault(target_id, {"messages": []})
            return False
        pending = self._unreadable.pop(target_id, [])
        data["messages"].extend(pending)
        self._cache[target_id] = data
        if pending:
            self._schedule(target_id)
        return True

    def _ensure_loaded(self, target_id: str):
        """Pastikan cache target ini berisi isi file di disk (bukan daftar kosong)."""
        with self._lock:
            if target_id not in self._cache or target_id in self._unreadable:
                self._read_disk_locked(target_id)

    def load(self, target_id: str):
        """Baca ulang dari disk (dipanggil saat chat dibuka). Perubahan yang masih menunggu
        penulis latar ditulis dulu, supaya pembacaan ulang tidak membuangnya."""
        self._flush_ids([target_id])
        with self._lock:
            self._read_disk_locked(target_id)

    # ------------------------------------------------------------------
    # Simpan (di thread latar)
    def _schedule(self, target_id: str):
        """Tandai chat ini perlu ditulis; penulis latar menggabungkan tulis berturut-turut."""
        with self._cond:
            if self._stopping:
                return
            self._dirty.add(target_id)
            if self._writer is None or not self._writer.is_alive():
                self._writer = threading.Thread(target=self._writer_loop, name="history-writer", daemon=True)
                self._writer.start()
            self._cond.notify_all()

    def _writer_loop(self):
        while True:
            with self._cond:
                while not self._dirty and not self._stopping:
                    self._cond.wait()
                if self._stopping and not self._dirty:
                    return
                if not self._stopping:
                    self._cond.wait(SAVE_DELAY)      # beri waktu pesan berikutnya ikut tergabung
                batch = list(self._dirty)
                self._dirty.clear()
                self._writing = True
            try:
                self._flush_ids(batch, from_writer=True)
            finally:
                with self._cond:
                    self._writing = False
                    self._cond.notify_all()

    def _serialize_locked(self, target_id: str):
        """JSON histori target ini, atau None bila tidak perlu ditulis. Pemanggil memegang _lock.
        UI boleh mengubah dict pesan tanpa kunci; kalau itu terjadi di tengah serialisasi, coba lagi."""
        if target_id not in self._cache or target_id in self._unreadable:
            return None
        for attempt in range(3):
            try:
                return history_crypto.serialize_history(self._cache[target_id])
            except (RuntimeError, ValueError):
                if attempt == 2:
                    raise
        return None

    def _flush_ids(self, ids, from_writer: bool = False):
        for target_id in ids:
            with self._cond:
                self._dirty.discard(target_id)
            try:
                with self._io_lock:
                    with self._lock:
                        path = self._filepath(target_id) if target_id in self._cache else None
                        payload = self._serialize_locked(target_id) if path else None
                    if payload is None:
                        continue
                    history_crypto.write_serialized(path, payload)   # enkripsi + fsync di luar _lock
                self._error_reported = False
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                userdata.log(f"[WARN] Failed to save history {target_id!r}: {self.last_error}")
                with self._cond:
                    self._dirty.add(target_id)       # dicoba lagi pada flush/perubahan berikutnya
                if self.on_error and not self._error_reported:
                    self._error_reported = True      # satu pemberitahuan, bukan tiap percobaan
                    try:
                        self.on_error(f"Chat history could not be saved ({self.last_error}). "
                                      "Check the disk space and the data folder permissions.")
                    except Exception as _exc:
                        userdata.log_ignored("_flush_ids", _exc)

    def flush(self):
        """Tulis semua yang tertunda SEKARANG (sinkron). Dipanggil saat keluar."""
        with self._cond:
            ids = list(self._dirty)
        if ids:
            self._flush_ids(ids)
        # Batch yang sedang ditulis penulis latar sudah keluar dari _dirty: tunggu sampai selesai,
        # kalau tidak flush() kembali sebelum datanya benar-benar ada di disk.
        deadline = time.monotonic() + 10.0
        with self._cond:
            while self._writing and time.monotonic() < deadline:
                self._cond.wait(0.1)

    def stop(self):
        """Tulis semua yang tertunda lalu hentikan penulis latar."""
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            writer = self._writer
        if writer is not None and writer.is_alive() and writer is not threading.current_thread():
            writer.join(5.0)
        self.flush()

    def save(self, target_id: str):
        with self._lock:
            if target_id not in self._cache:
                return
            if target_id in self._unreadable:
                self._read_disk_locked(target_id)       # coba lagi; kalau masih gagal, jangan menulis
                if target_id in self._unreadable:
                    return
        self._schedule(target_id)

    # ------------------------------------------------------------------
    # Akses
    def messages(self, target_id: str) -> list:
        self._ensure_loaded(target_id)
        with self._lock:
            return self._cache.get(target_id, {}).get("messages", [])

    def append(self, target_id: str, msg_data: dict) -> list:
        """Tambah pesan lalu simpan. Return list pesan target itu."""
        with self._lock:
            self._ensure_loaded(target_id)
            history_list = self._cache[target_id]["messages"]
            history_list.append(msg_data)
            if target_id in self._unreadable:
                self._unreadable[target_id].append(msg_data)
            else:
                self._schedule(target_id)
            return history_list

    def remove(self, target_id: str, msg_data: dict) -> bool:
        """Hapus satu pesan lalu simpan. False kalau pesan tidak ditemukan."""
        with self._lock:
            self._ensure_loaded(target_id)
            try:
                self._cache[target_id]["messages"].remove(msg_data)
            except ValueError:
                return False
            self.save(target_id)
            return True

    # ------------------------------------------------------------------
    # Retensi: buang ENTRI pesan (teks dan bubble file) yang lebih tua dari cutoff. File yang
    # ditunjuk bubble tidak pernah disentuh.
    def purge_cached(self, cutoff: float) -> set:
        """Bersihkan chat yang ada di memori. Panggil dari thread UI. Return id chat yang berubah."""
        changed = set()
        with self._lock:
            for target_id, data in self._cache.items():
                messages = data.get("messages", [])
                kept = [m for m in messages if not _is_older(m, cutoff)]
                if len(kept) != len(messages):
                    messages[:] = kept          # list yang sama: referensi pemanggil tetap berlaku
                    changed.add(target_id)
        for target_id in changed:
            self.save(target_id)
        return changed

    def purge_files(self, cutoff: float, should_continue=lambda: True) -> int:
        """Bersihkan file histori chat yang TIDAK ada di memori (aman dipanggil dari thread latar;
        chat di memori diurus purge_cached). File yang tidak bisa dibaca sekarang dilewati.
        Return jumlah pesan yang dibuang."""
        try:
            names = os.listdir(self.base_dir)
        except OSError as _exc:
            userdata.log_ignored("purge_files", _exc)
            return 0
        removed = 0
        for name in names:
            if not name.endswith(".json"):
                continue
            if not should_continue():
                break
            path = os.path.join(self.base_dir, name)
            try:
                with self._io_lock:             # urutan kunci: _io_lock -> _lock
                    with self._lock:
                        cached = {os.path.normcase(f"{userdata.file_stem_for_id(t)}.json") for t in self._cache}
                        if os.path.normcase(name) in cached or not os.path.isfile(path):
                            continue
                        data = history_crypto.load_history_decrypted(path)
                        messages = data["messages"]
                        kept = [m for m in messages if not _is_older(m, cutoff)]
                        if len(kept) != len(messages):
                            data["messages"] = kept
                            history_crypto.write_serialized(path, history_crypto.serialize_history(data))
                            removed += len(messages) - len(kept)
            except Exception as e:
                userdata.log_exception(f"History retention for {name!r} failed", e, "WARN")
        return removed

    def has_history(self, target_id: str) -> bool:
        """True kalau chat ini punya pesan, ATAU filenya tidak bisa dibaca sekarang (dianggap ada,
        supaya pemanggil tidak menghapus apa pun berdasarkan dugaan)."""
        messages = self.messages(target_id)
        with self._lock:
            return bool(messages) or target_id in self._unreadable

    def purge_groups(self, keep_ids=None) -> int:
        """Hapus histori grup sementara di disk. Fixed group di `keep_ids` dipertahankan."""
        keep_stems = {userdata.file_stem_for_id(gid) for gid in (keep_ids or ())}
        removed = 0
        with self._io_lock:
            try:
                names = os.listdir(self.base_dir)
            except OSError as _exc:
                userdata.log_ignored("purge_groups", _exc)
                return 0
            for name in names:
                if name.startswith("group-") and name.endswith(".json"):
                    if os.path.splitext(name)[0] in keep_stems:
                        continue
                    try:
                        os.remove(os.path.join(self.base_dir, name))
                        removed += 1
                    except OSError as _exc:
                        userdata.log_ignored("purge_groups", _exc)
        return removed

    def delete(self, target_id: str) -> bool:
        """Hapus SELURUH histori chat ini (cache dan file). Dipakai saat peer dihapus."""
        with self._io_lock:        # tunggu penulisan yang sedang berjalan; urutan kunci: _io_lock -> _lock
            with self._cond:
                self._dirty.discard(target_id)
            with self._lock:
                self._cache.pop(target_id, None)
                self._unreadable.pop(target_id, None)
                try:
                    os.remove(self._filepath(target_id))
                    return True
                except FileNotFoundError:
                    return False
                except OSError as e:
                    userdata.log(f"[WARN] Failed to delete history {target_id!r}: {type(e).__name__}: {e}")
                    return False
