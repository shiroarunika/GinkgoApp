import re
import sys
import time

from data.handled_log import log_handled as _log_handled

from core import startup as startup
from utils import unc_paths as unc_paths

try:
    import winreg
except ImportError:
    winreg = None

CLI_FLAG = "--copy-explorer-link"
_KEY_NAME = "GinkgoCopyLink"
_CLASSES = r"Software\Classes"
_IS_BUILD = bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()

_PATTERN_BODY_MAX = 300

_TARGETS = (
    (r"Directory\shell", "Copy folder link", "%1"),
    (r"Directory\Background\shell", "Copy folder link", "%V"),
    (r"Drive\shell", "Copy folder link", "%1"),
    (r"*\shell", "Copy file link", "%1"),
)


def supported() -> bool:
    return winreg is not None


def _key_path(branch: str) -> str:
    return f"{_CLASSES}\\{branch}\\{_KEY_NAME}"


def _expected() -> dict:
    base = startup._command()
    return {branch: f'{base} {CLI_FLAG} "{placeholder}"' for branch, _label, placeholder in _TARGETS}


def _icon():
    if not _IS_BUILD:
        return None
    return startup._command().strip('"') + ",0"


def _read_command(branch: str):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _key_path(branch) + "\\command") as key:
            value, _ = winreg.QueryValueEx(key, "")
        return str(value)
    except OSError:
        return None


def is_enabled() -> bool:
    if winreg is None:
        return False
    return all(startup._same(_read_command(branch) or "", command) for branch, command in _expected().items())


def _install():
    icon = _icon()
    commands = _expected()
    for branch, label, placeholder in _TARGETS:
        path = _key_path(branch)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, label)
            if icon:
                winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon)
            if placeholder == "%1":
                winreg.SetValueEx(key, "MultiSelectModel", 0, winreg.REG_SZ, "Single")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path + "\\command") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, commands[branch])


def _uninstall():
    for branch, _label, _placeholder in _TARGETS:
        path = _key_path(branch)
        for sub in (path + "\\command", path):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
            except FileNotFoundError:
                _log_handled("[EXPLORER_MENU] _uninstall | Menu entry already absent", "DEBUG")


def _modern():
    from core import explorer_menu_win11
    return explorer_menu_win11


def set_enabled(enabled: bool) -> str:
    if winreg is None:
        raise OSError("The Explorer menu is only available on Windows.")
    if enabled:
        _install()
    else:
        _uninstall()
    try:
        _modern().unregister()
    except Exception:  # noqa: BLE001
        _log_handled("[EXPLORER_MENU] set_enabled | Could not remove modern menu")
    return ""


def repair() -> bool:
    if winreg is None:
        return False
    changed = False
    if any(_read_command(branch) is not None for branch, _label, _placeholder in _TARGETS) and not is_enabled():
        _install()
        changed = True
    try:
        _modern().unregister()
    except Exception:  # noqa: BLE001
        _log_handled("[EXPLORER_MENU] repair | Could not remove modern menu")
    return changed


def _clean_path(raw: str) -> str:
    path = (raw or "").strip().strip('"').strip()
    if re.fullmatch(r"[A-Za-z]:", path):
        path += "\\"
    elif len(path) > 3:
        path = path.rstrip("\\")
    return path


def _finish(body: str, wrap: bool, warnings: list) -> str:
    if "`" in body:
        warnings.append("This path contains a backtick (`), so Ginkgo cannot recognise it as a complete link in chat.")
        return body
    has_space = any(ch.isspace() for ch in body)
    prefix = 2 if body.startswith("\\\\") else 3
    if wrap and len(body) - prefix > _PATTERN_BODY_MAX:
        if not has_space:
            return body
        warnings.append(f"This path is longer than {_PATTERN_BODY_MAX} characters, so Ginkgo may not recognise "
                        "it as a complete link in chat.")
    return f"`{body}`" if wrap else body


def build_link(raw_path: str):
    path = _clean_path(raw_path)
    warnings: list = []
    if path.startswith("\\\\"):
        return _finish(path, True, warnings), warnings
    if unc_paths.looks_like_drive_path(path):
        return path, warnings
    raise ValueError("This location has no file system path.")


def set_clipboard_text(text: str):
    if sys.platform != "win32":
        raise OSError("The clipboard helper only works on Windows.")
    import ctypes
    from ctypes import wintypes

    cf_unicodetext, gmem_moveable = 13, 0x0002
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    data = (text + "\0").encode("utf-16-le")
    hwnd = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
    if not hwnd:
        raise OSError("Could not create a helper window for the clipboard.")
    try:
        for _ in range(20):
            if user32.OpenClipboard(hwnd):
                break
            time.sleep(0.05)
        else:
            raise OSError("The clipboard is busy (another program is using it).")
        try:
            user32.EmptyClipboard()
            handle = kernel32.GlobalAlloc(gmem_moveable, len(data))
            if not handle:
                raise OSError("Out of memory while preparing the clipboard text.")
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                kernel32.GlobalFree(handle)
                raise OSError("Could not lock the clipboard memory.")
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(cf_unicodetext, handle):
                kernel32.GlobalFree(handle)
                raise OSError("Windows refused the clipboard text.")
        finally:
            user32.CloseClipboard()
    finally:
        user32.DestroyWindow(hwnd)


def _message_box(text: str, error: bool = False):
    if sys.platform != "win32":
        print(text, file=sys.stderr)
        return
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, text, "Ginkgo App", 0x10 if error else 0x30)


def run_cli(args, clipboard=None) -> int:
    clipboard = clipboard or set_clipboard_text
    try:
        text, warnings = build_link(" ".join(args))
        clipboard(text)
    except Exception as exc:                              # noqa: BLE001
        _message_box(f"Could not copy the link.\n\n{exc}", error=True)
        return 1
    if warnings:
        _message_box("The link was copied, but:\n\n" + "\n".join(warnings))
    return 0
