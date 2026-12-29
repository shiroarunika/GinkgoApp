"""Sign an official Nuitka build with an existing Windows certificate-store key."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

from urllib.parse import urlsplit

from build_vault_service import build

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from core.release_trust import publisher, verify_update


def valid_timestamp_url(url: str) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme in {"http", "https"}
        and bool(parts.hostname)
        and not parts.username
        and not parts.password
        and not any(c.isspace() for c in url)
    )


def main():
    thumbprint = os.environ.get("GINKGO_SIGN_THUMBPRINT", "")
    timestamp = os.environ.get("GINKGO_TIMESTAMP_URL", "")
    if not re.fullmatch("[A-Fa-f0-9]{40}", thumbprint) or not valid_timestamp_url(timestamp):
        raise SystemExit("Set GINKGO_SIGN_THUMBPRINT and GINKGO_TIMESTAMP_URL for an official build.")
    dist = ROOT / "dist_nuitka/main.dist"
    client = dist / "GinkgoApp.exe"
    if not dist.is_dir() or not client.is_file():
        raise SystemExit("Release build not found in dist_nuitka/main.dist. Run 03 Build Nuitka Release.bat first.")
    iscc = Path(os.environ.get("GINKGO_ISCC", str(Path(os.environ["ProgramFiles"]) / "Inno Setup 7/ISCC.exe")))
    sdk = Path(os.environ["ProgramFiles(x86)"]) / "Windows Kits/10/bin"
    tool = max(sdk.glob("*/x64/signtool.exe"), default=None)
    if not tool or not iscc.is_file():
        raise SystemExit("Windows SDK SignTool and Inno Setup ISCC are required.")
    version = json.loads((ROOT / "about.json").read_text(encoding="utf-8"))["fields"]["GinkgoApp Version"]
    if not re.fullmatch(r"\d+(\.\d+){2,3}", version):
        raise SystemExit("Invalid release version.")
    for path in dist.rglob("*"):
        if path.suffix.lower() in {".key", ".pem", ".p12", ".pfx", ".pvk"} or path.name.lower() in {
                "vault.dat", "secrets.dat", "ginkgovaultservice.exe"}:
            raise SystemExit("Unexpected private or stale build files in distribution.")
    engines = list(dist.rglob("_history_native*.pyd"))
    if len(engines) != 1:
        raise SystemExit("Expected exactly one _history_native module in dist_nuitka/main.dist. Run 03 Build Nuitka Release.bat first.")
    engine = engines[0]
    subprocess.run([sys.executable, "-B", "-c",
                    "import _history_native as h; raise SystemExit(h.BOUND_BUILD != 1)"],
                   cwd=engine.parent, check=True)
    (dist / ".bound_build").write_text("bound\n", encoding="utf-8")

    def sign(path):
        subprocess.run([tool, "sign", "/sha1", thumbprint, "/fd", "SHA256", "/tr", timestamp,
                        "/td", "SHA256", path], check=True)
        subprocess.run([tool, "verify", "/pa", "/all", "/tw", path], check=True)
        return publisher(path)

    identity = sign(client)
    native_modules = [engine]
    for pattern in ("_net_native*.pyd", "_search_native*.pyd", "_call_audio_native*.pyd", "_screen_share_native*.pyd"):
        native_modules.extend(sorted(dist.rglob(pattern)))
    for mod in native_modules:
        if sign(mod) != identity:
            raise SystemExit(f"Unexpected native module signer: {mod.name}")
    build(client)
    service = ROOT / "build/GinkgoVaultService.exe"
    if sign(service) != identity:
        raise SystemExit("Unexpected service signer.")
    stage = ROOT / "build" / ("release-" + uuid.uuid4().hex)
    stage.mkdir()
    subprocess.run([iscc, "/DGinkgoBound", f"/DAppVersion={version}", f"/O{stage}",
                    ROOT / "installer/GinkgoApp.iss"], check=True)
    package = stage / f"GinkgoApp_Setup_{version}.exe"
    if sign(package) != identity or verify_update(package, identity) != identity:
        raise SystemExit("Unexpected installer signer.")
    dest = ROOT / "dist_installer" / package.name
    dest.parent.mkdir(exist_ok=True)
    if dest.exists():
        raise SystemExit(f"Existing release kept. Verified installer retained at {package}")
    with package.open("rb") as src, dest.open("xb") as out:
        shutil.copyfileobj(src, out)
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (client, *native_modules, service, dest)}
    hashes["certificate_sha256"] = identity
    dest.with_suffix(".sha256.json").write_text(json.dumps(hashes, indent=2), encoding="utf-8")
    print(f"Verified {dest}")


if __name__ == "__main__":
    main()
