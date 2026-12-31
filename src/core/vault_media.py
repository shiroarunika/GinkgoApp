"""Transparent vault-backed storage for managed media (voice notes, clipboard images, avatars)."""
from __future__ import annotations

import atexit
from collections import OrderedDict
from contextlib import contextmanager
import os
import tempfile
import threading
import uuid

from core import vault as vault
from data import userdata as userdata

_TOKEN_PREFIX = b"gAAAA"
_MAX_META_CACHE = 512

_cache_lock = threading.Lock()
_size_cache: OrderedDict[tuple[str, int, int], int] = OrderedDict()
_voice_meta_cache: OrderedDict[tuple[str, int, int], tuple[int, int] | None] = OrderedDict()
_temp_files: set[str] = set()


def _managed_dirs() -> tuple[str, ...]:
    return (
        userdata.VOICE_DIR,
        userdata.CLIPBOARD_DIR,
        userdata.MY_PROFILE_DIR,
        userdata.PEER_PHOTO_DIR,
        userdata.DEFAULT_AVATAR_DIR,
    )


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def is_managed_path(path: str) -> bool:
    if not path:
        return False
    try:
        target = _norm(path)
    except (OSError, ValueError):
        return False
    for folder in _managed_dirs():
        if not folder:
            continue
        try:
            root = _norm(folder)
            if os.path.commonpath([target, root]) == root:
                return True
        except ValueError:
            continue
    return False


def is_encrypted_bytes(raw: bytes) -> bool:
    return bool(raw) and raw.lstrip().startswith(_TOKEN_PREFIX)


def is_encrypted_file(path: str) -> bool:
    if not path:
        return False
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
        return is_encrypted_bytes(head)
    except OSError:
        return False


def _cache_put(cache: OrderedDict, key, value):
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _MAX_META_CACHE:
        cache.popitem(last=False)


def _invalidate_path(path: str):
    if not path:
        return
    try:
        key_path = _norm(path)
    except (OSError, ValueError):
        return
    with _cache_lock:
        for cache in (_size_cache, _voice_meta_cache):
            for k in [k for k in cache if k[0] == key_path]:
                del cache[k]


def _media_encryption_disabled() -> bool:
    try:
        from config import reader as configreader
        return bool(configreader.get_disable_file_encryption())
    except Exception:
        return False


def write_encrypted(path: str, raw: bytes) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    raw_bytes = bytes(raw)
    if _media_encryption_disabled():
        userdata.atomic_write_bytes(path, raw_bytes)
    else:
        token = vault.encrypt(raw_bytes, domain="media")
        userdata.atomic_write_bytes(path, token)
    _invalidate_path(path)
    try:
        st = os.stat(path)
        key = (_norm(path), st.st_mtime_ns, st.st_size)
        with _cache_lock:
            _cache_put(_size_cache, key, len(raw_bytes))
    except OSError:
        pass


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        raw = fh.read()
    data, _legacy = vault.decode_stored(raw, allow_plaintext=True, domain="media")
    return data


def logical_size(path: str) -> int:
    st = os.stat(path)
    if not is_encrypted_file(path):
        return st.st_size
    key = (_norm(path), st.st_mtime_ns, st.st_size)
    with _cache_lock:
        hit = _size_cache.get(key)
        if hit is not None:
            _size_cache.move_to_end(key)
            return hit
    size = len(read_bytes(path))
    with _cache_lock:
        _cache_put(_size_cache, key, size)
    return size


def cached_voicenote_meta(path: str, parser_fn):
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (_norm(path), st.st_mtime_ns, st.st_size)
    with _cache_lock:
        if key in _voice_meta_cache:
            _voice_meta_cache.move_to_end(key)
            return _voice_meta_cache[key]
    try:
        raw = read_bytes(path)
    except (OSError, vault.VaultError):
        return None
    parsed = parser_fn(raw)
    with _cache_lock:
        _cache_put(_voice_meta_cache, key, parsed)
        _cache_put(_size_cache, key, len(raw))
    return parsed


@contextmanager
def qimage_reader(path: str):
    """Yield a QImageReader backed by an in-memory QBuffer when the file is vault-encrypted."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QImageReader

    if is_encrypted_file(path):
        raw = read_bytes(path)
        buf = QBuffer()
        buf.setData(QByteArray(raw))
        buf.open(QIODevice.OpenModeFlag.ReadOnly)
        try:
            reader = QImageReader(buf)
            yield reader
        finally:
            buf.close()
    else:
        yield QImageReader(path)


def load_qimage(path: str):
    from PySide6.QtGui import QImage

    if not path:
        return QImage()
    if is_encrypted_file(path):
        try:
            raw = read_bytes(path)
        except (OSError, vault.VaultError):
            return QImage()
        img = QImage()
        img.loadFromData(raw)
        return img
    return QImage(path)


def load_qpixmap(path: str):
    from PySide6.QtGui import QPixmap

    if not path:
        return QPixmap()
    if is_encrypted_file(path):
        try:
            raw = read_bytes(path)
        except (OSError, vault.VaultError):
            return QPixmap()
        pm = QPixmap()
        pm.loadFromData(raw)
        return pm
    return QPixmap(path)


def _temp_view_dir() -> str:
    return os.path.join(userdata.DATA_DIR, "cache", "view_tmp")


def materialize_temp_file(path: str) -> str:
    """Create a short-lived decrypted copy under DATA_DIR/cache/view_tmp for explicit external opening."""
    raw = read_bytes(path)
    folder = _temp_view_dir()
    os.makedirs(folder, exist_ok=True)
    ext = os.path.splitext(path)[1].lower() or ".bin"
    if len(ext) > 12 or not ext.startswith("."):
        ext = ".bin"
    fd, tmp_path = tempfile.mkstemp(dir=folder, prefix=f"view_{uuid.uuid4().hex[:8]}_", suffix=ext)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    with _cache_lock:
        _temp_files.add(tmp_path)
    return tmp_path


def cleanup_temp_files() -> int:
    removed = 0
    with _cache_lock:
        paths = list(_temp_files)
        _temp_files.clear()
    for p in paths:
        try:
            if os.path.isfile(p):
                os.remove(p)
                removed += 1
        except OSError:
            pass
    folder = _temp_view_dir()
    if os.path.isdir(folder):
        try:
            for name in os.listdir(folder):
                full = os.path.join(folder, name)
                if os.path.isfile(full):
                    try:
                        os.remove(full)
                        removed += 1
                    except OSError:
                        pass
        except OSError:
            pass
    return removed


def wipe_ram_caches() -> None:
    with _cache_lock:
        _size_cache.clear()
        _voice_meta_cache.clear()
    cleanup_temp_files()


def migrate_legacy_media() -> int:
    """Re-encrypt any legacy plaintext media files inside managed profile folders."""
    if _media_encryption_disabled():
        return 0
    migrated = 0
    for folder in _managed_dirs():
        if not folder or not os.path.isdir(folder):
            continue
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            name = entry.name.lower()
            if name.endswith((".tmp", ".part")) or ".corrupt-" in name:
                continue
            try:
                if is_encrypted_file(entry.path):
                    continue
                with open(entry.path, "rb") as fh:
                    raw = fh.read()
                if not raw:
                    continue
                write_encrypted(entry.path, raw)
                migrated += 1
            except (OSError, vault.VaultError) as exc:
                userdata.log(f"[WARN] Media encryption migration postponed for {entry.name!r}: {type(exc).__name__}")
    return migrated


atexit.register(cleanup_temp_files)
