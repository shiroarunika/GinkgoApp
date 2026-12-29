import os
import sys
import ctypes
import tempfile
import threading
import time
from ctypes import wintypes

from data.handled_log import log_handled as _log_handled

IS_WINDOWS = sys.platform == "win32"

try:
    from data import userdata as userdata
except Exception:
    userdata = None
_FALLBACK_LOG_PATH = (
    os.path.join(userdata.LOG_DIR, "notif_helper.log")
    if userdata is not None else os.path.join(tempfile.gettempdir(), "GinkgoApp", "notif_helper.log")
)
_FALLBACK_LOG_MAX = 256 * 1024


def _log(msg: str):
    if userdata is not None:
        try:
            userdata.log(msg)
            return
        except Exception:
            _log_handled("[NOTIF_HELPER] _log | Application log unavailable", console_only=True)
    try:
        print(msg)
    except Exception:
        _log_handled("[NOTIF_HELPER] _log | Console output failed", console_only=True)
    try:
        os.makedirs(os.path.dirname(_FALLBACK_LOG_PATH), exist_ok=True)
        if os.path.isfile(_FALLBACK_LOG_PATH) and os.path.getsize(_FALLBACK_LOG_PATH) > _FALLBACK_LOG_MAX:
            return
        with open(_FALLBACK_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except Exception:
        _log_handled("[NOTIF_HELPER] _log | Fallback log write failed", console_only=True)

_win11_notify = None
_toast_import_lock = threading.Lock()
_toast_import_attempted = False
TOAST_AVAILABLE = IS_WINDOWS


def _load_win11_notify():
    global _win11_notify, TOAST_AVAILABLE, _toast_import_attempted
    if _win11_notify is not None:
        return _win11_notify
    if _toast_import_attempted or not IS_WINDOWS:
        return None
    with _toast_import_lock:
        if _win11_notify is not None:
            return _win11_notify
        if _toast_import_attempted:
            return None
        _toast_import_attempted = True
        try:
            from win11toast import notify as _notify
            _win11_notify = _notify
            TOAST_AVAILABLE = True
        except Exception as _e:
            TOAST_AVAILABLE = False
            _log(f"[WARN] win11toast could not be imported: {type(_e).__name__}: {_e}")
            _log("       If it is not installed: pip install win11toast")
            _log("       If it is installed and this is a built app, add")
            _log("       --collect-all win11toast to the PyInstaller command.")
        return _win11_notify

try:
    import winreg
except ImportError:
    winreg = None

try:
    import winsound
    WINSOUND_AVAILABLE = True
except ImportError:
    WINSOUND_AVAILABLE = False


from core.paths import resource_path as _resource_path
from utils import notif_sound as _sound_library

_WINDOWS = _sound_library.WINDOWS_DEFAULT
_SYSTEM_SOUND_ALIASES = ("SystemNotification", "Notification.Default")

_sound_lock = threading.Lock()
_sound_backend = None


def set_sound_backend(fn):
    global _sound_backend
    _sound_backend = fn


def _sound_enabled() -> bool:
    try:
        from config import reader as configreader
        return configreader.get_notification_sound_enabled()
    except Exception:
        return True


def _sound_plan(sound: bool):
    if not sound or not _sound_enabled():
        return None
    try:
        return _sound_library.current_sound() or _WINDOWS
    except Exception as e:
        _log(f"[WARN] Could not read the notification sound setting: {e}")
        return _WINDOWS


def _play_system_sound():
    if not WINSOUND_AVAILABLE:
        return

    def _play():
        if not _sound_lock.acquire(blocking=False):
            return
        try:
            for alias in _SYSTEM_SOUND_ALIASES:
                try:
                    winsound.PlaySound(alias, winsound.SND_ALIAS | winsound.SND_NODEFAULT)
                    return
                except RuntimeError:
                    continue
            _warn_once("nosystemsound", "[WARN] Could not play the Windows notification sound.")
        except Exception as e:
            _log(f"[WARN] Failed to play the Windows notification sound: {e}")
        finally:
            _sound_lock.release()

    threading.Thread(target=_play, daemon=True).start()


def play_windows_default_sound():
    _play_system_sound()


def _play_custom_sound(path: str):
    backend = _sound_backend
    if backend is None:
        _warn_once("nosoundbackend", "[WARN] The custom notification sound player is not ready; "
                                     "using the Windows default sound instead.")
        _play_system_sound()
        return
    try:
        backend(path)
    except Exception as e:                      # noqa: BLE001
        _log(f"[WARN] Failed to play the notification sound: {e}")

TOAST_APP_ID = "GinkgoApp.Chat"
TOAST_APP_NAME = "Ginkgo"
_AUMID_KEY = "Software\\Classes\\AppUserModelId\\" + TOAST_APP_ID
_LOGO_RELATIVE = "assets/icons/icon_logo.png"

_identity_lock = threading.Lock()
_identity_done = False


def _logo_path():
    path = _resource_path(_LOGO_RELATIVE)
    return path if os.path.exists(path) else None


def ensure_toast_identity() -> bool:
    global _identity_done
    if winreg is None:
        return False
    with _identity_lock:
        if _identity_done:
            return True
        try:
            wanted = {"DisplayName": TOAST_APP_NAME}
            logo = _logo_path()
            if logo:
                wanted["IconUri"] = logo
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _AUMID_KEY, 0,
                                    winreg.KEY_READ | winreg.KEY_WRITE) as key:
                for name, value in wanted.items():
                    try:
                        current, _ = winreg.QueryValueEx(key, name)
                    except OSError:
                        current = None
                    if current != value:
                        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
            _identity_done = True
        except OSError as e:
            _log(f"[WARN] Could not register the toast identity (the toast may show another app name): {e}")
            return False
    return True

_CLICK_TTL = 60.0
_MAX_LIVE = 50
_click_handler = None
_live = []
_live_lock = threading.Lock()
_warned = set()


def set_click_handler(fn):
    global _click_handler
    _click_handler = fn


def _warn_once(key: str, msg: str):
    if key not in _warned:
        _warned.add(key)
        _log(msg)


def _dispatch_click(target_id: str):
    handler = _click_handler
    if handler is None:
        return
    try:
        handler(target_id)
    except Exception as e:
        _log(f"[WARN] Toast click handler failed: {e}")


def _expire(entry):
    notification, token = entry
    try:
        notification.remove_activated(token)
    except Exception:
        _log_handled("[NOTIF_HELPER] _expire | Could not detach toast handler")
    with _live_lock:
        try:
            _live.remove(entry)
        except ValueError:
            _log_handled("[NOTIF_HELPER] _expire | Toast already removed", "DEBUG")


def _attach_click(notification, target_id: str):
    if notification is None or not hasattr(notification, "add_activated"):
        _warn_once("noclick", "[WARN] This win11toast version does not return the toast object, so clicking a toast "
                              "cannot open the chat (pip install -U win11toast).")
        return
    token = notification.add_activated(lambda *_args: _dispatch_click(target_id))
    entry = (notification, token)
    with _live_lock:
        _live.append(entry)
        overflow = _live[:-_MAX_LIVE] if len(_live) > _MAX_LIVE else []
    for old in overflow:
        _expire(old)
    timer = threading.Timer(_CLICK_TTL, _expire, args=(entry,))
    timer.daemon = True
    timer.start()

_MAX_TOAST_THREADS = 3
_toast_slots = threading.BoundedSemaphore(_MAX_TOAST_THREADS)
TOAST_COOLDOWN_SECONDS = 5.0
_toast_rate_lock = threading.Lock()
_last_toast_at = 0.0


def _allow_toast_popup() -> bool:
    global _last_toast_at
    if TOAST_COOLDOWN_SECONDS <= 0:
        return True
    now = time.monotonic()
    with _toast_rate_lock:
        if _last_toast_at > 0.0 and now - _last_toast_at < TOAST_COOLDOWN_SECONDS:
            return False
        _last_toast_at = now
        return True


HIDDEN_CONTEXT_TEXT = "Message"


def _show_context() -> bool:
    try:
        from config import reader as configreader
        return configreader.get_show_notification_context()
    except Exception:
        return False

_AVATAR_MAX_AGE = 7 * 24 * 3600.0
_avatar_pruned = False


def _avatar_dir() -> str:
    if userdata is not None:
        return os.path.join(userdata.DATA_DIR, "cache", "toast_avatars")
    return os.path.join(tempfile.gettempdir(), "GinkgoApp", "toast_avatars")


def _prune_avatars(folder: str):
    cutoff = time.time() - _AVATAR_MAX_AGE
    tmp_cutoff = time.time() - 3600.0
    try:
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if (name.endswith(".png") and mtime < cutoff) or (name.endswith(".tmp") and mtime < tmp_cutoff):
                try:
                    os.remove(path)
                except OSError:
                    _log_handled("[NOTIF_HELPER] _prune_avatars | Could not remove expired avatar")
    except OSError:
        _log_handled("[NOTIF_HELPER] _prune_avatars | Could not scan expired avatars")


def clear_avatar_cache():
    folder = _avatar_dir()
    try:
        for name in os.listdir(folder):
            if name.endswith((".png", ".tmp")):
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    _log_handled("[NOTIF_HELPER] clear_avatar_cache | Could not remove cached avatar")
    except OSError:
        _log_handled("[NOTIF_HELPER] clear_avatar_cache | Could not scan avatar cache")


def avatar_file(png_bytes: bytes):
    global _avatar_pruned
    if not png_bytes:
        return None
    import hashlib
    folder = _avatar_dir()
    path = os.path.join(folder, hashlib.sha1(png_bytes).hexdigest()[:20] + ".png")
    try:
        os.makedirs(folder, exist_ok=True)
        if not _avatar_pruned:
            _avatar_pruned = True
            _prune_avatars(folder)
        if not os.path.exists(path):
            fd, tmp = tempfile.mkstemp(dir=folder, prefix=".av_", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(png_bytes)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.remove(tmp)
                except OSError:
                    _log_handled("[NOTIF_HELPER] avatar_file | Could not remove temporary avatar")
                raise
        return path
    except OSError as e:
        _log(f"[WARN] Could not save the toast avatar: {e}")
        return None


def _show_now(title: str, message: str, target_id=None, icon=None, native_sound: bool = False):
    notify = _load_win11_notify()
    if notify is None:
        if native_sound:
            _play_system_sound()
        return
    ensure_toast_identity()
    kwargs = {"duration": "short",
              "app_id": TOAST_APP_ID}
    if not native_sound:
        kwargs["audio"] = {"silent": "true"}
    if icon and os.path.exists(icon):
        kwargs["icon"] = icon
    notification = notify(title, message, **kwargs)
    if target_id is not None:
        _attach_click(notification, target_id)


def show_toast(title: str, message: str, enabled: bool = True, popup: bool = True, sound: bool = True,
               target_id=None, icon=None):
    if not enabled:
        return

    if popup and TOAST_AVAILABLE and not _allow_toast_popup():
        return

    if not _show_context():
        message = HIDDEN_CONTEXT_TEXT

    plan = _sound_plan(sound)
    if plan not in (None, _WINDOWS):
        _play_custom_sound(plan)

    show_popup = bool(popup and TOAST_AVAILABLE and _toast_slots.acquire(blocking=False))
    if not show_popup:
        if plan == _WINDOWS:
            _play_system_sound()
        return

    native_sound = plan == _WINDOWS

    def _show():
        try:
            _show_now(title, message, target_id, icon, native_sound)
        except Exception as e:
            _log(f"[WARN] Failed to show the toast notification: {e}")
        finally:
            _toast_slots.release()

    threading.Thread(target=_show, daemon=True).start()


def bring_to_front(window):
    if not IS_WINDOWS:
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user32.AttachThreadInput.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        hwnd = _resolve_hwnd(window)
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)
        current = kernel32.GetCurrentThreadId()
        foreground = user32.GetForegroundWindow()
        fg_thread = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        attached = bool(fg_thread and fg_thread != current and user32.AttachThreadInput(current, fg_thread, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(current, fg_thread, False)
    except Exception as e:                                   # noqa: BLE001
        _log(f"[WARN] bring_to_front failed: {e}")

FLASHW_STOP = 0
FLASHW_CAPTION = 0x00000001
FLASHW_TRAY = 0x00000002
FLASHW_ALL = FLASHW_CAPTION | FLASHW_TRAY
FLASHW_TIMERNOFG = 0x0000000C
GA_ROOT = 2

class FLASHWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("hwnd", wintypes.HWND),
        ("dwFlags", wintypes.DWORD),
        ("uCount", wintypes.UINT),
        ("dwTimeout", wintypes.DWORD),
    ]

_user32 = None
_user32_lock = threading.Lock()

def _get_user32():
    global _user32
    if _user32 is not None:
        return _user32
    with _user32_lock:
        if _user32 is None:
            u = ctypes.WinDLL("user32", use_last_error=True)
            u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            u.GetAncestor.restype = wintypes.HWND
            u.IsWindow.argtypes = [wintypes.HWND]
            u.IsWindow.restype = wintypes.BOOL
            u.FlashWindowEx.argtypes = [ctypes.POINTER(FLASHWINFO)]
            u.FlashWindowEx.restype = wintypes.BOOL
            _user32 = u
    return _user32

_hwnd_cache = {}

def _resolve_hwnd(window):
    if hasattr(window, "winId"):
        hwnd = int(window.winId())
    elif hasattr(window, "winfo_id"):
        hwnd = int(window.winfo_id())
    else:
        raise TypeError(f"unrecognized window type: {type(window)}")

    root = _get_user32().GetAncestor(hwnd, GA_ROOT)
    return int(root) if root else hwnd


def prepare_taskbar_flash(window):
    if not IS_WINDOWS:
        return
    try:
        _hwnd_cache[id(window)] = _resolve_hwnd(window)
    except Exception as e:
        _log(f"[WARN] prepare_taskbar_flash failed: {e}")


def flash_taskbar(window, stop: bool = False):
    if not IS_WINDOWS:
        return

    try:
        hwnd = _hwnd_cache.get(id(window))

        if hwnd is None:
            if threading.current_thread() is not threading.main_thread():
                _log("[WARN] flash_taskbar was called from a non-GUI thread "
                     "before prepare_taskbar_flash(window). Call "
                     "prepare_taskbar_flash(window) once on the GUI thread.")
                return
            hwnd = _resolve_hwnd(window)
            _hwnd_cache[id(window)] = hwnd

        user32 = _get_user32()

        if not user32.IsWindow(hwnd):
            _hwnd_cache.pop(id(window), None)
            _log("[WARN] flash_taskbar: the HWND is no longer valid.")
            return

        info = FLASHWINFO()
        info.cbSize = ctypes.sizeof(FLASHWINFO)
        info.hwnd = hwnd
        info.dwFlags = FLASHW_STOP if stop else (FLASHW_ALL | FLASHW_TIMERNOFG)
        info.uCount = 0
        info.dwTimeout = 0

        user32.FlashWindowEx(ctypes.byref(info))
    except Exception as e:
        _log(f"[WARN] Failed to flash the taskbar: {e}")
