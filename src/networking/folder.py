"""Kirim folder: memindai isi folder (pengirim) dan memvalidasi path relatif (penerima).

Folder dikirim file demi file lewat SATU koneksi data (bukan di-zip). Penerima membuat ulang
struktur sub-foldernya di dalam folder tujuan. Path relatif datang dari jaringan, jadi
`safe_relpath` membersihkannya sebelum dipakai (tidak boleh keluar dari folder tujuan).
"""
import os
import stat
from typing import NamedTuple

from .sanitize import safe_filename

MAX_FOLDER_FILES = 5000     # jumlah file maksimum dalam satu kiriman folder
MAX_FOLDER_DEPTH = 16       # kedalaman sub-folder maksimum
MAX_REL_LEN = 150           # panjang path relatif maksimum (batas 260 karakter Windows)


class FolderScan(NamedTuple):
    files: list        # [(path_absolut, path_relatif_dengan_/, ukuran)]
    skipped: int       # tautan, file khusus, path terlalu panjang/dalam, tidak terbaca
    total: int         # jumlah byte semua file
    too_many: bool     # lebih dari MAX_FOLDER_FILES file


def _is_link(path: str) -> bool:
    """Symlink atau junction: tidak diikuti (bisa berputar atau keluar dari folder yang dipilih)."""
    try:
        if os.path.islink(path):
            return True
        isjunction = getattr(os.path, "isjunction", None)
        return bool(isjunction and isjunction(path))
    except OSError:
        return True


def scan_folder(root: str) -> FolderScan:
    """Daftar file di bawah `root` (rekursif, terurut). Pemindaian berhenti begitu file melewati
    MAX_FOLDER_FILES, jadi folder raksasa tidak membuat aplikasi menggantung."""
    root = os.path.abspath(root)
    files, skipped, total, too_many = [], 0, 0, False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
        kept = []
        for d in sorted(dirnames):
            if _is_link(os.path.join(dirpath, d)) or depth >= MAX_FOLDER_DEPTH:
                skipped += 1
            else:
                kept.append(d)
        dirnames[:] = kept
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if _is_link(full) or len(rel) > MAX_REL_LEN:
                skipped += 1
                continue
            try:
                st = os.stat(full)
            except OSError:
                skipped += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                skipped += 1
                continue
            if len(files) >= MAX_FOLDER_FILES:
                too_many = True
                return FolderScan(files, skipped, total, too_many)
            files.append((full, rel, st.st_size))
            total += st.st_size
    return FolderScan(files, skipped, total, too_many)


def safe_relpath(root: str, rel) -> str:
    """Path tujuan di bawah `root` untuk path relatif `rel` dari jaringan. ValueError kalau
    path tidak wajar (kosong, '..', terlalu dalam/panjang, atau keluar dari `root`).
    Tiap komponen dibersihkan seperti nama file (karakter terlarang, nama perangkat Windows)."""
    if not isinstance(rel, str) or not rel or len(rel) > 1024:
        raise ValueError("invalid relative path")
    parts = rel.replace("\\", "/").split("/")
    if len(parts) > MAX_FOLDER_DEPTH + 1:
        raise ValueError("path is too deep")
    clean = []
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError("invalid path component")
        clean.append(safe_filename(part))
    root_abs = os.path.abspath(root)
    dest = os.path.abspath(os.path.join(root_abs, *clean))
    if os.path.commonpath([root_abs, dest]) != root_abs or dest == root_abs:
        raise ValueError("path escapes the destination folder")
    if len(dest) > 255:
        raise ValueError("destination path is too long")
    return dest
