import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time

from data.handled_log import log_handled as _log_handled

BOUND_BUILD = False
if os.name == "nt" and ("__compiled__" in globals() or getattr(sys, "frozen", False)):
    from data import _history_native
    BOUND_BUILD = bool(getattr(_history_native, "BOUND_BUILD", False))
APP_DIR_NAME = "GinkgoApp" if BOUND_BUILD or os.environ.get("GINKGO_DATA_DIR") else "GinkgoApp-Dev"


def _profile_dirs():
    override = os.environ.get("GINKGO_DATA_DIR")
    if override and not BOUND_BUILD:
        base = os.path.abspath(override)
        return base, os.path.join(base, "roaming")
    if os.name == "nt":
        from data.profile_migration import known_folder
        return tuple(str(known_folder(local) / APP_DIR_NAME) for local in (True, False))
    base = os.path.join(os.path.expanduser("~"), APP_DIR_NAME)
    return base, os.path.join(base, "roaming")


DATA_DIR, ROAMING_DIR = _profile_dirs()
DEVICE_FILE = os.path.join(DATA_DIR, "device.conf")


def _documents_dir() -> str:
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                            ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

            folder_id = GUID(0xFDD39AD0, 0x238F, 0x46AF,
                             (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7))
            path_ptr = ctypes.c_wchar_p()
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            ole32 = ctypes.WinDLL("ole32")
            shell32.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD,
                                                     wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
            ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            if shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(path_ptr)) == 0:
                try:
                    if path_ptr.value:
                        return path_ptr.value
                finally:
                    ole32.CoTaskMemFree(path_ptr)
        except Exception:
            _log_handled("[USERDATA] _documents_dir | Documents folder lookup failed", console_only=True)
    return os.path.join(os.path.expanduser("~"), "Documents")


def default_download_dir() -> str:
    fallback = os.path.join(DATA_DIR, "downloads")
    if os.environ.get("GINKGO_DATA_DIR") and not BOUND_BUILD:
        return fallback
    target = os.path.join(_documents_dir(), APP_DIR_NAME)
    try:
        os.makedirs(target, exist_ok=True)
        return target
    except OSError:
        return fallback


STORAGE_FILE = os.path.join(DATA_DIR, "storage.json")
_download_warning = None


def _stored_download_dir():
    try:
        with open(STORAGE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    value = data.get("saved_files_dir") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def _usable_dir(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        return os.access(path, os.W_OK)
    except OSError:
        return False


def _inside_roaming(path):
    try:
        root = os.path.normcase(os.path.realpath(ROAMING_DIR))
        return os.path.commonpath([os.path.normcase(os.path.realpath(path)), root]) == root
    except ValueError:
        return False


def _compute_download_dir() -> str:
    global _download_warning
    custom = _stored_download_dir()
    if custom:
        if os.path.isabs(custom) and not _inside_roaming(custom) and _usable_dir(custom):
            return os.path.abspath(custom)
        _download_warning = (f"The folder for saved files ({custom}) is not available, so the default folder "
                             "is used. You can choose another one in Data Management.")
    return default_download_dir()


CONFIG_FILE = os.path.join(ROAMING_DIR, "config.conf")
THEME_FILE = os.path.join(ROAMING_DIR, "theme.json")
THEMES_DIR = os.path.join(ROAMING_DIR, "themes")
SECRETS_FILE = os.path.join(DATA_DIR, "secrets.conf")
PEERS_FILE = os.path.join(DATA_DIR, "peers.json")
HISTORY_DIR = os.path.join(DATA_DIR, "history")
MY_PROFILE_DIR = os.path.join(DATA_DIR, "profile")
PEER_PHOTO_DIR = os.path.join(DATA_DIR, "peer_photos")
DEFAULT_AVATAR_DIR = os.path.join(DATA_DIR, "default_avatars")

CLIPBOARD_DIR = os.path.join(DATA_DIR, "clipboard")
VOICE_DIR = os.path.join(DATA_DIR, "voicenotes")
NOTIF_SOUND_DIR = os.path.join(DATA_DIR, "notification_sounds")
CALL_RINGTONE_DIR = os.path.join(DATA_DIR, "call_ringtone")
LOG_DIR = os.path.join(DATA_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "ginkgo.log")
TRANSFERS_DIR = os.path.join(DATA_DIR, "transfers")
MIGRATION_MARKER = os.path.join(DATA_DIR, ".legacy_migrated")
FIXED_GROUPS_FILE = os.path.join(DATA_DIR, "fixed_groups.json")

_ALL_DIRS = (DATA_DIR, THEMES_DIR, HISTORY_DIR, MY_PROFILE_DIR, PEER_PHOTO_DIR, DEFAULT_AVATAR_DIR,
             CLIPBOARD_DIR, VOICE_DIR, NOTIF_SOUND_DIR, CALL_RINGTONE_DIR, LOG_DIR, TRANSFERS_DIR)


def _win_current_user_sid() -> str:
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]

    TOKEN_QUERY = 0x0008
    TokenUser = 1
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        return ""
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(needed))
        if not needed.value:
            return ""
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, TokenUser, buf, needed.value, ctypes.byref(needed)):
            return ""
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        sid_str = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_str)):
            return ""
        try:
            return sid_str.value or ""
        finally:
            kernel32.LocalFree(sid_str)
    finally:
        kernel32.CloseHandle(token)


def restrict_dir_permissions(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    if os.name != "nt":
        try:
            os.chmod(path, 0o700)
            return True
        except OSError:
            return False
    try:
        import ctypes
        from ctypes import wintypes

        sid = _win_current_user_sid()
        if not sid:
            return False
        sddl = f"D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid})"
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG)
        ]
        advapi32.GetSecurityDescriptorDacl.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)
        ]
        advapi32.SetNamedSecurityInfoW.argtypes = [
            wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        sd = ctypes.c_void_p()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
            return False
        try:
            present = wintypes.BOOL()
            dacl = ctypes.c_void_p()
            defaulted = wintypes.BOOL()
            if not advapi32.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
                return False
            SE_FILE_OBJECT = 1
            DACL_SECURITY_INFORMATION = 0x00000004
            PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
            rc = advapi32.SetNamedSecurityInfoW(
                path, SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                None, None, dacl, None,
            )
            return rc == 0
        finally:
            kernel32.LocalFree(sd)
    except Exception:
        return False


def ensure_dirs():
    for d in (*_ALL_DIRS, DOWNLOAD_DIR):
        os.makedirs(d, exist_ok=True)
    restrict_dir_permissions(DATA_DIR)



MAX_LOG_BYTES = 1024 * 1024
LOG_BACKUPS = 2
REPEAT_WINDOW_SECONDS = 5.0
_log_lock = threading.Lock()
_notices = []
_notices_lock = threading.Lock()
_last_line = None
_last_time = 0.0
_repeat_count = 0
_TAG_RE = re.compile(r"^\[([A-Z]+)\]\s*")


def _rotate_locked():
    try:
        if os.path.getsize(LOG_FILE) <= MAX_LOG_BYTES:
            return
    except OSError:
        return
    try:
        for i in range(LOG_BACKUPS, 1, -1):
            older, newer = f"{LOG_FILE}.{i - 1}", f"{LOG_FILE}.{i}"
            if os.path.exists(older):
                os.replace(older, newer)
        os.replace(LOG_FILE, LOG_FILE + ".1")
    except OSError:
        _log_handled("[USERDATA] _rotate_locked | Log rotation failed", console_only=True)


def _write_locked(level: str, message: str, when: float):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when)) + f".{int(when * 1000) % 1000:03d}"
    thread = threading.current_thread().name
    body = message.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\n    ")
    line = f"{stamp} [{level}] ({thread}) {body}\n"
    os.makedirs(LOG_DIR, exist_ok=True)
    _rotate_locked()
    with open(LOG_FILE, "a", encoding="utf-8", errors="replace") as f:
        f.write(line)
    return line


def log(msg: str, level: str = None):
    global _last_line, _last_time, _repeat_count
    text = str(msg)
    match = _TAG_RE.match(text)
    if match:
        text = text[match.end():]
        level = level or match.group(1)
    level = level or "INFO"
    try:
        print(f"[{level}] {text}")
    except Exception:
        _log_handled("[USERDATA] log | Console output failed", console_only=True)
    try:
        now = time.time()
        with _log_lock:
            key = (level, text)
            if key == _last_line and now - _last_time < REPEAT_WINDOW_SECONDS:
                _repeat_count += 1
                _last_time = now
                return
            if _repeat_count:
                _write_locked(_last_line[0], f"(the previous message was repeated {_repeat_count} more times)", _last_time)
                _repeat_count = 0
            _write_locked(level, text, now)
            _last_line, _last_time = key, now
    except Exception:
        _log_handled("[USERDATA] log | Log file write failed", console_only=True)


def log_exception(context: str, exc: BaseException = None, level: str = "ERROR"):
    import traceback
    if exc is None:
        exc = sys.exc_info()[1]
    if exc is None:
        log(f"{context}: (no exception information)", level)
        return
    trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
    log(f"{context}: {type(exc).__name__}: {exc}\n{trace}", level)


def log_ignored(action: str, exc: BaseException):
    log(f"Ignored {type(exc).__name__}: {exc} (in {action})", "WARN")


def add_notice(msg: str):
    log(msg, "DATA")
    with _notices_lock:
        _notices.append(msg)





def pop_notices() -> list:
    with _notices_lock:
        out = list(_notices)
        _notices.clear()
    return out


def replace_file(src: str, dst: str, attempts: int = 8):
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.05 * (i + 1))


def atomic_write_bytes(path: str, data: bytes):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        replace_file(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            _log_handled("[USERDATA] atomic_write_bytes | Could not remove temporary file")
        raise


def atomic_write_text(path: str, text: str, encoding: str = "utf-8"):
    atomic_write_bytes(path, text.encode(encoding))


def atomic_copy(src: str, dst: str):
    with open(src, "rb") as f:
        atomic_write_bytes(dst, f.read())


def set_download_dir(path: str) -> str:
    global DOWNLOAD_DIR
    path = os.path.abspath(path)
    if _inside_roaming(path):
        raise OSError("Choose a download folder outside GinkgoApp roaming settings.")
    os.makedirs(path, exist_ok=True)
    fd, probe = tempfile.mkstemp(dir=path, prefix=".ginkgo-write-test-")
    os.close(fd)
    os.remove(probe)
    atomic_write_text(STORAGE_FILE, json.dumps({"saved_files_dir": path}, ensure_ascii=False))
    DOWNLOAD_DIR = path
    return path


def quarantine_corrupt(path: str, reason: str = ""):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = f"{path}.corrupt-{stamp}"
    n = 1
    while os.path.exists(dst):
        dst = f"{path}.corrupt-{stamp}-{n}"
        n += 1
    try:
        replace_file(path, dst)
    except OSError as e:
        log(f"[WARN] Failed to move the corrupt file {path!r}: {type(e).__name__}: {e}")
        return None
    log(f"[WARN] Corrupt file moved to {dst!r}" + (f" ({reason})" if reason else ""))
    return dst


def unique_path(path: str) -> str:
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 1
    while True:
        candidate = f"{stem} ({n}){ext}"
        if not os.path.exists(candidate):
            return candidate
        n += 1


def remove_stale_tmp(max_age_seconds: float = 86400):
    now = time.time()
    part_dirs = (DOWNLOAD_DIR, VOICE_DIR, PEER_PHOTO_DIR)
    all_dirs = (
        DATA_DIR, HISTORY_DIR, MY_PROFILE_DIR, PEER_PHOTO_DIR, DEFAULT_AVATAR_DIR, DOWNLOAD_DIR,
        CLIPBOARD_DIR, VOICE_DIR, LOG_DIR, TRANSFERS_DIR,
        os.path.join(DATA_DIR, "thumbs"),
        os.path.join(DATA_DIR, "import_pending"),
        os.path.join(tempfile.gettempdir(), APP_DIR_NAME),
    )
    for folder in all_dirs:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        allow_part = folder in part_dirs
        for name in names:
            if not (name.endswith(".tmp") or (allow_part and name.endswith(".part"))):
                continue
            full = os.path.join(folder, name)
            try:
                if os.path.isfile(full) and now - os.path.getmtime(full) > max_age_seconds:
                    os.remove(full)
            except OSError:
                _log_handled("[USERDATA] remove_stale_tmp | Could not remove stale file")
    try:
        for dirpath, _dirnames, filenames in os.walk(DOWNLOAD_DIR, followlinks=False):
            if os.path.abspath(dirpath) == os.path.abspath(DOWNLOAD_DIR):
                continue
            for name in filenames:
                if not name.endswith(".part"):
                    continue
                full = os.path.join(dirpath, name)
                try:
                    if os.path.isfile(full) and now - os.path.getmtime(full) > max_age_seconds:
                        os.remove(full)
                except OSError:
                    _log_handled("[USERDATA] remove_stale_tmp | Could not remove partial transfer")
    except OSError:
        _log_handled("[USERDATA] remove_stale_tmp | Could not scan transfer folders")


_RESERVED_NAMES = {"con", "prn", "aux", "nul",
                   *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9_-]")


def file_stem_for_id(identifier) -> str:
    text = str(identifier or "")
    safe = _UNSAFE_CHARS.sub("_", text)
    if safe and len(safe) <= 64 and safe == text and safe == safe.lower() and safe not in _RESERVED_NAMES:
        return safe
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:10]
    return f"{(safe or 'id').lower()[:40]}-{digest}"


def _unique_dirs(dirs) -> list:
    seen, out = set(), []
    for d in dirs:
        if not d:
            continue
        key = os.path.normcase(os.path.abspath(d))
        if key not in seen and os.path.isdir(d):
            seen.add(key)
            out.append(d)
    return out


def _copy_if_absent(src: str, dst: str) -> bool:
    if os.path.exists(dst) or not os.path.isfile(src):
        return False
    try:
        atomic_copy(src, dst)
        return True
    except OSError as e:
        log(f"[WARN] Migration of {src!r} failed: {type(e).__name__}: {e}")
        return False


def migrate_legacy(resource_base: str, legacy_secrets_dirs=()):
    if os.path.exists(MIGRATION_MARKER):
        return
    exe_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else None
    bases = _unique_dirs([exe_dir, resource_base])
    moved = []

    for folder in _unique_dirs(legacy_secrets_dirs):
        if _copy_if_absent(os.path.join(folder, "secrets.conf"), SECRETS_FILE):
            moved.append("secrets.conf")
            break

    for base in bases:
        for rel in (os.path.join("data", "peers.json"), os.path.join("downloads", "peers.json")):
            if _copy_if_absent(os.path.join(base, rel), PEERS_FILE):
                moved.append("peers.json")
        for sub, target in ((os.path.join("downloads", "history"), HISTORY_DIR),
                            (os.path.join("downloads", "profiles"), PEER_PHOTO_DIR)):
            src_dir = os.path.join(base, sub)
            try:
                names = os.listdir(src_dir)
            except FileNotFoundError:
                continue
            except OSError as _exc:
                log_ignored("migrate_legacy", _exc)
                continue
            count = sum(1 for n in names if _copy_if_absent(os.path.join(src_dir, n), os.path.join(target, n)))
            if count:
                moved.append(f"{count} file(s) from {sub}")

    try:
        atomic_write_text(MIGRATION_MARKER, time.strftime("%Y-%m-%d %H:%M:%S") + "\n")
    except OSError as _exc:
        log_ignored("migrate_legacy", _exc)
    if moved:
        log("[INFO] Migrated from the old location: " + ", ".join(moved))


def _initialize_profile():
    from data.profile_migration import migrate, _check
    from pathlib import Path

    os.makedirs(DATA_DIR, exist_ok=True)
    _check(Path(DATA_DIR))
    if os.name == "nt" and (BOUND_BUILD or not os.environ.get("GINKGO_DATA_DIR")):
        restrict_dir_permissions(DATA_DIR)
        from data.profile_migration import verify_profile
        migrate(ROAMING_DIR, DATA_DIR, atomic_write_text,
                lambda root: verify_profile(root, bound=BOUND_BUILD))
    os.makedirs(ROAMING_DIR, exist_ok=True)
    return _compute_download_dir()


DOWNLOAD_DIR = _initialize_profile()
ensure_dirs()
if _download_warning:
    add_notice(_download_warning)
