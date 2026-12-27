from __future__ import annotations

import base64
import ctypes
import json
import os
import socket
import subprocess
import sys

from data.handled_log import log_handled as _log_handled

EXE_NAME = "ginkgoapp.exe"


def _to_long_path(path: str) -> str:
    if not path or os.name != "nt" or not hasattr(ctypes, "windll"):
        return path
    try:
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetLongPathNameW(path, buf, len(buf))
        if 0 < n < len(buf):
            return buf.value
    except Exception:
        pass
    return path


def _windows_module_path() -> str:
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetModuleFileNameW(None, buf, len(buf))
        if 0 < length < len(buf):
            return _to_long_path(buf.value)
    except Exception:
        _log_handled("[FIREWALL] _windows_module_path | Could not resolve module path")
    return ""


def app_exe_path() -> str | None:
    """Return the real compiled GinkgoApp executable path (avoiding Nuitka's fake python.exe)."""
    mod_path = _windows_module_path()
    onefile_bin = os.environ.get("NUITKA_ONEFILE_BINARY", "").strip()
    argv0 = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    is_packaged = (
        bool(getattr(sys, "frozen", False))
        or ("__compiled__" in globals())
        or bool(onefile_bin)
        or (os.path.basename(mod_path).lower() == EXE_NAME)
        or (os.path.basename(sys.executable or "").lower() == EXE_NAME)
    )
    if not is_packaged:
        return None
    for cand in (mod_path, onefile_bin, argv0, sys.executable):
        if not cand:
            continue
        base = os.path.basename(cand).lower()
        if base in ("python.exe", "pythonw.exe"):
            continue
        if cand.lower().endswith(".exe") and os.path.isfile(cand):
            return _to_long_path(os.path.abspath(cand))
    return None


def _powershell_exe() -> str:
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def _encode_exe_b64(exe: str) -> str:
    return base64.b64encode(exe.encode("utf-8")).decode("ascii")


_FIX_PS = r"""
$exe = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__EXE_B64__'))
$ErrorActionPreference = 'Stop'
# 1) Remove all firewall rules for any ginkgoapp.exe (same scope as ginkgoclear.ps1) or current exe path
$rules = @(Get-NetFirewallApplicationFilter |
  Where-Object { $_.Program -like '*\ginkgoapp.exe' -or $_.Program -ieq $exe } |
  Get-NetFirewallRule)
if ($rules.Count -gt 0) {
  $rules | Remove-NetFirewallRule -ErrorAction SilentlyContinue
}
# 2) Add a clean Inbound Allow rule for the current executable
New-NetFirewallRule -DisplayName 'GinkgoApp' -Direction Inbound -Action Allow `
  -Program $exe -Profile Private -RemoteAddress LocalSubnet | Out-Null
"""

_CHECK_PS = r"""
$exe = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__EXE_B64__'))
$allRules = @(Get-NetFirewallApplicationFilter |
  Where-Object { $_.Program -like '*\ginkgoapp.exe' } |
  Get-NetFirewallRule |
  Where-Object { $_.Direction -eq 'Inbound' -and $_.Enabled -eq 'True' })
$blocked = @($allRules | Where-Object { $_.Action -eq 'Block' }).Count
$allowed = @(Get-NetFirewallApplicationFilter |
  Where-Object { $_.Program -ieq $exe } |
  Get-NetFirewallRule |
  Where-Object { $_.Direction -eq 'Inbound' -and $_.Action -eq 'Allow' -and $_.Enabled -eq 'True' }).Count
@{ blocked = ($blocked -gt 0); allowed = ($allowed -gt 0); block_count = $blocked; allow_count = $allowed } | ConvertTo-Json -Compress
"""


_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_WAIT_OBJECT_0 = 0x00000000


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("fMask", ctypes.c_ulong),
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", ctypes.c_ulong),
        ("hIconOrMonitor", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


def run_elevated_firewall_fix(argv: list[str] | None = None) -> int:
    """Headless CLI entrypoint executed by elevated GinkgoApp (--clear-firewall)."""
    if sys.platform != "win32":
        return 1
    exe = app_exe_path() or os.path.abspath(sys.executable)
    if argv and len(argv) >= 2 and argv[0] == "--exe-b64":
        try:
            decoded = base64.b64decode(argv[1]).decode("utf-8").strip()
            if decoded:
                exe = decoded
        except Exception:
            pass
    script = _FIX_PS.replace("__EXE_B64__", _encode_exe_b64(exe))
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            capture_output=True, text=True, timeout=25, creationflags=flags,
        )
        return 0 if proc.returncode == 0 else 1
    except Exception:
        return 1


def request_firewall_fix(wait: bool = True, timeout_ms: int = 30000) -> bool:
    """Relaunch GinkgoApp with UAC elevation (--clear-firewall) so UAC shows GinkgoApp."""
    exe = app_exe_path()
    if not exe or not hasattr(ctypes, "windll"):
        return False
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = _SEE_MASK_NOCLOSEPROCESS if wait else 0
    sei.lpVerb = "runas"
    sei.lpFile = exe
    sei.lpParameters = "--clear-firewall"
    sei.lpDirectory = os.path.dirname(exe)
    sei.nShow = 0  # SW_HIDE
    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = ctypes.c_int

    ok = bool(shell32.ShellExecuteExW(ctypes.byref(sei)))
    if not ok:
        return False
    if not wait or not sei.hProcess:
        return True
    kernel32 = ctypes.windll.kernel32
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel32.WaitForSingleObject.restype = ctypes.c_ulong
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    try:
        wait_res = kernel32.WaitForSingleObject(sei.hProcess, int(timeout_ms))
        if wait_res != _WAIT_OBJECT_0:
            return False
        exit_code = ctypes.c_ulong(1)
        if not kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code)):
            return False
        return exit_code.value == 0
    finally:
        kernel32.CloseHandle(sei.hProcess)


def check_firewall_status() -> dict:
    exe = app_exe_path()
    if sys.platform != "win32":
        return {"is_frozen": bool(exe), "exe_path": exe, "blocked": False, "allowed": True,
                "detail": "Non-Windows platform (Windows Firewall check skipped)."}
    if not exe:
        return {"is_frozen": False, "exe_path": None, "blocked": False, "allowed": True,
                "detail": "Running from Python source (firewall rule check applies to ginkgoapp.exe builds)."}
    script = _CHECK_PS.replace("__EXE_B64__", _encode_exe_b64(exe))
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            capture_output=True, text=True, timeout=8, creationflags=flags,
        )
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out:
            data = json.loads(out)
            blocked = bool(data.get("blocked"))
            allowed = bool(data.get("allowed"))
            if blocked:
                detail = "Windows Firewall has an Inbound Block rule for ginkgoapp.exe."
            elif allowed:
                detail = "Windows Firewall allows Inbound connections for ginkgoapp.exe."
            else:
                detail = "No explicit Inbound Allow rule found yet (Windows may prompt or block inbound traffic)."
            return {"is_frozen": True, "exe_path": exe, "blocked": blocked, "allowed": allowed, "detail": detail}
    except Exception as e:
        return {"is_frozen": True, "exe_path": exe, "blocked": False, "allowed": False,
                "detail": f"Could not inspect Windows Firewall rules: {e}"}
    return {"is_frozen": True, "exe_path": exe, "blocked": False, "allowed": False,
            "detail": "Could not determine Windows Firewall status."}


def probe_network_broadcast(
    local_ip: str, disc_port: int, send_broadcast: bool = True, bind_rx: bool = True
) -> dict:
    disc_port = int(disc_port)
    udp_bind_ok = not bind_rx
    broadcast_sent = not send_broadcast
    error_msg = ""
    rx = None
    tx = None
    if bind_rx:
        try:
            rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            rx.bind(("", disc_port))
            udp_bind_ok = True
        except OSError as e:
            error_msg = f"UDP port {disc_port} bind failed: {e}"
    if send_broadcast:
        try:
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            if local_ip:
                try:
                    tx.bind((local_ip, 0))
                except OSError:
                    _log_handled("[FIREWALL] probe_network_broadcast | Could not bind probe socket")
            probe = json.dumps({"type": "ginkgo_setup_probe"}).encode("utf-8")
            tx.sendto(probe, ("255.255.255.255", disc_port))
            broadcast_sent = True
        except OSError as e:
            if not error_msg:
                error_msg = f"UDP broadcast failed: {e}"
    for s in (rx, tx):
        if s is not None:
            try:
                s.close()
            except OSError:
                _log_handled("[FIREWALL] probe_network_broadcast | Could not close probe socket")

    fw = check_firewall_status()
    accepted = udp_bind_ok and broadcast_sent and not fw["blocked"]
    return {
        "accepted": accepted,
        "blocked": fw["blocked"] or (not udp_bind_ok and not broadcast_sent),
        "udp_bind_ok": udp_bind_ok,
        "broadcast_sent": broadcast_sent,
        "is_frozen": fw["is_frozen"],
        "fw_allowed": fw["allowed"],
        "fw_detail": fw["detail"],
        "error": error_msg,
    }
