"""Thumbnail gambar chat: satu-satunya cache gambar aplikasi.

Gambar besar tidak di-decode penuh tiap bubble dirender: header dibaca murah (QImageReader.size)
untuk tahu ukuran tampil, thumbnail dibuat sekali (decode langsung ke ukuran kecil), lalu dipakai
ulang dari dua lapis cache:
  1. memori: LRU QPixmap, supaya chat dengan banyak gambar tidak decode ulang saat di-scroll;
  2. disk: PNG kecil TERENKRIPSI (vault) di folder data, supaya tidak decode gambar asli lagi
     setelah aplikasi dibuka ulang. Ukurannya dibatasi (file terlama dibuang lebih dulu).
Cache aman dihapus kapan saja; ia dibuat ulang dari gambar aslinya."""
import base64
import hashlib
import os
import threading
from collections import OrderedDict

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
from PySide6.QtGui import QImage, QImageIOHandler, QImageReader, QPixmap

from data import userdata as userdata
from core import vault as vault
from networking.sanitize import clean_image_preview

THUMB_MAX = 200                        # ukuran tampil (px logis)
THUMB_DIR = os.path.join(userdata.DATA_DIR, "thumbs")
MEM_CACHE_ITEMS = 300                  # jumlah thumbnail di memori
DISK_CACHE_MAX_BYTES = 64 * 1024 * 1024
_PRUNE_EVERY = 50                      # cek ukuran disk tiap sekian tulisan

_mem = OrderedDict()                   # key -> (QPixmap, QSize)
_mem_fast = OrderedDict()              # (abspath, mtime_ns, size, dpr_key) -> (QPixmap, QSize)
_mem_lock = threading.Lock()
_writes = 0


def _display_size(src_w: int, src_h: int) -> QSize:
    if src_w <= 0 or src_h <= 0:
        return QSize(THUMB_MAX, THUMB_MAX)
    scale = min(THUMB_MAX / src_w, THUMB_MAX / src_h, 1.0)
    return QSize(max(1, round(src_w * scale)), max(1, round(src_h * scale)))


def _key(path: str, dpr_px: int) -> str:
    st = os.stat(path)
    raw = f"{os.path.abspath(path)}|{st.st_mtime_ns}|{st.st_size}|{dpr_px}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _disk_path(key: str) -> str:
    return os.path.join(THUMB_DIR, key + ".thm")


def _mem_get(key):
    with _mem_lock:
        item = _mem.get(key)
        if item is not None:
            _mem.move_to_end(key)
        return item


def _mem_put(key, pm, shown, fast_key=None):
    with _mem_lock:
        _mem[key] = (pm, shown)
        _mem.move_to_end(key)
        while len(_mem) > MEM_CACHE_ITEMS:
            _mem.popitem(last=False)
        if fast_key is not None:
            _mem_fast[fast_key] = (pm, shown)
            _mem_fast.move_to_end(fast_key)
            while len(_mem_fast) > MEM_CACHE_ITEMS:
                _mem_fast.popitem(last=False)


def _mem_fast_get(fast_key):
    with _mem_lock:
        item = _mem_fast.get(fast_key)
        if item is not None:
            _mem_fast.move_to_end(fast_key)
        return item


def _disk_read(key: str):
    """QImage dari cache disk, atau None. Berkas rusak/kunci lain dibuang diam-diam."""
    p = _disk_path(key)
    try:
        with open(p, "rb") as f:
            raw = f.read()
        img = QImage.fromData(vault.decrypt(raw), "PNG")
        if not img.isNull():
            return img
    except FileNotFoundError:
        return None
    except Exception as _exc:
        userdata.log_ignored("_disk_read", _exc)
    try:
        os.remove(p)
    except OSError as _exc:
        userdata.log_ignored("_disk_read", _exc)
    return None


def _disk_write(key: str, img: QImage):
    global _writes
    try:
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        try:
            if not img.save(buf, "PNG"):
                return
            raw = bytes(buf.data())
        finally:
            buf.close()
        os.makedirs(THUMB_DIR, exist_ok=True)
        userdata.atomic_write_bytes(_disk_path(key), vault.encrypt(raw))
        with _mem_lock:
            _writes += 1
            should_prune = (_writes % _PRUNE_EVERY == 0)
        if should_prune:
            _prune_disk()
    except Exception as _exc:
        userdata.log_ignored("_disk_write", _exc)


def _prune_disk():
    """Buang thumbnail terlama bila total ukuran melebihi batas."""
    try:
        entries = []
        total = 0
        for n in os.listdir(THUMB_DIR):
            fp = os.path.join(THUMB_DIR, n)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, fp))
            total += st.st_size
        entries.sort()
        for _mtime, size, fp in entries:
            if total <= DISK_CACHE_MAX_BYTES:
                break
            try:
                os.remove(fp)
                total -= size
            except OSError as _exc:
                userdata.log_ignored("_prune_disk", _exc)
    except OSError as _exc:
        userdata.log_ignored("_prune_disk", _exc)


def disk_cache_stats() -> tuple:
    """(jumlah file, total byte) cache thumbnail di disk."""
    files = size = 0
    try:
        for entry in os.scandir(THUMB_DIR):
            try:
                if entry.is_file(follow_symlinks=False):
                    files += 1
                    size += entry.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return files, size


def clear_cache() -> tuple:
    """Kosongkan cache thumbnail (memori dan disk). Aman kapan saja: thumbnail dibuat ulang dari gambar
    aslinya saat dibutuhkan. Return (jumlah file dihapus, byte dibebaskan)."""
    with _mem_lock:
        _mem.clear()
    removed = freed = 0
    try:
        entries = list(os.scandir(THUMB_DIR))
    except OSError:
        return 0, 0
    for entry in entries:
        try:
            if entry.is_file(follow_symlinks=False):
                size = entry.stat().st_size
                os.remove(entry.path)
                removed += 1
                freed += size
        except OSError as _exc:
            userdata.log_ignored("clear_cache", _exc)
    return removed, freed


def load_thumbnail(path: str, dpr: float = 1.0):
    """Return (QPixmap, QSize ukuran logis) atau (None, None) bila gagal."""
    try:
        abs_path = os.path.abspath(path)
        st = os.stat(abs_path)
        fast_key = (abs_path, st.st_mtime_ns, st.st_size, max(50, round(dpr * 100)))
        fast_hit = _mem_fast_get(fast_key)
        if fast_hit is not None:
            return fast_hit

        reader = QImageReader(abs_path)
        reader.setAutoTransform(True)
        src = reader.size()
        if not src.isValid():
            return None, None
        trans = reader.transformation()
        swapped = bool(trans & QImageIOHandler.Transformation.TransformationRotate90)
        if swapped:
            src = src.transposed()
        shown = _display_size(src.width(), src.height())
        phys = QSize(max(1, round(shown.width() * dpr)), max(1, round(shown.height() * dpr)))

        key = hashlib.sha1(
            f"{abs_path}|{st.st_mtime_ns}|{st.st_size}|{max(phys.width(), phys.height())}".encode("utf-8")
        ).hexdigest()
        hit = _mem_get(key)
        if hit is not None:
            _mem_put(key, hit[0], hit[1], fast_key=fast_key)
            return hit

        img = _disk_read(key)
        if img is None:
            rd = QImageReader(abs_path)
            rd.setAutoTransform(True)
            rd.setScaledSize(phys.transposed() if swapped else phys)  # decode langsung kecil (pra-rotasi)
            img = rd.read()
            if img.isNull():
                return None, None
            if img.size() != phys:
                img = img.scaled(phys, Qt.AspectRatioMode.KeepAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation)
            _disk_write(key, img)
        pm = QPixmap.fromImage(img)
        pm.setDevicePixelRatio(dpr)
        actual_shown = QSize(max(1, round(img.width() / dpr)), max(1, round(img.height() / dpr)))
        _mem_put(key, pm, actual_shown, fast_key=fast_key)
        return pm, actual_shown
    except Exception as _exc:
        userdata.log_ignored("load_thumbnail", _exc)
        return None, None


def make_image_preview(path: str) -> str:
    """Buat thumbnail JPEG untuk tawaran gambar dari cache thumbnail lokal."""
    pixmap, _size = load_thumbnail(path)
    if pixmap is None:
        return ""
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    try:
        if not pixmap.save(buf, "JPEG", 60):
            return ""
        raw = bytes(buf.data().toBase64()).decode("ascii")
    finally:
        buf.close()
    return clean_image_preview(raw)


def load_image_preview(encoded: str):
    """Baca JPEG dari tawaran setelah memeriksa panjang data dan dimensi gambar."""
    encoded = clean_image_preview(encoded)
    if not encoded:
        return None, None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None, None
    buf = QBuffer()
    buf.setData(QByteArray(raw))
    buf.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buf, b"JPEG")
    reader.setAutoDetectImageFormat(False)
    size = reader.size()
    if size.isEmpty() or max(size.width(), size.height()) > THUMB_MAX:
        return None, None
    image = reader.read()
    if image.isNull():
        return None, None
    return QPixmap.fromImage(image), size
