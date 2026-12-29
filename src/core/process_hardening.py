"""Windows process hardening, screen capture protection, and session lock hooks."""
import ctypes
from ctypes import wintypes
import os
import sys

_hardened = False
_hardening_status = {
    "active": False,
    "dll_dirs": False,
    "mitigations": False,
    "dacl": False,
}

_UNSAFE_QT_ENV_VARS = (
    "QT_PLUGIN_PATH",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
    "QML2_IMPORT_PATH",
    "QML_IMPORT_PATH",
)


def _log_ignored(action: str, exc: BaseException) -> None:
    ud = sys.modules.get("data.userdata")
    fn = getattr(ud, "log_ignored", None) if ud is not None else None
    if callable(fn):
        fn(action, exc)


def _is_bound_build() -> bool:
    ud = sys.modules.get("data.userdata")
    if ud is not None and hasattr(ud, "BOUND_BUILD"):
        return bool(ud.BOUND_BUILD)
    if os.name != "nt" or not ("__compiled__" in globals() or getattr(sys, "frozen", False)):
        return False
    try:
        from data import _history_native
        return bool(getattr(_history_native, "BOUND_BUILD", False))
    except Exception:
        return False


def _current_user_sid() -> str:
    ud = sys.modules.get("data.userdata")
    fn = getattr(ud, "_win_current_user_sid", None) if ud is not None else None
    if callable(fn):
        return str(fn() or "")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        return ""
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            return ""
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, 1, buf, needed.value, ctypes.byref(needed)):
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


def _sanitize_runtime_env() -> None:
    for name in _UNSAFE_QT_ENV_VARS:
        os.environ.pop(name, None)

# Process access rights (WinNT.h)
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000

# User owner: allow Task Manager/close/limited queries, deny VM_READ/VM_WRITE/CREATE_THREAD/DUP_HANDLE.
_USER_PROCESS_RIGHTS = _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_TERMINATE
# LocalService (GinkgoVaultService): allow limited + debugger query + wait, never VM_READ/VM_WRITE.
_SERVICE_PROCESS_RIGHTS = _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_QUERY_INFORMATION

_LOAD_LIBRARY_SEARCH_APPLICATION_DIR = 0x00000200
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800

_PROCESS_EXTENSION_POINT_DISABLE_POLICY = 6
_PROCESS_IMAGE_LOAD_POLICY = 10

_WDA_NONE = 0x00000000
_WDA_EXCLUDEFROMCAPTURE = 0x00000011

WM_WTSSESSION_CHANGE = 0x02B1
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8
_NOTIFY_FOR_THIS_SESSION = 0


def _apply_dll_search_hardening() -> bool:
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetDefaultDllDirectories.argtypes = [wintypes.DWORD]
        kernel32.SetDefaultDllDirectories.restype = wintypes.BOOL
        return bool(kernel32.SetDefaultDllDirectories(
            _LOAD_LIBRARY_SEARCH_APPLICATION_DIR | _LOAD_LIBRARY_SEARCH_SYSTEM32
        ))
    except Exception as exc:
        _log_ignored("process_hardening.dll_dirs", exc)
        return False


def _apply_mitigation_policies() -> bool:
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetProcessMitigationPolicy.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
        kernel32.SetProcessMitigationPolicy.restype = wintypes.BOOL

        ok_any = False
        # Block legacy global extension-point DLL injection (AppInit_DLLs, global hooks).
        ext_flags = wintypes.DWORD(1)
        if kernel32.SetProcessMitigationPolicy(
            _PROCESS_EXTENSION_POINT_DISABLE_POLICY,
            ctypes.byref(ext_flags),
            ctypes.sizeof(ext_flags),
        ):
            ok_any = True

        # Block loading DLLs from remote/network paths or low-integrity directories; prefer System32.
        # Bits: NoRemoteImages (0x1) | NoLowMandatoryLabelImages (0x2) | PreferSystem32Images (0x4)
        img_flags = wintypes.DWORD(0x1 | 0x2 | 0x4)
        if kernel32.SetProcessMitigationPolicy(
            _PROCESS_IMAGE_LOAD_POLICY,
            ctypes.byref(img_flags),
            ctypes.sizeof(img_flags),
        ):
            ok_any = True
        return ok_any
    except Exception as exc:
        _log_ignored("process_hardening.mitigations", exc)
        return False


def _harden_process_dacl() -> bool:
    try:
        user_sid = _current_user_sid()
        if not user_sid:
            return False

        sddl = (
            "D:P"
            "(A;;GA;;;SY)"
            "(A;;GA;;;BA)"
            f"(A;;0x{_SERVICE_PROCESS_RIGHTS:08x};;;LS)"
            f"(A;;0x{_USER_PROCESS_RIGHTS:08x};;;{user_sid})"
        )

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]

        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG),
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

        advapi32.GetSecurityDescriptorDacl.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
        ]
        advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL

        advapi32.SetSecurityInfo.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        advapi32.SetSecurityInfo.restype = wintypes.DWORD

        sd = ctypes.c_void_p()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(sd), None
        ):
            return False
        try:
            present = wintypes.BOOL()
            dacl = ctypes.c_void_p()
            defaulted = wintypes.BOOL()
            if not advapi32.GetSecurityDescriptorDacl(
                sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
            ) or not present.value:
                return False

            SE_KERNEL_OBJECT = 6
            DACL_SECURITY_INFORMATION = 0x00000004
            PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
            rc = advapi32.SetSecurityInfo(
                kernel32.GetCurrentProcess(),
                SE_KERNEL_OBJECT,
                DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                None, None, dacl, None,
            )
            return rc == 0
        finally:
            kernel32.LocalFree(sd)
    except Exception as exc:
        _log_ignored("process_hardening.dacl", exc)
        return False


def harden_current_process(*, force: bool = False) -> dict:
    """Apply Windows process hardening (DACL + mitigations + DLL search path).

    Automatically enabled on official bound builds or when GINKGO_HARDEN_PROCESS=1.
    Safe no-op on non-Windows or unforced development runs so debuggers stay usable.
    """
    global _hardened
    if os.name != "nt":
        return dict(_hardening_status)
    should_run = bool(force or _is_bound_build() or os.environ.get("GINKGO_HARDEN_PROCESS") == "1")
    if not should_run:
        return dict(_hardening_status)
    if _hardened:
        return dict(_hardening_status)

    _sanitize_runtime_env()
    dll_ok = _apply_dll_search_hardening()
    mit_ok = _apply_mitigation_policies()
    dacl_ok = _harden_process_dacl()
    _hardened = True
    _hardening_status.update({
        "active": bool(dll_ok or mit_ok or dacl_ok),
        "dll_dirs": dll_ok,
        "mitigations": mit_ok,
        "dacl": dacl_ok,
    })
    return dict(_hardening_status)


def status() -> dict:
    return dict(_hardening_status)


def apply_screen_capture_protection(hwnd: int, enabled: bool) -> bool:
    """Toggle Windows WDA_EXCLUDEFROMCAPTURE on a top-level window handle."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        affinity = _WDA_EXCLUDEFROMCAPTURE if enabled else _WDA_NONE
        return bool(user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), affinity))
    except Exception as exc:
        _log_ignored("process_hardening.screen_capture", exc)
        return False


def register_session_notifications(hwnd: int) -> bool:
    """Subscribe a window to WM_WTSSESSION_CHANGE (lock/unlock) events."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        wtsapi32.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]
        wtsapi32.WTSRegisterSessionNotification.restype = wintypes.BOOL
        return bool(wtsapi32.WTSRegisterSessionNotification(wintypes.HWND(hwnd), _NOTIFY_FOR_THIS_SESSION))
    except Exception as exc:
        _log_ignored("process_hardening.register_wts", exc)
        return False


def unregister_session_notifications(hwnd: int) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
        wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        wtsapi32.WTSUnRegisterSessionNotification.argtypes = [wintypes.HWND]
        wtsapi32.WTSUnRegisterSessionNotification.restype = wintypes.BOOL
        wtsapi32.WTSUnRegisterSessionNotification(wintypes.HWND(hwnd))
    except Exception as exc:
        _log_ignored("process_hardening.unregister_wts", exc)
