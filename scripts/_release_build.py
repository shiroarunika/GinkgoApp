"""Shared compile-time inputs for the bound client and service."""
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from core.release_trust import CRYPTO_NAMES, digest_file, policy


def release_version():
    version = json.loads((ROOT / "about.json").read_text(encoding="utf-8"))["fields"]["GinkgoApp Version"]
    if not re.fullmatch(r"\d+(\.\d+){2,3}", version, re.ASCII):
        raise ValueError("Invalid release version.")
    return version


def crypto_dll():
    matches = list((Path(sys.base_prefix) / "DLLs").glob("libcrypto*.dll"))
    if len(matches) != 1 or matches[0].name not in CRYPTO_NAMES:
        raise ValueError("Expected one supported Python libcrypto DLL.")
    return matches[0]


def release_defines():
    root, auth, _ = policy()
    dll = crypto_dll()
    return (f'GINKGO_ROOT_HEX="{root.hex()}"', f'GINKGO_AUTH_HEX="{auth.hex()}"',
            f'GINKGO_RELEASE_VERSION="{release_version()}"',
            f'GINKGO_CRYPTO_DLL="{dll.name}"', f'GINKGO_CRYPTO_HASH="{digest_file(dll).hex()}"')
