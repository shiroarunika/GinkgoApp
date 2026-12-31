"""No key material crosses this interface for a bound profile."""
import ctypes
from ctypes import wintypes
import os
import sys

from cryptography.fernet import InvalidToken

TAGS = (b"GVA1T", b"GVA1S")
_SERVICE_NAME = "GinkgoVault"
_ERROR_SERVICE_DOES_NOT_EXIST = 1060
_SERVICE_RUNNING = 4


def _expected_installed_exe() -> str:
    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    return os.path.normpath(os.path.join(pf, "Ginkgo App", "GinkgoApp.exe"))


def _query_service_state(service_name: str = _SERVICE_NAME) -> str:
    """Return 'running', 'stopped', 'missing', or 'unknown' without modifying service state."""
    if os.name != "nt":
        return "missing"
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        advapi32.OpenSCManagerW.restype = wintypes.HANDLE
        advapi32.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
        advapi32.OpenServiceW.restype = wintypes.HANDLE
        advapi32.QueryServiceStatus.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        advapi32.QueryServiceStatus.restype = wintypes.BOOL
        advapi32.CloseServiceHandle.argtypes = [wintypes.HANDLE]
        advapi32.CloseServiceHandle.restype = wintypes.BOOL

        class SERVICE_STATUS(ctypes.Structure):
            _fields_ = [
                ("dwServiceType", wintypes.DWORD),
                ("dwCurrentState", wintypes.DWORD),
                ("dwControlsAccepted", wintypes.DWORD),
                ("dwWin32ExitCode", wintypes.DWORD),
                ("dwServiceSpecificExitCode", wintypes.DWORD),
                ("dwCheckPoint", wintypes.DWORD),
                ("dwWaitHint", wintypes.DWORD),
            ]

        scm = advapi32.OpenSCManagerW(None, None, 0x0001)  # SC_MANAGER_CONNECT
        if not scm:
            return "unknown"
        try:
            svc = advapi32.OpenServiceW(scm, service_name, 0x0004)  # SERVICE_QUERY_STATUS
            if not svc:
                err = ctypes.get_last_error()
                return "missing" if err == _ERROR_SERVICE_DOES_NOT_EXIST else "unknown"
            try:
                status = SERVICE_STATUS()
                if not advapi32.QueryServiceStatus(svc, ctypes.byref(status)):
                    return "unknown"
                return "running" if status.dwCurrentState == _SERVICE_RUNNING else "stopped"
            finally:
                advapi32.CloseServiceHandle(svc)
        finally:
            advapi32.CloseServiceHandle(scm)
    except Exception:
        return "unknown"


def diagnose_unavailable(exe_path: str | None = None, service_state: str | None = None) -> str:
    """Explain why the app-bound vault service could not be unlocked."""
    exe = os.path.realpath(exe_path if exe_path is not None else (sys.executable or ""))
    expected = os.path.realpath(_expected_installed_exe())
    is_python = os.path.basename(exe).lower() in ("python.exe", "pythonw.exe")
    if exe and not is_python and os.path.normcase(exe) != os.path.normcase(expected):
        return (
            f"This release (bound) build cannot run from:\n{exe}\n\n"
            f"Install and launch it from {expected} using the signed Release setup, "
            "or build a Dev build (01 Build Nuitka Dev.bat) for local testing."
        )
    state = service_state if service_state is not None else _query_service_state()
    if state == "missing":
        return (
            "The GinkgoVault Windows service is not installed.\n\n"
            "Install Ginkgo App using the official signed Release installer (which registers GinkgoVault), "
            "or rebuild as a Dev build (01 Build Nuitka Dev.bat) if testing locally."
        )
    if state == "stopped":
        return (
            "The GinkgoVault Windows service is stopped.\n\n"
            "Start 'GinkgoVault' in Windows Services (services.msc) or repair the Ginkgo App installation."
        )
    return (
        "The signed GinkgoVault service denied access to this executable.\n\n"
        "Check the Ed25519 release files, service version, TPM and Windows DPAPI."
    )


class BoundVault:
    def __init__(self, blob):
        from data import _history_native
        self._call = _history_native.vault_call
        try:
            self.envelope = self._call(1, blob)
        except OSError as exc:
            raise OSError(diagnose_unavailable()) from exc
        if not self.envelope.startswith(TAGS):
            raise OSError("The service returned an invalid vault envelope.")
        if blob.startswith(TAGS) and self.envelope != blob:
            raise OSError("The service did not reopen the same protected vault.")

    def encrypt(self, data, domain: int = 0):
        dom = int(domain)
        if dom <= 0:
            return self._call(2, data)
        return self._call(10, bytes([dom]) + bytes(data))

    def decrypt(self, token, domain: int = 0):
        dom = int(domain)
        if dom <= 0:
            data = self._call(3, token)
        else:
            data = self._call(11, bytes([dom]) + bytes(token))
        if data is None:
            raise InvalidToken
        return data

    def probe_tpm(self) -> tuple[bool, str]:
        """Run deep TPM 2.0 verification in GinkgoVaultService (TBS + PCP + non-exportable RSA round-trip)."""
        try:
            res = self._call(8, b"")
        except OSError as exc:
            return False, f"SERVICE_ERROR:{exc}"
        if res is None:
            return False, "TPM_PROBE_FAILED"
        text = res.decode("utf-8", errors="replace").strip()
        return (text == "TPM2_OK" or text.startswith("OK:")), text

    def migrate_mode(self, target_mode: str) -> bytes:
        """Re-wrap the active vault key in GinkgoVaultService as 'T' (GVA1T TPM) or 'S' (GVA1S DPAPI)."""
        mode = str(target_mode or "").strip().upper()
        if mode not in ("T", "S"):
            raise ValueError("target_mode must be 'T' or 'S'")
        res = self._call(9, mode.encode("ascii"))
        if not res or not res.startswith(TAGS):
            raise OSError(f"GinkgoVaultService refused to migrate vault to mode {mode!r}.")
        self.envelope = res
        return res
