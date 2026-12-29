"""Build the Windows service. Unpinned builds cannot start as a service."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import tempfile

from _native_build import prepare_compiler

ROOT = Path(__file__).resolve().parents[1]


def build(client=None, self_test=False):
    target = ROOT / "build" / "GinkgoVaultService.exe"
    target.parent.mkdir(exist_ok=True)
    source = ROOT / "src/security/vault_service.cpp"
    if self_test:
        source = ROOT / "tests/security/native_vault_test.cpp"
        target = target.with_name("vault_test.exe")
    digest = hashlib.sha256(client.read_bytes()).hexdigest() if client else ""
    libs = ["bcrypt", "ncrypt", "crypt32", "wintrust", "advapi32"]
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        work = Path(directory)
        compiler = prepare_compiler(work)
        binary = work / target.name
        define = f'GINKGO_CLIENT_HASH="{digest}"'
        if compiler.name.lower() == "cl.exe":
            command = [compiler, "/EHsc", "/std:c++17", "/O2", "/MT", "/D" + define, source,
                       *(lib + ".lib" for lib in libs), "/link", "/OUT:" + str(binary)]
        else:
            command = [compiler, "-std=c++17", "-O2", "-Wall", "-static", "-D" + define,
                       source, *("-l" + lib for lib in libs), "-o", binary]
        subprocess.run(command, cwd=work, check=True)
        binary.replace(target)
    print(f"Built {target} ({'pinned' if digest else 'unprovisioned'})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--signed-client", type=Path)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    build(args.signed_client, args.self_test)
    if args.self_test:
        import os
        import sys
        env = os.environ.copy()
        env["PATH"] = str(Path(sys.base_prefix) / "DLLs") + os.pathsep + env["PATH"]
        subprocess.run([ROOT / "build/vault_test.exe"], check=True, env=env, timeout=20)
