"""Windows Firewall inspection, UAC fix helper, and initial UDP broadcast probe."""
from __future__ import annotations

import base64
import ctypes
import json
import os
import socket
import subprocess
import sys

EXE_NAME = "ginkgoapp.exe"


def app_exe_path() -> str | None:
    """Path to the running ginkgoapp.exe (for PyInstaller or Nuitka frozen builds)."""
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        return os.path.abspath(sys.executable)
    if os.path.basename(sys.executable).lower() == EXE_NAME:
        return os.path.abspath(sys.executable)
    return None   # running from source: python.exe is the process opening ports


def _powershell_exe() -> str:
    """Absolute path to Windows PowerShell 5.1 to prevent PATH/CWD binary hijacking."""
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def _encode_exe_b64(exe: str) -> str:
    return base64.b64encode(exe.encode("utf-8")).decode("ascii")


_FIX_PS = r"""
$exe = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__EXE_B64__'))
# 1) hapus aturan Block inbound untuk executable jalur ini saja
Get-NetFirewallApplicationFilter |
  Where-Object { $_.Program -ieq $exe } |
  Get-NetFirewallRule |
  Where-Object { $_.Direction -eq 'Inbound' -and $_.Action -eq 'Block' } |
  Remove-NetFirewallRule
# 2) tambah aturan Allow untuk jalur saat ini bila belum ada
$has = Get-NetFirewallApplicationFilter |
  Where-Object { $_.Program -ieq $exe } |
  Get-NetFirewallRule |
  Where-Object { $_.Direction -eq 'Inbound' -and $_.Action -eq 'Allow' -and $_.Enabled -eq 'True' }
if (-not $has) {
  New-NetFirewallRule -DisplayName 'GinkgoApp' -Direction Inbound -Action Allow `
    -Program $exe -Profile Private -RemoteAddress LocalSubnet | Out-Null
}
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


def request_firewall_fix() -> bool:
    """Request UAC elevation to remove Inbound Block rules and add an Allow rule for ginkgoapp.exe."""
    exe = app_exe_path()
    if not exe or not hasattr(ctypes, "windll"):
        return False   # not a Windows ginkgoapp.exe build; do not alter firewall rules
    script = _FIX_PS.replace("__EXE_B64__", _encode_exe_b64(exe))
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    r = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", _powershell_exe(),
        f"-NoProfile -NonInteractive -EncodedCommand {enc}", None, 0)
    return r > 32   # <= 32: failed or user declined UAC


def check_firewall_status() -> dict:
    """Inspect Windows Firewall rules for ginkgoapp.exe without requiring elevation."""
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


def probe_network_broadcast(local_ip: str, disc_port: int, send_broadcast: bool = True) -> dict:
    """Open a UDP listener and optionally send a probe broadcast so Windows Firewall prompts Allow/Block,
    then inspect the firewall status."""
    disc_port = int(disc_port)
    udp_bind_ok = False
    broadcast_sent = not send_broadcast
    error_msg = ""
    rx = None
    tx = None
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
                    pass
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
                pass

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
