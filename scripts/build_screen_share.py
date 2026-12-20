"""Build Ginkgo's Windows C++17 screen-sharing native extension (_screen_share_native)."""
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


def main():
    if sys.platform != "win32":
        raise SystemExit("This build script targets Windows.")
    source = Path(__file__).resolve().parents[1] / "src" / "ui" / "chat" / "_screen_share_native.cpp"
    include = sysconfig.get_path("include")
    major, minor = sys.version_info[:2]
    library = Path(sys.base_prefix) / "libs" / f"python{major}{minor}.lib"
    output = source.with_name(source.stem + sysconfig.get_config_var("EXT_SUFFIX"))

    win_libs = [
        "d3d11", "dxgi", "gdi32", "user32", "ole32", "oleaut32", "windowscodecs", "uuid",
    ]

    with tempfile.TemporaryDirectory(prefix="screen-share-", dir=source.parent) as directory:
        work = Path(directory)
        compiler = prepare_compiler(work)
        compiled = work / output.name
        if compiler.name.lower() == "cl.exe":
            command = [
                str(compiler), "/nologo", "/LD", "/O2", "/EHsc", "/std:c++17",
                f"/I{include}", str(source), str(library),
                *(f"{lib}.lib" for lib in win_libs),
                "/link", f"/OUT:{compiled}",
            ]
        else:
            command = [
                str(compiler), "-shared", "-O3", "-std=c++17",
                "-Wall", "-Wextra", "-Wno-unused-parameter",
                "-static-libgcc", "-static-libstdc++",
                "-I", include, str(source), str(library),
                *(f"-l{lib}" for lib in win_libs),
                "-Wl,-Bstatic", "-lstdc++", "-lgcc", "-lwinpthread", "-Wl,-Bdynamic",
                "-o", str(compiled),
            ]
        subprocess.run(command, cwd=directory, check=True)

        # Smoke-test ABI, monitor listing, and synthetic H.264/JPEG encode -> decode roundtrip
        check = (
            "import _screen_share_native as m; "
            "mons = m.list_monitors(); "
            "assert isinstance(mons, list), f'bad mons: {mons}'; "
            "w, h = 128, 128; "
            "bgra = bytes([60, 120, 200, 255]) * (w * h); "
            "enc = m.encode_test_frame(w, h, bgra, m.CODEC_H264, 1500, 30); "
            "assert enc is not None and len(enc[2]) > 0, f'encode failed: {enc}'; "
            "dec = m.new_decoder(enc[0]); "
            "out = None\n"
            "for _ in range(3):\n"
            "    out = m.decode_frame(dec, enc[2])\n"
            "    if out is not None:\n"
            "        break\n"
            "m.close_decoder(dec); "
            "assert out is not None and out[0] == w and out[1] == h and len(out[2]) == w * h * 4, "
            "f'decode failed: codec={enc[0]} len={len(enc[2])} out={None if out is None else (out[0], out[1], len(out[2]))}'; "
            "print(f'Smoke OK: monitors={len(mons)}, codec={enc[0]}, encoded={len(enc[2])}B')"
        )
        subprocess.run([sys.executable, "-B", "-c", check], cwd=directory, check=True)
        compiled.replace(output)
    print(f"Built {output}")


if __name__ == "__main__":
    main()
