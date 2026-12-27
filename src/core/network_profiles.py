import base64
import ctypes
import json
import os
import subprocess

from core import firewall as _firewall

_PS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_WAIT_OBJECT_0 = 0x00000000


def supported() -> bool:
    return os.name == "nt"


def _powershell_exe() -> str:
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def _run_ps(script: str, timeout: float = 8.0) -> tuple[bool, str, str]:
    if not supported():
        return False, "", "Only available on Windows."
    try:
        enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        res = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_PS_FLAGS,
        )
        return res.returncode == 0, res.stdout.strip(), res.stderr.strip()
    except Exception as exc:
        return False, "", str(exc)


def _run_elevated_action(script: str, cli_args: str) -> tuple[bool, str]:
    ok, _out, err = _run_ps(script, timeout=10.0)
    if ok:
        return True, ""
    if "Access" not in err and "denied" not in err.lower() and "elevation" not in err.lower():
        return False, err or "Failed to update Windows network setting."
    try:
        exe = _firewall.app_exe_path()
        if exe:
            # Elevate via GinkgoApp itself so Windows UAC displays GinkgoApp
            sei = _firewall._SHELLEXECUTEINFOW()
            sei.cbSize = ctypes.sizeof(_firewall._SHELLEXECUTEINFOW)
            sei.fMask = _SEE_MASK_NOCLOSEPROCESS
            sei.lpVerb = "runas"
            sei.lpFile = exe
            sei.lpParameters = f"--net-profile-action {cli_args}"
            sei.lpDirectory = os.path.dirname(exe)
            sei.nShow = 0  # SW_HIDE
            shell32 = ctypes.windll.shell32
            shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_firewall._SHELLEXECUTEINFOW)]
            shell32.ShellExecuteExW.restype = ctypes.c_int
            if not shell32.ShellExecuteExW(ctypes.byref(sei)):
                return False, "Administrator permission was cancelled or denied."
            if not sei.hProcess:
                return True, ""
            kernel32 = ctypes.windll.kernel32
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            kernel32.WaitForSingleObject.restype = ctypes.c_ulong
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            try:
                if kernel32.WaitForSingleObject(sei.hProcess, 30000) != _WAIT_OBJECT_0:
                    return False, "Timed out while applying Windows network setting."
                exit_code = ctypes.c_ulong(1)
                if not kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code)):
                    return False, "Could not verify Windows network setting result."
                if exit_code.value != 0:
                    return False, "Failed to update Windows network setting."
                return True, ""
            finally:
                kernel32.CloseHandle(sei.hProcess)

        # Fallback when running from Python source (no compiled GinkgoApp.exe)
        enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        rc = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            _powershell_exe(),
            f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -EncodedCommand {enc}",
            None,
            0,
        )
        if rc <= 32:
            return False, "Administrator permission was cancelled or denied."
        return True, ""
    except Exception as exc:
        return False, str(exc)


def _category_script(interface_index: int, category: str) -> str:
    return f"Set-NetConnectionProfile -InterfaceIndex {int(interface_index)} -NetworkCategory {category}"


def _discovery_script(category: str, enabled: bool) -> str:
    val = "True" if enabled else "False"
    return f"Set-NetFirewallRule -DisplayGroup 'Network Discovery' -Profile {category} -Enabled {val}"


def run_elevated_cli(argv: list[str] | None = None) -> int:
    """Headless CLI entrypoint executed by elevated GinkgoApp (--net-profile-action)."""
    if not supported() or not argv:
        return 1
    action = argv[0]
    if action == "category" and len(argv) == 3:
        try:
            idx = int(argv[1])
        except ValueError:
            return 1
        cat = argv[2]
        if cat not in ("Private", "Public"):
            return 1
        ok, _out, _err = _run_ps(_category_script(idx, cat), timeout=20.0)
        return 0 if ok else 1
    if action == "discovery" and len(argv) == 3:
        cat = argv[1]
        state = argv[2].lower()
        if cat not in ("Private", "Public") or state not in ("on", "off"):
            return 1
        ok, _out, _err = _run_ps(_discovery_script(cat, state == "on"), timeout=20.0)
        return 0 if ok else 1
    return 1


def list_networks() -> list[dict]:
    if not supported():
        return []
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$profiles = Get-NetConnectionProfile;"
        "$ips = Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -ne '127.0.0.1' };"
        "$rules = Get-NetFirewallRule -DisplayGroup 'Network Discovery' | Select-Object Profile, Enabled;"
        "$privOn = ($rules | Where-Object { ($_.Profile -band 2) -and $_.Enabled -eq 'True' }).Count -gt 0;"
        "$pubOn = ($rules | Where-Object { ($_.Profile -band 4) -and $_.Enabled -eq 'True' }).Count -gt 0;"
        "$out = @();"
        "foreach ($p in $profiles) {"
        "  $ipObj = $ips | Where-Object { $_.InterfaceIndex -eq $p.InterfaceIndex } | Select-Object -First 1;"
        "  $cat = [string]$p.NetworkCategory;"
        "  $disc = if ($cat -eq 'Private') { $privOn } elseif ($cat -eq 'Public') { $pubOn } else { $privOn -or $pubOn };"
        "  $out += [PSCustomObject]@{"
        "    interface_index = [int]$p.InterfaceIndex;"
        "    adapter_name = [string]$p.InterfaceAlias;"
        "    network_name = [string]$p.Name;"
        "    ip = if ($ipObj) { [string]$ipObj.IPAddress } else { '' };"
        "    category = $cat;"
        "    discovery_enabled = [bool]$disc;"
        "  };"
        "}"
        "$out | ConvertTo-Json -Compress"
    )
    ok, out, _err = _run_ps(script, timeout=10.0)
    if not ok or not out:
        return []
    try:
        data = json.loads(out)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return data if isinstance(data, list) else []


def set_network_category(interface_index: int, category: str) -> tuple[bool, str]:
    if category not in ("Private", "Public"):
        return False, "Invalid network category."
    idx = int(interface_index)
    return _run_elevated_action(_category_script(idx, category), f"category {idx} {category}")


def set_network_discovery(category: str, enabled: bool) -> tuple[bool, str]:
    if category not in ("Private", "Public"):
        category = "Private"
    state = "on" if enabled else "off"
    return _run_elevated_action(_discovery_script(category, enabled), f"discovery {category} {state}")
