import os
import sys

from data.handled_log import log_handled as _log_handled
from data.userdata import APP_DIR_NAME as _NAME

try:
    import winreg
except ImportError:
    winreg = None

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"


def supported() -> bool:
    return winreg is not None


def _command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    script = os.path.abspath(sys.argv[0])
    if "__compiled__" in globals():
        for candidate in (sys.executable, script):
            if candidate and candidate.lower().endswith(".exe") and os.path.isfile(candidate):
                return f'"{os.path.abspath(candidate)}"'
        return f'"{script}"'
    python = sys.executable
    pythonw = os.path.join(os.path.dirname(python), "pythonw.exe")
    if os.path.basename(python).lower() == "python.exe" and os.path.exists(pythonw):
        python = pythonw
    return f'"{python}" "{script}"'


def _same(a: str, b: str) -> bool:
    return os.path.normcase(a.strip()) == os.path.normcase(b.strip())


def _disabled_by_user() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _APPROVED_KEY) as key:
            data, _ = winreg.QueryValueEx(key, _NAME)
        return bool(data) and (data[0] & 1) == 1
    except (FileNotFoundError, OSError):
        return False


def is_enabled() -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, _NAME)
    except (FileNotFoundError, OSError):
        return False
    return _same(str(value), _command()) and not _disabled_by_user()


def set_enabled(enabled: bool):
    if winreg is None:
        raise OSError("Start at login is only available on Windows.")
    if enabled:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.SetValueEx(key, _NAME, 0, winreg.REG_SZ, _command())
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _NAME)
        except (FileNotFoundError, OSError):
            _log_handled("[STARTUP] set_enabled | Could not reset startup approval")
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _NAME)
        except FileNotFoundError:
            _log_handled("[STARTUP] set_enabled | Startup entry already absent", "DEBUG")
