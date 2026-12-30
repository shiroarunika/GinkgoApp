"""Windows integration check. Builds a disposable fixture, never installs or starts it."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import release_keys
from core import release_trust
from _release_build import crypto_dll, release_version


def nuitka_build(project):
    """Run the release compiler with the BAT options in an isolated directory."""
    for name in ("assets", "src", "config"):
        shutil.copytree(ROOT / name, project / name, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyd", "*.pem", "*.key", "*.dat"))
    for name in ("call_audio", "screen_share", "net_native", "search_native"):
        subprocess.run([sys.executable, "-B", f"scripts/build_{name}.py"], cwd=project, check=True)


def compile_app(project):
    options = (ROOT / "scripts/Nuitka_build.bat").read_text(encoding="utf-8")
    options = options.split('"%VENV_PY%" -m nuitka ^', 1)[1].split("src\\main.py ||", 1)[0]
    options = options.replace("%ISOLATION_FLAG%", "--python-flag=isolated").replace(
        "%CONSOLE_MODE%", "--windows-console-mode=disable").replace("%APP_NAME%", "GinkgoApp")
    options = options.replace("%NUMBER_OF_PROCESSORS%", "8").replace("--assume-yes-for-downloads", "")
    args = options.replace("^", "").replace('"', "").split()
    env = dict(os.environ, PYTHONPATH=str(project / "src"))
    subprocess.run([sys.executable, "-B", "-m", "nuitka", *args, "src/main.py"],
                   cwd=project, env=env, check=True)


def main():
    with tempfile.TemporaryDirectory(prefix="Ginkgo test ") as folder:
        base = Path(folder)
        project = base / "project"
        for name in ("scripts", "src/security", "src/core", "src/data", "installer", "assets/icons", "add-on"):
            (project / name).mkdir(parents=True)
        for name in ("scripts/*.py", "src/security/*.hpp", "src/security/vault_service.cpp",
                     "src/core/release_*.py", "src/data/_history_native.cpp", "installer/GinkgoApp.iss",
                     "about.json", "assets/icons/icon.ico"):
            for path in ROOT.glob(name):
                shutil.copyfile(path, project / path.relative_to(ROOT))
        (project / "add-on/Raw Viewer.exe").write_bytes(b"fixture")
        full = "--nuitka" in sys.argv
        if full:
            nuitka_build(project)
        secret = os.urandom(24)
        root = release_keys.generate(base / "offline/root.pem", secret)
        key = base / "builder/release.pem"
        public = release_keys.generate(key, secret)
        auth = release_keys.authorize(release_keys.read_key(base / "offline/root.pem", secret, root), public, 1)
        policy = project / "src/core/release_public.py"
        policy.write_text(f'ROOT_HEX = "{root.hex()}"\nAUTH_HEX = "{auth.hex()}"\n', encoding="ascii")
        subprocess.run([sys.executable, "-B", "scripts/build_history_native.py", "--release"],
                       cwd=project, check=True)
        dist = project / "dist_nuitka/main.dist"
        if full:
            compile_app(project)
            if not (dist / "sqlite3.dll").exists():
                shutil.copyfile(Path(sys.base_prefix) / "DLLs/sqlite3.dll", dist / "sqlite3.dll")
        else:
            for name in release_trust.COMPONENTS:
                path = dist / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if name != "GinkgoVaultService.exe":
                    path.write_bytes(b"fixture")
            shutil.copyfile(next((project / "src/data").glob("_history_native*.pyd")), dist / "data/_history_native.pyd")
            dll = crypto_dll()
            shutil.copyfile(dll, dist / dll.name)
        (dist / ".bound_build").write_bytes(b"bound\n")
        sign = """
import os, sys
sys.path.insert(0, 'scripts')
import sign_release
sign_release.prompt = lambda _: sys.stdin.buffer.read()
sign_release.main()
"""
        env = dict(os.environ, GINKGO_RELEASE_KEY=str(key))
        subprocess.run([sys.executable, "-B", "-c", sign], cwd=project, check=True, input=secret, env=env)
        package = project / f"dist_installer/GinkgoApp_Setup_{release_version()}.exe"
        with patch.multiple(release_trust.release_public, ROOT_HEX=root.hex(), AUTH_HEX=auth.hex()):
            release_trust.verify_update(package)
            with package.open("ab") as stream:
                stream.write(b"x")
            try:
                release_trust.verify_update(package)
            except ValueError:
                print("OK: verified installer accepted, modified installer rejected")
            else:
                raise AssertionError("Modified installer accepted")


if __name__ == "__main__":
    main()
