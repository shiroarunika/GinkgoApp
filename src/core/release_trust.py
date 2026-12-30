"""Offline Ed25519 verification. The root is pinned independently of the package."""
import hashlib
from pathlib import Path
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core import release_public

AUTH_CONTEXT = b"GinkgoApp release key v1\n"
INSTALLER_CONTEXT = b"GinkgoApp installer v1\n"
MANIFEST_CONTEXT = b"GinkgoApp release v1\n"
COMPONENTS = (
    "GinkgoApp.exe", "GinkgoVaultService.exe", "data/_history_native.pyd",
    "data/_search_native.pyd", "networking/_net_native.pyd", "ui/chat/_call_audio_native.pyd",
    "ui/chat/_screen_share_native.pyd", "sqlite3.dll",
)
CRYPTO_NAMES = ("libcrypto-1_1.dll", "libcrypto-1_1-x64.dll", "libcrypto-3.dll", "libcrypto-3-x64.dll")


def digest_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


def read_exact(path, size):
    with Path(path).open("rb") as stream:
        data = stream.read(size + 1)
    if len(data) != size:
        raise ValueError(f"Invalid size: {path}")
    return data


def verify_signature(public, message, signature):
    if len(signature) != 64:
        raise ValueError("Invalid Ed25519 signature size.")
    try:
        Ed25519PublicKey.from_public_bytes(public).verify(signature, message)
    except InvalidSignature:
        raise ValueError("Ed25519 signature rejected.") from None


def authorized_key(root, auth):
    if len(root) != 32 or not any(root) or len(auth) != 100 or not any(auth[:4]):
        raise ValueError("Missing or invalid Ed25519 root or authorization.")
    public = auth[4:36]
    if public == root or not any(public):
        raise ValueError("Use separate root and release keys.")
    verify_signature(root, AUTH_CONTEXT + auth[:36], auth[36:])
    return public


def policy():
    if not release_public.ROOT_HEX:
        raise ValueError("Provision the root and release authorization with scripts/release_keys.py activate.")
    root = bytes.fromhex(release_public.ROOT_HEX)
    auth = bytes.fromhex(release_public.AUTH_HEX)
    return root, auth, authorized_key(root, auth)


def check_rotation(root, current, candidate):
    old = authorized_key(root, current)
    new = authorized_key(root, candidate)
    if candidate != current and (candidate[:4] <= current[:4] or new == old):
        raise ValueError("Key rotation requires a new release key and higher generation.")
    return new


def manifest(directory, version, crypto_name):
    if not re.fullmatch(r"\d+(\.\d+){2,3}", version, re.ASCII) or crypto_name not in CRYPTO_NAMES:
        raise ValueError("Invalid release metadata.")
    directory = Path(directory).resolve(strict=True)
    data = bytearray(MANIFEST_CONTEXT + version.encode("ascii") + b"\n")
    for name in (*COMPONENTS, crypto_name):
        path = directory / name
        if path.resolve(strict=True) != path:
            raise ValueError(f"Unexpected redirect: {name}")
        data.extend(f"{digest_file(path).hex()}  {name}\n".encode("ascii"))
    return bytes(data)


def verify_manifest(directory, version, crypto_name):
    _, _, public = policy()
    data = manifest(directory, version, crypto_name)
    if read_exact(directory / "release.manifest", len(data)) != data:
        raise ValueError("Release files do not match the manifest.")
    verify_signature(public, data, read_exact(directory / "release.sig", 64))


def check_startup(directory):
    """Check a packaged release before importing the native history module."""
    from win32com.shell import shell, shellcon

    pf = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAM_FILES, None, 0)).resolve(strict=True)
    expected = pf / "Ginkgo App"
    # Nuitka can shorten the directory to PROGRA~1\GINKGO~1. Keep the expected
    # leaf literal so a redirected installation cannot redefine the trust path.
    actual = directory.resolve()
    if actual != expected:
        if directory == expected or any((directory / name).exists() for name in (
                "release.manifest", "release.sig", ".bound_build")):
            raise ValueError(f"Unexpected release location: {actual}\nInstall Ginkgo in {expected}.")
        return False
    directory = expected
    marker = directory / "release.manifest"
    with marker.open("rb") as stream:
        if stream.readline(64) != MANIFEST_CONTEXT:
            raise ValueError("Invalid Ginkgo release manifest.")
        version = stream.readline(64).rstrip(b"\n").decode("ascii")
    dlls = [name for name in CRYPTO_NAMES if (directory / name).is_file()]
    if len(dlls) != 1:
        raise ValueError("Missing or conflicting libcrypto DLLs.")
    verify_manifest(directory, version, dlls[0])
    return True


def installer_message(path, auth):
    return INSTALLER_CONTEXT + auth + digest_file(path)


def verify_installer(path):
    root, current, _ = policy()
    bundle = read_exact(str(path) + ".sig", 164)
    auth = bundle[:100]
    public = check_rotation(root, current, auth)
    verify_signature(public, installer_message(path, auth), bundle[100:])
    return hashlib.sha256(public).hexdigest()


def require_update(product, description, candidate, current):
    # Inno Setup pads fixed-length PE version strings with trailing spaces.
    if ((product or "").rstrip(" \x00"), (description or "").rstrip(" \x00")) != ("Ginkgo App", "Ginkgo App Setup"):
        raise ValueError("Unexpected product or package type.")
    if candidate < current:
        raise ValueError("Older installer refused.")


def verify_update(installer):
    import winreg
    import win32api

    installer = Path(installer).resolve(strict=True)
    fingerprint = verify_installer(installer)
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
    require_update(win32api.GetFileVersionInfo(path, prefix + "ProductName"),
                   win32api.GetFileVersionInfo(path, prefix + "FileDescription"),
                   candidate, current)
    return fingerprint
