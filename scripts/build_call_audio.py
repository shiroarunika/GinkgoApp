"""Build Ginkgo's Windows PCM extension with the active Python interpreter."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile


def find_compiler() -> Path | None:
    for name in ("cl.exe", "gcc.exe"):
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
        candidates = list(cache.glob("*/mingw*/bin/gcc.exe"))
        if candidates:
            return max(candidates, key=lambda path: path.stat().st_mtime)
    return None


def prepare_compiler(work: Path) -> Path:
    compiler = find_compiler()
    if compiler is None and "--bootstrap" in sys.argv[1:]:
        # Let Nuitka provision its supported MinGW compiler on a fresh build machine.
        probe = work / "ginkgo_compiler_probe.py"
        probe.write_text("ready = True\n", encoding="utf-8")
        subprocess.run([sys.executable, "-B", "-m", "nuitka", "--mode=module", "--mingw64",
                        "--assume-yes-for-downloads", probe], cwd=work, check=True)
        compiler = find_compiler()
    if compiler is None:
        raise SystemExit("C compiler not found. Use an MSVC Native Tools prompt, or put MinGW GCC on PATH.")
    return compiler


def main():
    if sys.platform != "win32":
        raise SystemExit("This build script targets Windows.")
    source = Path(__file__).resolve().parents[1] / "src" / "ui" / "chat" / "_call_audio_native.c"
    include = sysconfig.get_path("include")
    major, minor = sys.version_info[:2]
    library = Path(sys.base_prefix) / "libs" / f"python{major}{minor}.lib"
    output = source.with_name(source.stem + sysconfig.get_config_var("EXT_SUFFIX"))
    with tempfile.TemporaryDirectory(prefix="call-audio-", dir=source.parent) as directory:
        work = Path(directory)
        compiler = prepare_compiler(work)
        compiled = work / output.name
        if compiler.name.lower() == "cl.exe":
            command = [compiler, "/nologo", "/LD", "/O2", "/std:c11", f"/I{include}", source,
                       library, "/link", f"/OUT:{compiled}"]
        else:
            command = [compiler, "-shared", "-O3", "-std=c11", "-Wall", "-Wextra", "-Wno-unused-parameter",
                       "-I", include, source, library, "-o", compiled]
        subprocess.run(command, cwd=directory, check=True)
        # Reject an architecture mismatch or missing dependency before replacing the active extension.
        check = "import _call_audio_native as pcm; assert pcm.scale_pcm(b'\\x02\\x00', 50) == b'\\x01\\x00'"
        subprocess.run([sys.executable, "-B", "-c", check], cwd=directory, check=True)
        compiled.replace(output)
    print(f"Built {output}")


if __name__ == "__main__":
    main()
