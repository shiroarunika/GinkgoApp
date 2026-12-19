r"""Advanced UNC link detection algorithm (paste).

Saat teks yang di-paste berawalan `\\` (atau `"\\`), cari path UNC yang sebenarnya lalu kembalikan teks pengganti dengan
path itu dibungkus backtick, supaya link di chat utuh walau ada folder berspasi (`_LINK_PATTERN` memotong path
tanpa backtick di spasi pertama).

Aturan:
  * Hanya baris pertama yang diproses; sisa baris dan teks setelah path dibiarkan di luar backtick.
  * `"\\server\a b"` (kutip + `\\`): isi kutipan dianggap batas yang pasti, TANPA cek jaringan.
  * Tanpa kutip: semua yang ada sebelum `\` terakhir dipakai apa adanya (spasi ikut). Segmen terakhir bisa berisi
    kata yang bukan bagian path, jadi dicoba dari yang TERPANJANG: seluruh sisa teks dulu, lalu dikurangi satu kata
    sampai ketemu yang benar-benar ada (maksimal MAX_WORDS kata). Pada kata terakhir, tanda baca di ujungnya
    (. , ; : ! ? ) ] } ' ") juga dicoba dibuang.
  * Pengecekan ada-tidaknya hanya SATU panggilan jaringan: FindFirstFileEx(<induk>\<kata pertama>*) mengembalikan
    nama yang diawali kata itu (disaring server), lalu kecocokan dengan semua kandidat dicek di memori. Kalau
    daftar tak bisa dibaca (hak akses, atau induknya akar server `\\host\`), jatuh ke GetFileAttributes per kandidat.
  * Host hanya dicek bila: IPv4 privat/loopback/link-local, nama pendek tanpa titik (bukan angka semata), atau IP
    peer Ginkgo. Selain itu teks dibiarkan apa adanya (Windows mencoba autentikasi SMB ke host yang dicek, dan host
    publik/tak dikenal tidak boleh disentuh dari isi clipboard).
  * Dibatasi TIMEOUT detik. Pencarian jalan di thread daemon; kalau melewati batas, teks dibiarkan apa adanya dan
    host ditandai "mati" DEAD_HOST_TTL detik (paste berikutnya ke host itu langsung dilewati).

Semua akses berkas lewat objek `fs` (list_prefix, exists) agar logikanya bisa diuji tanpa jaringan.
"""
import ipaddress
import re
import sys
import threading
import time

MAX_WORDS = 10
TIMEOUT = 0.4
DEAD_HOST_TTL = 30.0
MAX_ACTIVE = 4                 # pencarian yang boleh berjalan bersamaan (yang macet menahan slotnya)
MAX_LINE_LEN = 1024
_MAX_ENTRIES = 20000
_PATTERN_BODY_MAX = 300        # [^`\n]{1,300} setelah awalan "\\" pada alternatif backtick di _LINK_PATTERN
_TRAIL = ".,;:!?)]}'\""
_WILDCARDS = re.compile(r'[*?<>"|]')
_BAD_PATH = re.compile(r'[\x00-\x1f<>|*?]')
_NAME_RE = re.compile(r"[\w-]+")
_NEWLINE = re.compile(r"\r\n|\n|\r")
_WORD = re.compile(r"\S+")

_state_lock = threading.Lock()
_active = 0
_dead = {}                     # host(lowercase) -> monotonic() sampai kapan dilewati


# ----------------------------------------------------------------------
# KEBIJAKAN HOST

# Strict RFC 1918 + loopback + link-local IPv4 ranges (excludes bogon/doc ranges that
# Python 3.10's ip.is_private treats as private, such as 0.0.0.0/8, 192.0.2.0/24, 240.0.0.0/4).
_ALLOWED_LAN_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
)


def host_allowed(host: str, extra_hosts=()) -> bool:
    h = (host or "").strip().lower()
    if not h or len(h) > 253:
        return False
    if h in {str(x).strip().lower() for x in extra_hosts}:
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        pass
    else:
        return ip.version == 4 and any(ip in net for net in _ALLOWED_LAN_NETS)
    if "." in h or h.isdigit() or h.startswith("0x"):     # FQDN/nama publik, atau angka yang Windows baca sebagai IP
        return False
    return _NAME_RE.fullmatch(h) is not None


# ----------------------------------------------------------------------
# PARSING (murni string, instan)

def looks_like_candidate(text) -> bool:
    """Gerbang super cepat sebelum hal lain: teks diawali `\\` atau `"\\` (spasi/tab di depan diabaikan)."""
    if not isinstance(text, str):
        return False
    t = text.lstrip(" \t")
    return t.startswith("\\\\") or t.startswith('"\\\\')


def _wrap(path: str):
    """Path dibungkus backtick, atau None kalau tak perlu/tak bisa dibungkus."""
    if "`" in path:
        return None                                     # backtick tak bisa dinyatakan di dalam backtick
    if len(path) - 2 > _PATTERN_BODY_MAX:
        return None                                     # terlalu panjang untuk alternatif backtick
    return f"`{path}`"


class _Parsed:
    __slots__ = ("lead", "rest", "after", "host", "path", "head", "tail", "candidates", "first_word", "quoted")

    def build(self, path: str, consumed_tail: str = ""):
        wrapped = _wrap(path)
        if wrapped is None:
            return None
        return f"{self.lead}{wrapped}{consumed_tail or self.after}{self.rest}"


def _parse(text: str, extra_hosts=()):
    if not looks_like_candidate(text):
        return None
    lead = text[:len(text) - len(text.lstrip(" \t"))]
    body = text[len(lead):]
    nl = _NEWLINE.search(body)
    line, rest = (body[:nl.start()], body[nl.start():]) if nl else (body, "")
    if len(line) > MAX_LINE_LEN:
        return None

    p = _Parsed()
    p.lead, p.rest = lead, rest
    p.quoted = line.startswith('"')
    if p.quoted:
        end = line.find('"', 1)
        if end == -1:
            return None
        path, p.after = line[1:end], line[end + 1:]
        if "\\" not in path[2:] or _BAD_PATH.search(path):
            return None                                 # minimal \\host\x, dan tanpa karakter yang mustahil ada di path
        p.path = path
        p.head = p.tail = ""
        p.candidates = ()
        p.first_word = ""
    else:
        path, p.after = line, ""
        p.path = None
        last = line.rfind("\\")
        if last <= 1:
            return None                                 # tak ada pemisah setelah host
        p.head, p.tail = line[:last + 1], line[last + 1:]
        if not p.tail or p.tail[0].isspace():
            return None
        spans = [m.span() for m in _WORD.finditer(p.tail)]
        p.first_word = _WILDCARDS.split(p.tail[:spans[0][1]], 1)[0]
        if not p.first_word or _BAD_PATH.search(p.head):
            return None
        cands = []
        for k in range(min(len(spans), MAX_WORDS), 0, -1):
            cand = p.tail[:spans[k - 1][1]]
            cands.append(cand)
            stripped = cand.rstrip(_TRAIL)
            if stripped and stripped != cand:
                cands.append(stripped)
        p.candidates = tuple(cands)

    m = re.match(r"\\\\([^\\\s]+)", p.path if p.quoted else line)
    if not m:
        return None
    p.host = m.group(1)
    if not host_allowed(p.host, extra_hosts):
        return None
    return p


# ----------------------------------------------------------------------
# PENCARIAN

def _is_share_root(head: str) -> bool:
    return re.fullmatch(r"\\\\[^\\]+\\", head) is not None


def _search(fs, p: _Parsed):
    """Kandidat terpanjang yang benar-benar ada, atau None."""
    names = None
    if not _is_share_root(p.head):
        names = fs.list_prefix(p.head, p.first_word)
    if names is not None:
        lowered = {n.lower() for n in names}
        for cand in p.candidates:
            if cand.lower() in lowered:
                return cand
        return None
    for cand in p.candidates:                            # daftar tak bisa dibaca: satu pengecekan per kandidat
        if fs.exists(p.head + cand):
            return cand
    return None


def _is_dead(host: str) -> bool:
    with _state_lock:
        until = _dead.get(host)
        if until is None:
            return False
        if until <= time.monotonic():
            del _dead[host]
            return False
        return True


def _run_limited(fn, timeout: float, host: str):
    global _active
    with _state_lock:
        if _active >= MAX_ACTIVE:
            return None
        _active += 1
    box = {}
    done = threading.Event()

    def work():
        global _active
        try:
            box["value"] = fn()
        except Exception:                                # noqa: BLE001 - hasil gagal = paste apa adanya
            box["value"] = None
        finally:
            with _state_lock:
                _active -= 1
            done.set()

    threading.Thread(target=work, daemon=True, name="unc-detect").start()
    if not done.wait(timeout):
        with _state_lock:
            _dead[host] = time.monotonic() + DEAD_HOST_TTL
        return None
    return box.get("value")


def resolve_paste(text, extra_hosts=(), fs=None, timeout: float = TIMEOUT):
    """Teks pengganti untuk paste, atau None = paste apa adanya."""
    p = _parse(text, extra_hosts)
    if p is None:
        return None
    if p.quoted:
        return p.build(p.path)
    host = p.host.lower()
    if _is_dead(host):
        return None
    fs = fs if fs is not None else default_fs()
    if fs is None:
        return None
    found = _run_limited(lambda: _search(fs, p), timeout, host)
    if found is None:
        return None
    return p.build(p.head + found, consumed_tail=p.tail[len(found):])


def reset_state():
    """Untuk tes."""
    global _active
    with _state_lock:
        _active = 0
        _dead.clear()


# ----------------------------------------------------------------------
# AKSES BERKAS WINDOWS (ctypes murni; tidak dijalankan di tes)

_NO_SUCH = {2, 3, 53, 64, 67, 1219, 1231, 1232, 1326}     # tidak ada / tak terjangkau / ditolak: pasti bukan path valid
_fs_cache = []


def default_fs():
    if not _fs_cache:
        _fs_cache.append(_make_win_fs())
    return _fs_cache[0]


def _make_win_fs():
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class FindData(ctypes.Structure):
        _fields_ = [("dwFileAttributes", wintypes.DWORD),
                    ("ftCreationTime", wintypes.FILETIME),
                    ("ftLastAccessTime", wintypes.FILETIME),
                    ("ftLastWriteTime", wintypes.FILETIME),
                    ("nFileSizeHigh", wintypes.DWORD),
                    ("nFileSizeLow", wintypes.DWORD),
                    ("dwReserved0", wintypes.DWORD),
                    ("dwReserved1", wintypes.DWORD),
                    ("cFileName", wintypes.WCHAR * 260),
                    ("cAlternateFileName", wintypes.WCHAR * 14)]

    kernel32.FindFirstFileExW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
                                          ctypes.c_void_p, wintypes.DWORD]
    kernel32.FindFirstFileExW.restype = wintypes.HANDLE
    kernel32.FindNextFileW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.FindNextFileW.restype = wintypes.BOOL
    kernel32.FindClose.argtypes = [wintypes.HANDLE]
    kernel32.FindClose.restype = wintypes.BOOL
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    invalid_handle = ctypes.c_void_p(-1).value

    def extended(path: str) -> str:
        if len(path) >= 248 and path.startswith("\\\\") and not path.startswith("\\\\?\\"):
            return "\\\\?\\UNC\\" + path[2:]
        return path

    class WinFS:
        def list_prefix(self, head: str, word: str):
            """Nama entri di `head` yang diawali `word` ([] = tak ada / tak terjangkau, None = tak bisa dibaca)."""
            data = FindData()
            # FindExInfoBasic (1) = tanpa nama 8.3; FindExSearchNameMatch (0); FIND_FIRST_EX_LARGE_FETCH (2)
            handle = kernel32.FindFirstFileExW(extended(head + word + "*"), 1, ctypes.byref(data), 0, None, 2)
            if handle is None or handle == invalid_handle:
                return [] if ctypes.get_last_error() in _NO_SUCH else None
            names = []
            try:
                while True:
                    if data.cFileName not in (".", ".."):
                        names.append(data.cFileName)
                    if len(names) >= _MAX_ENTRIES or not kernel32.FindNextFileW(handle, ctypes.byref(data)):
                        break
            finally:
                kernel32.FindClose(handle)
            return names

        def exists(self, path: str) -> bool:
            return kernel32.GetFileAttributesW(extended(path)) != 0xFFFFFFFF

    return WinFS()
