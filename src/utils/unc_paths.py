"""Ubah path folder lokal (E:\\folder\\folder 2) menjadi link UNC (\\\\192.168.1.5\\folder\\folder 2).

Syaratnya folder itu berada di dalam folder yang di-share Windows: UNC = \\\\<IP kita>\\<nama share>\\<sisa path>.
Daftar share dibaca dari registry LanmanServer (tanpa hak admin); kalau gagal, dari pywin32
(win32net.NetShareEnum, butuh hak admin). Daftar disimpan di cache dan diperbarui di thread latar,
jadi pengecekan saat paste hanya operasi string + pencarian di memori (tidak menyentuh disk/jaringan).
"""
import ntpath
import re
import sys
import threading
import time

_DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")
_BAD_CHARS = re.compile(r'[\x00-\x1f<>"|?*`]')
MAX_PATH_LEN = 1024
CACHE_TTL = 10.0          # detik; lebih tua dari ini -> cache diperbarui di latar (paste tidak menunggu)

_lock = threading.Lock()
_shares = None            # [(path_ternormalisasi, nama_share)] atau None kalau belum pernah terbaca
_shares_time = 0.0
_refreshing = False


def looks_like_drive_path(text) -> bool:
    """Cek super cepat: teks diawali 'X:\\' atau 'X:/' (tanpa teks apa pun sebelumnya)."""
    return isinstance(text, str) and len(text) <= MAX_PATH_LEN and _DRIVE_RE.match(text) is not None


def _norm(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path))


def _shares_from_registry():
    import winreg
    out = []
    key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\LanmanServer\Shares")
    with key:
        index = 0
        while True:
            try:
                name, value, _ = winreg.EnumValue(key, index)
            except OSError:
                break
            index += 1
            fields = {}
            for line in value if isinstance(value, list) else []:
                k, _, v = str(line).partition("=")
                fields[k.strip().lower()] = v
            if fields.get("type", "0") != "0" or name.endswith("$") or not fields.get("path"):
                continue      # hanya share folder biasa (bukan printer/IPC/admin share)
            out.append((_norm(fields["path"]), name))
    return out


def _shares_from_pywin32():
    import win32net
    import win32netcon
    data = win32net.NetShareEnum(None, 2)[0]
    return [(_norm(s["path"]), s["netname"]) for s in data
            if s["type"] == win32netcon.STYPE_DISKTREE and not s["netname"].endswith("$") and s["path"]]


def _read_shares() -> list:
    if sys.platform != "win32":
        return []
    for reader in (_shares_from_registry, _shares_from_pywin32):
        try:
            shares = reader()
        except Exception:
            continue
        if shares:
            return shares
    return []


def _refresh():
    global _shares, _shares_time, _refreshing
    try:
        shares = _read_shares()
    finally:
        with _lock:
            _refreshing = False
    with _lock:
        _shares, _shares_time = shares, time.monotonic()


def refresh_async():
    """Perbarui daftar share di thread latar (tidak menumpuk kalau sedang berjalan)."""
    global _refreshing
    with _lock:
        if _refreshing:
            return
        _refreshing = True
    threading.Thread(target=_refresh, name="unc-shares", daemon=True).start()


def set_shares_for_test(shares):
    global _shares, _shares_time
    with _lock:
        _shares, _shares_time = [(_norm(p), n) for p, n in shares], time.monotonic()


def _cached_shares() -> list:
    """Cache saat ini (instan). Kalau basi/belum ada, perbarui di latar untuk paste berikutnya."""
    with _lock:
        shares, age = _shares, time.monotonic() - _shares_time
    if shares is None or age > CACHE_TTL:
        refresh_async()
    return shares or []


def to_unc(text: str, local_ip: str):
    """Link UNC (dibungkus backtick, siap ditempel) untuk path folder `text`, atau None.
    `text` harus SELURUHNYA satu path folder yang diawali 'X:\\' (spasi di dalam path ikut)."""
    if not local_ip or not looks_like_drive_path(text):
        return None
    path = text.rstrip()                       # newline/spasi di akhir hasil copy bukan bagian path
    if _BAD_CHARS.search(path) or ":" in path[2:]:
        return None
    full = ntpath.normpath(path)
    full_n = ntpath.normcase(full)
    best = None
    for share_path, name in _cached_shares():
        base = share_path.rstrip("\\")
        if full_n == share_path or full_n == base or full_n.startswith(base + "\\"):
            if best is None or len(base) > len(best[0]):
                best = (base, name)
    if best is None:
        return None
    rest = full[len(best[0]):].strip("\\")
    unc = f"\\\\{local_ip}\\{best[1]}" + (f"\\{rest}" if rest else "")
    return f"`{unc}`"
