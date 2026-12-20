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
_video_thumb_failed = OrderedDict()    # (abspath, mtime_ns, size) -> True
_VIDEO_FAILED_MAX = 500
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
        _mem_fast.clear()
        _video_thumb_failed.clear()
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


# ----------------------------------------------------------------------
# Helper untuk galeri tervirtualisasi (aman dipanggil dari background thread):
# worker thread hanya memproduksi QImage (thread-safe), GUI thread mengubahnya ke QPixmap.

def peek_cached_thumbnail(path: str, dpr: float = 1.0):
    """Cek cache memori cepat tanpa decode disk/file. Return (QPixmap, QSize) atau (None, None)."""
    try:
        abs_path = os.path.abspath(path)
        st = os.stat(abs_path)
        fast_key = (abs_path, st.st_mtime_ns, st.st_size, max(50, round(dpr * 100)))
        hit = _mem_fast_get(fast_key)
        return hit if hit is not None else (None, None)
    except OSError:
        return None, None


def load_thumbnail_image(path: str, dpr: float = 1.0):
    """Muat thumbnail gambar sebagai QImage (thread-safe, pakai cache disk .thm yang sama).
    Return (QImage, QSize ukuran logis) atau (None, None)."""
    try:
        abs_path = os.path.abspath(path)
        st = os.stat(abs_path)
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
        img = _disk_read(key)
        if img is None:
            rd = QImageReader(abs_path)
            rd.setAutoTransform(True)
            rd.setScaledSize(phys.transposed() if swapped else phys)
            img = rd.read()
            if img.isNull():
                return None, None
            if img.size() != phys:
                img = img.scaled(phys, Qt.AspectRatioMode.KeepAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation)
            _disk_write(key, img)
        actual_shown = QSize(max(1, round(img.width() / dpr)), max(1, round(img.height() / dpr)))
        return img, actual_shown
    except FileNotFoundError:
        return None, None
    except Exception as _exc:
        userdata.log_ignored("load_thumbnail_image", _exc)
        return None, None


def cache_thumbnail_image(path: str, dpr: float, img: QImage):
    """Simpan QImage hasil worker ke cache QPixmap memori (harus dipanggil di GUI thread)."""
    pm = QPixmap.fromImage(img)
    pm.setDevicePixelRatio(dpr)
    shown = QSize(max(1, round(img.width() / dpr)), max(1, round(img.height() / dpr)))
    try:
        abs_path = os.path.abspath(path)
        st = os.stat(abs_path)
        fast_key = (abs_path, st.st_mtime_ns, st.st_size, max(50, round(dpr * 100)))
        key = hashlib.sha1(
            f"{abs_path}|{st.st_mtime_ns}|{st.st_size}|{max(img.width(), img.height())}".encode("utf-8")
        ).hexdigest()
        _mem_put(key, pm, shown, fast_key=fast_key)
    except OSError:
        pass
    return pm, shown


def _video_fast_key(abs_path: str, st, phys_px: int):
    return ("vid", abs_path, st.st_mtime_ns, st.st_size, int(phys_px))


def _video_disk_key(abs_path: str, st, phys_px: int) -> str:
    return hashlib.sha1(
        f"vid|{abs_path}|{st.st_mtime_ns}|{st.st_size}|{int(phys_px)}".encode("utf-8")
    ).hexdigest()


def peek_cached_video_thumbnail(path: str, phys_px: int = 160):
    """Cek cache memori cepat untuk thumbnail video. Return (QPixmap, QSize) atau (None, None)."""
    try:
        abs_path = os.path.abspath(path)
        st = os.stat(abs_path)
        hit = _mem_fast_get(_video_fast_key(abs_path, st, phys_px))
        return hit if hit is not None else (None, None)
    except OSError:
        return None, None


def cache_video_thumbnail_image(path: str, phys_px: int, dpr: float, img: QImage):
    """Simpan QImage thumbnail video ke cache memori (GUI thread)."""
    pm = QPixmap.fromImage(img)
    pm.setDevicePixelRatio(dpr)
    shown = QSize(max(1, round(img.width() / dpr)), max(1, round(img.height() / dpr)))
    try:
        abs_path = os.path.abspath(path)
        st = os.stat(abs_path)
        _mem_put(_video_disk_key(abs_path, st, phys_px), pm, shown,
                 fast_key=_video_fast_key(abs_path, st, phys_px))
    except OSError:
        pass
    return pm, shown


def _win_shell_thumbnail(abs_path: str, phys_px: int):
    """Ekstrak thumbnail bawaan Windows (IShellItemImageFactory) sebagai QImage, atau None."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    COINIT_APARTMENTTHREADED = 0x2
    SIIGBF_BIGGERSIZEOK = 0x00000001
    SIIGBF_THUMBNAILONLY = 0x00000008
    DIB_RGB_COLORS = 0
    BI_RGB = 0

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class SIZE(ctypes.Structure):
        _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

    class BITMAP(ctypes.Structure):
        _fields_ = [
            ("bmType", wintypes.LONG),
            ("bmWidth", wintypes.LONG),
            ("bmHeight", wintypes.LONG),
            ("bmWidthBytes", wintypes.LONG),
            ("bmPlanes", wintypes.WORD),
            ("bmBitsPixel", wintypes.WORD),
            ("bmBits", ctypes.c_void_p),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    # IID_IShellItemImageFactory = {bcc18b79-ba16-442f-80c4-8a59c30c463b}
    iid = GUID(
        0xBCC18B79, 0xBA16, 0x442F,
        (ctypes.c_ubyte * 8)(0x80, 0xC4, 0x8A, 0x59, 0xC3, 0x0C, 0x46, 0x3B),
    )

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    gdi32 = ctypes.windll.gdi32
    user32 = ctypes.windll.user32

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    shell32.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_long

    gdi32.GetObjectW.argtypes = [wintypes.HGDIOBJ, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetObjectW.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    hr_init = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    should_uninit = hr_init in (0, 1)   # S_OK / S_FALSE
    factory = ctypes.c_void_p()
    hbitmap = wintypes.HBITMAP()
    try:
        hr = shell32.SHCreateItemFromParsingName(abs_path, None, ctypes.byref(iid), ctypes.byref(factory))
        if hr != 0 or not factory.value:
            return None
        vtable = ctypes.cast(factory.value, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        get_image_fn = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, SIZE, wintypes.INT, ctypes.POINTER(wintypes.HBITMAP),
        )(vtable[3])
        hr = get_image_fn(
            factory.value,
            SIZE(int(phys_px), int(phys_px)),
            SIIGBF_THUMBNAILONLY | SIIGBF_BIGGERSIZEOK,
            ctypes.byref(hbitmap),
        )
        if hr != 0 or not hbitmap.value:
            return None
        bm = BITMAP()
        if not gdi32.GetObjectW(hbitmap, ctypes.sizeof(bm), ctypes.byref(bm)):
            return None
        w, h = int(bm.bmWidth), int(bm.bmHeight)
        if w <= 0 or h <= 0 or w > 4096 or h > 4096:
            return None
        bih = BITMAPINFOHEADER()
        bih.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bih.biWidth = w
        bih.biHeight = -h       # top-down DIB
        bih.biPlanes = 1
        bih.biBitCount = 32
        bih.biCompression = BI_RGB
        buf = (ctypes.c_ubyte * (w * h * 4))()
        hdc = user32.GetDC(None)
        if not hdc:
            return None
        try:
            lines = gdi32.GetDIBits(hdc, hbitmap, 0, h, buf, ctypes.byref(bih), DIB_RGB_COLORS)
        finally:
            user32.ReleaseDC(None, hdc)
        if lines <= 0:
            return None
        raw = bytes(buf)
        # Windows Shell video thumbnails sering mengisi channel alpha dengan 0 (RGB32 lama).
        fmt = QImage.Format.Format_ARGB32 if any(raw[3::4]) else QImage.Format.Format_RGB32
        img = QImage(raw, w, h, w * 4, fmt).copy()
        if img.isNull():
            return None
        if max(img.width(), img.height()) > phys_px:
            img = img.scaled(
                phys_px, phys_px,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        return img
    except Exception as _exc:
        userdata.log_ignored("_win_shell_thumbnail", _exc)
        return None
    finally:
        if hbitmap.value:
            gdi32.DeleteObject(hbitmap)
        if factory.value:
            try:
                vtable = ctypes.cast(factory.value, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
                release_fn(factory.value)
            except Exception:
                pass
        if should_uninit:
            ole32.CoUninitialize()


def load_video_thumbnail_image(path: str, phys_px: int = 160):
    """Muat thumbnail video dari cache disk (.thm) atau Windows Shell thumbnail, lalu simpan ke cache.
    Thread-safe (return QImage atau None)."""
    try:
        abs_path = os.path.abspath(path)
        st = os.stat(abs_path)
        fail_key = (abs_path, st.st_mtime_ns, st.st_size)
        with _mem_lock:
            if fail_key in _video_thumb_failed:
                return None
        key = _video_disk_key(abs_path, st, phys_px)
        img = _disk_read(key)
        if img is not None:
            return img
        img = _win_shell_thumbnail(abs_path, phys_px)
        if img is None or img.isNull():
            with _mem_lock:
                _video_thumb_failed[fail_key] = True
                _video_thumb_failed.move_to_end(fail_key)
                while len(_video_thumb_failed) > _VIDEO_FAILED_MAX:
                    _video_thumb_failed.popitem(last=False)
            return None
        _disk_write(key, img)
        return img
    except FileNotFoundError:
        return None
    except Exception as _exc:
        userdata.log_ignored("load_video_thumbnail_image", _exc)
        return None
