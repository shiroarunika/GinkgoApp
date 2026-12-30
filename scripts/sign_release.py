"""Package a bound Nuitka build. Only the release private key is needed here."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from _release_build import ROOT, crypto_dll, release_version
from build_vault_service import build
from release_keys import private_path, prompt, read_key
from core.release_trust import (digest_file, installer_message, manifest, policy,
                                verify_manifest, verify_update)


def sign_package(payload, stage, iscc, version, name, key):
    root, auth, public = policy()
    if key.public_key().public_bytes_raw() != public:
        raise ValueError("Release key not authorized.")
    dll = crypto_dll()
    data = manifest(payload, version, dll.name)
    (payload / "release.manifest").write_bytes(data)
    (payload / "release.sig").write_bytes(key.sign(data))
    verify_manifest(payload, version, dll.name)
    subprocess.run([iscc, "/DGinkgoBound", f"/DAppVersion={version}", f"/DReleaseDir={payload}",
                    f"/O{stage}", ROOT / "installer/GinkgoApp.iss"], check=True)
    verify_manifest(payload, version, dll.name)
    package = stage / name
    signature = auth + key.sign(installer_message(package, auth))
    Path(str(package) + ".sig").write_bytes(signature)
    verify_update(package)
    return package, signature


def main():
    root, auth, public = policy()
    version = release_version()
    dist = ROOT / "dist_nuitka/main.dist"
    client = dist / "GinkgoApp.exe"
    iscc = Path(os.environ.get("GINKGO_ISCC", str(Path(os.environ["ProgramFiles"]) / "Inno Setup 7/ISCC.exe")))
    dest = ROOT / "dist_installer" / f"GinkgoApp_Setup_{version}.exe"
    if dest.exists() or Path(str(dest) + ".sig").exists():
        raise SystemExit(f"Existing release kept. Choose a new release version: {dest}")
    if not client.is_file() or not (dist / ".bound_build").is_file() or not iscc.is_file():
        raise SystemExit("Build a bound release and install Inno Setup first.")
    for path in dist.rglob("*"):
        if path.resolve(strict=True) != path or path.suffix.lower() in {".key", ".pem", ".p12", ".pfx", ".pvk"} or path.name.lower() in {
                "vault.dat", "secrets.dat", "ginkgovaultservice.exe", "release.manifest", "release.sig"}:
            raise SystemExit("Unexpected private or stale build files in distribution.")
    dll = crypto_dll()
    if list(dist.glob("libcrypto*.dll")) != [dist / dll.name] or digest_file(dist / dll.name) != digest_file(dll):
        raise SystemExit("Release must contain only the pinned libcrypto DLL.")
    subprocess.run([sys.executable, "-B", "-c",
                    "import _history_native as h, sys; "
                    "raise SystemExit((h.BOUND_BUILD, h.RELEASE_ROOT, h.RELEASE_AUTH, h.RELEASE_VERSION) "
                    "!= (1, *sys.argv[1:]))", root.hex(), auth.hex(), version],
                   cwd=dist / "data", check=True)
    build(client)
    service = ROOT / "build/GinkgoVaultService.exe"
    with tempfile.TemporaryDirectory(dir=ROOT / "build") as temp:
        stage = Path(temp)
        payload = stage / "payload"
        shutil.copytree(dist, payload)
        shutil.copyfile(service, payload / service.name)
        key = read_key(private_path(), prompt("Release"), public)
        package, signature = sign_package(payload, stage, iscc, version, dest.name, key)
        dest.parent.mkdir(exist_ok=True)
        with Path(str(dest) + ".sig").open("xb") as out:
            out.write(signature)
        with package.open("rb") as src, dest.open("xb") as out:
            shutil.copyfileobj(src, out)
        verify_update(dest)
    print(f"Verified {dest} and {dest.name}.sig")


if __name__ == "__main__":
    try:
        main()
    except (OSError, EOFError, ValueError, TypeError) as error:
        raise SystemExit(str(error)) from None
