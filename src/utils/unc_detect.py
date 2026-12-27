import ipaddress
import re
import sys
import threading
import time

from data.handled_log import log_handled as _log_handled

MAX_WORDS = 10
TIMEOUT = 0.4
DEAD_HOST_TTL = 30.0
MAX_ACTIVE = 4
MAX_LINE_LEN = 1024
_MAX_ENTRIES = 20000
_PATTERN_BODY_MAX = 300
_TRAIL = ".,;:!?)]}'\""
_WILDCARDS = re.compile(r'[*?<>"|]')
_BAD_PATH = re.compile(r'[\x00-\x1f<>|*?]')
_NAME_RE = re.compile(r"[\w-]+")
_NEWLINE = re.compile(r"\r\n|\n|\r")
_WORD = re.compile(r"\S+")
_UNC_START = re.compile(r'(?:^|(?<=[\s(\[{:]))(?P<quote>")?\\\\')

_state_lock = threading.Lock()
_active = 0
_dead = {}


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
        _log_handled("[UNC_DETECT] host_allowed | Checking host as a name", "DEBUG")
    else:
        return ip.version == 4 and any(ip in net for net in _ALLOWED_LAN_NETS)
    if "." in h or h.isdigit() or h.startswith("0x"):
        return False
    return _NAME_RE.fullmatch(h) is not None


def _find_unc_start(line: str):
    for m in _UNC_START.finditer(line):
        if line[:m.start()].count("`") % 2 == 1:
            continue
        return m
    return None


def looks_like_candidate(text) -> bool:
    if not isinstance(text, str) or "\\\\" not in text:
        return False
    nl = _NEWLINE.search(text)
    line = text[:nl.start()] if nl else text
    return _find_unc_start(line) is not None


def _wrap(path: str):
    if "`" in path:
        return None
    if len(path) - 2 > _PATTERN_BODY_MAX:
        return None
    return f"`{path}`"


class _Parsed:
    __slots__ = (
        "lead", "rest", "after", "host", "path", "head", "tail",
        "candidates", "first_word", "quoted", "standalone", "raw_path", "tail_ws",
    )

    def build(self, path: str, consumed_tail: str = ""):
        wrapped = _wrap(path)
        if wrapped is None:
            return None
        return f"{self.lead}{wrapped}{consumed_tail or self.after}{self.rest}"


def _parse(text: str, extra_hosts=()):
    if not isinstance(text, str) or "\\\\" not in text:
        return None
    nl = _NEWLINE.search(text)
    full_line, rest = (text[:nl.start()], text[nl.start():]) if nl else (text, "")
    if len(full_line) > MAX_LINE_LEN:
        return None
    start = _find_unc_start(full_line)
    if start is None:
        return None
    lead = full_line[:start.start()]
    line = full_line[start.start():]

    p = _Parsed()
    p.lead, p.rest = lead, rest
    p.standalone = (not lead.strip()) and (not rest)
    p.raw_path = None
    p.tail_ws = ""
    p.quoted = bool(start.group("quote"))
    if p.quoted:
        end = line.find('"', 1)
        if end == -1:
            return None
        path, p.after = line[1:end], line[end + 1:]
        if "\\" not in path[2:] or _BAD_PATH.search(path):
            return None
        p.path = path
        p.head = p.tail = ""
        p.candidates = ()
        p.first_word = ""
    else:
        trimmed = line.rstrip(" \t")
        p.tail_ws = line[len(trimmed):]
        work_line = trimmed.rstrip("\\") if trimmed.endswith("\\") else trimmed
        p.after = ""
        p.path = None
        last = work_line.rfind("\\")
        if last <= 1:
            return None
        p.head, p.tail = work_line[:last + 1], work_line[last + 1:] + p.tail_ws
        tail_core = work_line[last + 1:]
        if not tail_core or tail_core[0].isspace():
            return None
        spans = [m.span() for m in _WORD.finditer(tail_core)]
        p.first_word = _WILDCARDS.split(tail_core[:spans[0][1]], 1)[0]
        if not p.first_word or _BAD_PATH.search(p.head):
            return None
        if len(spans) <= MAX_WORDS and not _BAD_PATH.search(work_line):
            p.raw_path = work_line
        cands = []
        for k in range(min(len(spans), MAX_WORDS), 0, -1):
            cand = tail_core[:spans[k - 1][1]]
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


def _is_share_root(head: str) -> bool:
    return re.fullmatch(r"\\\\[^\\]+\\", head) is not None


def _search(fs, p: _Parsed):
    names = None
    if not _is_share_root(p.head):
        names = fs.list_prefix(p.head, p.first_word)
    if names is not None:
        lowered = {n.lower() for n in names}
        for cand in p.candidates:
            if cand.lower() in lowered:
                return cand
        return None
    for cand in p.candidates:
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
        except Exception:                                # noqa: BLE001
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


def wrap_standalone_unc(text, extra_hosts=(), fs=None, timeout: float = TIMEOUT):
    p = _parse(text, extra_hosts)
    if p is None or not p.standalone:
        return None
    if p.quoted:
        return p.build(p.path) if not p.after.strip() else None
    if not p.raw_path:
        return None
    host = p.host.lower()
    if _is_dead(host):
        return None
    fs = fs if fs is not None else default_fs()
    if fs is None:
        return None
    ok = _run_limited(lambda: bool(fs.exists(p.raw_path)), timeout, host)
    if not ok:
        return None
    return p.build(p.raw_path, consumed_tail=p.tail_ws)


def resolve_paste(text, extra_hosts=(), fs=None, timeout: float = TIMEOUT):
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
    global _active
    with _state_lock:
        _active = 0
        _dead.clear()


_NO_SUCH = {2, 3, 53, 64, 67, 1219, 1231, 1232, 1326}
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
            data = FindData()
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
