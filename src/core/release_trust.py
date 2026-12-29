"""Verify a local update without starting it or accessing the user's vault."""
import hashlib
import os
from pathlib import Path
import subprocess
import winreg


def publisher(path):
    import win32api

    # Ask Windows for the verified signer. No filename is interpolated into the command.
    shell = Path(win32api.GetSystemDirectory()) / "WindowsPowerShell/v1.0/powershell.exe"
    query = """
$ErrorActionPreference = 'Stop'
$s = Get-AuthenticodeSignature -LiteralPath $env:GINKGO_VERIFY_FILE
if ($s.Status -ne 'Valid' -or !$s.SignerCertificate -or !$s.TimeStamperCertificate) {exit 1}
[Console]::OpenStandardOutput().Write($s.SignerCertificate.RawData, 0, $s.SignerCertificate.RawData.Length)
"""
    result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", query],
                            env=dict(os.environ, GINKGO_VERIFY_FILE=str(Path(path).resolve(strict=True))),
                            capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or not result.stdout:
        raise ValueError(f"Untrusted or untimestamped binary: {path}")
    return hashlib.sha256(result.stdout).hexdigest()


def require_update(actual, expected, product, description, candidate, current):
    if not expected or actual.lower() != expected.lower():
        raise ValueError("Publisher mismatch. Verify any change of signing key independently.")
    # Inno Setup pads fixed-length PE version strings with trailing spaces.
    if ((product or "").rstrip(" \x00"), (description or "").rstrip(" \x00")) != ("Ginkgo App", "Ginkgo App Setup"):
        raise ValueError("Unexpected product or package type.")
    if candidate < current:
        raise ValueError("Older installer refused.")


def verify_update(installer, first_install_pin=None):
    import win32api
    from win32com.shell import shell, shellcon

    actual = publisher(installer)
    root = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAM_FILES, None, 0))
    service = root / "Ginkgo App/GinkgoVaultService.exe"
    expected = publisher(service) if service.is_file() else first_install_pin
    key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{EE638D97-7B4D-4745-9992-7D6DF6CE9C2A}_is1"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as handle:
            version = winreg.QueryValueEx(handle, "DisplayVersion")[0]
    except FileNotFoundError:
        version = "0"
    current = tuple(map(int, version.split(".")))
    current += (0,) * (4 - len(current))
    path = str(installer)
    info = win32api.GetFileVersionInfo(path, "\\")
    ms, ls = info["FileVersionMS"], info["FileVersionLS"]
    candidate = (ms >> 16, ms & 65535, ls >> 16, ls & 65535)
    lang, page = win32api.GetFileVersionInfo(path, r"\VarFileInfo\Translation")[0]
    prefix = f"\\StringFileInfo\\{lang:04x}{page:04x}\\"
    require_update(actual, expected,
                   win32api.GetFileVersionInfo(path, prefix + "ProductName"),
                   win32api.GetFileVersionInfo(path, prefix + "FileDescription"),
                   candidate, current)
    return actual
