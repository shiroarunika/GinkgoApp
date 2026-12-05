"""Hitung pemakaian penyimpanan untuk halaman Data Management.

Hanya operasi file (tanpa Qt), jadi aman dijalankan di thread latar. Pemindaian folder besar dibatasi
jumlah file dan waktunya supaya folder simpanan yang dipilih pengguna (mis. seluruh drive) tidak
membuat halaman menggantung; hasil yang terpotong ditandai `complete=False`.
"""
import os
import shutil
import time


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def dir_size(path: str, skip=(), max_files: int = 500_000, max_seconds: float = 10.0):
    """(total byte, jumlah file, lengkap) isi `path` secara rekursif.

    `skip` = folder yang dilewati (mis. folder lain yang dihitung terpisah). Symlink dan junction tidak
    diikuti (hindari loop dan hitungan ganda). Folder yang tidak ada = (0, 0, True)."""
    skip_set = {_norm(p) for p in skip}
    deadline = time.monotonic() + max_seconds
    total = files = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            it = os.scandir(current)
        except OSError:
            continue
        with it:
            for entry in it:
                try:
                    is_junction = getattr(entry, "is_junction", None)
                    if entry.is_symlink() or (is_junction is not None and is_junction()):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if _norm(entry.path) not in skip_set:
                            stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                        files += 1
                except OSError:
                    continue
                if files >= max_files or time.monotonic() > deadline:
                    return total, files, False
    return total, files, True


def disk_usage_of(path: str):
    """(total, terpakai, sisa) byte disk tempat `path` berada, atau None bila tidak terbaca.
    Folder yang belum ada diganti induk terdekat yang ada (disk-nya sama)."""
    probe = os.path.abspath(path)
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return None
    return usage.total, usage.used, usage.free


def disk_label(path: str) -> str:
    """Nama disk untuk ditampilkan: 'D:' (Windows), '\\\\server\\share' (jaringan), atau '/'."""
    return os.path.splitdrive(os.path.abspath(path))[0] or "/"
