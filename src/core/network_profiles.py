"""Windows network adapter profile & Network Discovery helper for Settings > Network."""
import base64
import json
import os
import subprocess

_PS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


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


def _run_ps_elevated(script: str) -> tuple[bool, str]:
    """Run a PowerShell command, escalating with UAC only when needed."""
    ok, _out, err = _run_ps(script, timeout=10.0)
    if ok:
        return True, ""
    if "Access" not in err and "denied" not in err.lower() and "elevation" not in err.lower():
        return False, err or "Failed to update Windows network setting."
    try:
        import ctypes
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


def list_networks() -> list[dict]:
    """Return active Windows network profiles with adapter name, IPv4, category, and discovery state."""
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
    """Set Windows NetworkCategory ('Private' or 'Public') for `interface_index`."""
    if category not in ("Private", "Public"):
        return False, "Invalid network category."
    script = f"Set-NetConnectionProfile -InterfaceIndex {int(interface_index)} -NetworkCategory {category}"
    return _run_ps_elevated(script)


def set_network_discovery(category: str, enabled: bool) -> tuple[bool, str]:
    """Turn Windows Network Discovery firewall rules on/off for the given profile ('Private' or 'Public')."""
    if category not in ("Private", "Public"):
        category = "Private"
    val = "True" if enabled else "False"
    script = f"Set-NetFirewallRule -DisplayGroup 'Network Discovery' -Profile {category} -Enabled {val}"
    return _run_ps_elevated(script)
