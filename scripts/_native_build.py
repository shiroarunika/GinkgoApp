import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile


def find_compiler() -> Path | None:
    for name in ("cl.exe", "g++.exe"):
        compiler = shutil.which(name)
        if compiler:
            return Path(compiler)

    arch = {"win-amd64": "x86_64", "win32": "x86", "win-arm64": "aarch64"}.get(sysconfig.get_platform())
    local_app_data = os.environ.get("LOCALAPPDATA")
    download_cache = os.environ.get("NUITKA_CACHE_DIR_DOWNLOADS")
    if arch and (download_cache or local_app_data):
        downloads = (Path(download_cache) if download_cache
                     else Path(local_app_data) / "Nuitka" / "Nuitka" / "Cache" / "downloads")
        cache = downloads / "gcc" / arch
        try:
            candidates = list(cache.glob("*/mingw*/bin/g++.exe"))
        except OSError:
            candidates = []
        if candidates:
            return max(candidates, key=lambda path: path.stat().st_mtime)
    return None


def prepare_compiler(work: Path) -> Path:
    compiler = find_compiler()
    if compiler is None and "--bootstrap" in sys.argv[1:]:
        probe = work / "ginkgo_cpp_probe.py"
        probe.write_text("ready = True\n", encoding="utf-8")
        subprocess.run([sys.executable, "-B", "-m", "nuitka", "--mode=module", "--mingw64",
                        "--assume-yes-for-downloads", probe], cwd=work, check=True)
        compiler = find_compiler()
    if compiler is None:
        raise SystemExit(
            "C++ compiler not found. Use an MSVC Native Tools prompt, put MinGW g++ on PATH, "
            "or run with --bootstrap (Nuitka MinGW64)."
        )
    return compiler


def build_cpp_extension(rel_source: str, *, defines: tuple[str, ...] = (), win_libs: tuple[str, ...] = (), smoke_code: str = "") -> Path:
    if sys.platform != "win32":
        raise SystemExit("This build script targets Windows.")
    source = Path(__file__).resolve().parents[1] / rel_source
    include = sysconfig.get_path("include")
    major, minor = sys.version_info[:2]
    library = Path(sys.base_prefix) / "libs" / f"python{major}{minor}.lib"
    output = source.with_name(source.stem + sysconfig.get_config_var("EXT_SUFFIX"))

    with tempfile.TemporaryDirectory(prefix=f"{source.stem}-", dir=source.parent) as directory:
        work = Path(directory)
        compiler = prepare_compiler(work)
        compiled = work / output.name
        if compiler.name.lower() == "cl.exe":
            command = [
                str(compiler), "/nologo", "/LD", "/O2", "/EHsc", "/std:c++17",
                *(f"/D{d}" for d in defines), f"/I{include}", str(source), str(library),
                *(f"{lib}.lib" for lib in win_libs),
                "/link", f"/OUT:{compiled}",
            ]
        else:
            command = [
                str(compiler), "-shared", "-O3", "-std=c++17",
                "-Wall", "-Wextra", "-Wno-unused-parameter",
                "-static-libgcc", "-static-libstdc++",
                *(f"-D{d}" for d in defines), "-I", include, str(source), str(library),
                *(f"-l{lib}" for lib in win_libs),
                "-Wl,-Bstatic", "-lstdc++", "-lgcc", "-lgcc_eh", "-lwinpthread", "-Wl,-Bdynamic",
                "-o", str(compiled),
            ]
        subprocess.run(command, cwd=directory, check=True)
        if smoke_code:
            subprocess.run([sys.executable, "-B", "-c", smoke_code], cwd=directory, check=True)
        try:
            compiled.replace(output)
        except PermissionError:
            stale_dir = Path(__file__).resolve().parents[1] / "build" / "stale_pyd"
            stale_dir.mkdir(parents=True, exist_ok=True)
            for old in stale_dir.glob("*.pyd*"):
                try:
                    old.unlink()
                except OSError:
                    pass
            moved = stale_dir / f"{output.name}.{os.getpid()}.old"
            output.replace(moved)
            compiled.replace(output)
    print(f"Built {output}")
    return output
