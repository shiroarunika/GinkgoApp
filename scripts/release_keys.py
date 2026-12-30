"""Offline root operations and public release policy provisioning."""
import argparse
import getpass
import hashlib
import os
from pathlib import Path
import sys
import warnings

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from core import release_public
from core.release_trust import (AUTH_CONTEXT, authorized_key, check_rotation, policy,
                                read_exact, verify_update)


def private_path(path=None):
    if path is None:
        path = os.environ.get("GINKGO_RELEASE_KEY", ROOT.parent / "GinkgoPrivate/release/release.pem")
    path = Path(path).expanduser().resolve()
    if path.is_relative_to(ROOT):
        raise ValueError("Store private keys outside the repository.")
    return path


def generate(path, password):
    path = private_path(path)
    public = path.with_suffix(".pub")
    if not password or public.exists() or public == path:
        raise ValueError("A passphrase and unused key paths are required.")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.BestAvailableEncryption(password))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("xb") as file:
        file.write(pem)
    pin = key.public_key().public_bytes_raw()
    with public.open("xb") as file:
        file.write(pin)
    return pin


def read_key(path, password, pin):
    key = serialization.load_pem_private_key(private_path(path).read_bytes(), password)
    if not isinstance(key, Ed25519PrivateKey) or key.public_key().public_bytes_raw() != pin:
        raise ValueError("Incorrect Ed25519 key.")
    return key


def authorize(root_key, release, generation):
    if not 1 <= generation <= 0xffffffff or len(release) != 32:
        raise ValueError("Invalid release public key or generation.")
    data = generation.to_bytes(4, "big") + release
    auth = data + root_key.sign(AUTH_CONTEXT + data)
    authorized_key(root_key.public_key().public_bytes_raw(), auth)
    return auth


def activate(root, auth):
    authorized_key(root, auth)
    if release_public.ROOT_HEX or release_public.AUTH_HEX:
        old_root, old, _ = policy()
        if root != old_root:
            raise ValueError("Root replacement requires independent review.")
        check_rotation(root, old, auth)
    target = Path(release_public.__file__)
    temp = target.with_suffix(".tmp")
    with temp.open("x", encoding="ascii") as file:
        file.write('"""Public Ed25519 release policy."""\n')
        file.write(f'ROOT_HEX = "{root.hex()}"\nAUTH_HEX = "{auth.hex()}"\n')
    temp.replace(target)


def prompt(label):
    if not sys.stdin.isatty():
        raise ValueError("Use an interactive terminal.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(label + " passphrase: ").encode("utf-8")


def show(label, pin):
    print(label, "SHA-256:", hashlib.sha256(pin).hexdigest())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest="action", required=True)
    commands.add_parser("generate-root").add_argument("path", type=Path)
    commands.add_parser("generate-release")
    sub = commands.add_parser("authorize")
    sub.add_argument("root", type=Path)
    sub.add_argument("release_public", type=Path)
    sub.add_argument("generation", type=int)
    sub.add_argument("output", type=Path)
    sub = commands.add_parser("activate")
    sub.add_argument("root_public", type=Path)
    sub.add_argument("authorization", type=Path)
    commands.add_parser("check")
    commands.add_parser("verify").add_argument("installer", nargs="?")
    args = p.parse_args()
    if args.action.startswith("generate-"):
        path = private_path(getattr(args, "path", None))
        if path.exists() or path.with_suffix(".pub").exists():
            raise ValueError(f"Key files already exist. Refusing to overwrite: {path}")
        print("Encrypted private key:", path)
        password = prompt(args.action[9:].title())
        if password != prompt("Confirm"):
            raise ValueError("Passphrases differ.")
        pin = generate(path, password)
        read_key(path, password, pin)
        show(str(path.with_suffix(".pub")), pin)
    elif args.action == "authorize":
        root = read_exact(args.root.with_suffix(".pub"), 32)
        release = read_exact(args.release_public, 32)
        show("Root", root)
        show("Release", release)
        print("Generation:", args.generation)
        if input("Authorize this verified fingerprint? [y/N] ").lower() != "y":
            raise SystemExit("Cancelled.")
        key = read_key(args.root, prompt("Root"), root)
        data = authorize(key, release, args.generation)
        with args.output.open("xb") as file:
            file.write(data)
    elif args.action == "activate":
        root = read_exact(args.root_public, 32)
        auth = read_exact(args.authorization, 100)
        show("Root", root)
        show("Release", authorized_key(root, auth))
        print("Generation:", int.from_bytes(auth[:4], "big"))
        if input("Pin these verified fingerprints in source? [y/N] ").lower() != "y":
            raise SystemExit("Cancelled.")
        activate(root, auth)
        print("Review and commit src/core/release_public.py.")
    elif args.action == "verify":
        path = args.installer or input("Installer path: ").strip().strip('"')
        print("Verified release key SHA-256:", verify_update(path))
    else:
        root, auth, release = policy()
        show("Root", root)
        show("Release", release)
        print("Generation:", int.from_bytes(auth[:4], "big"))
        if not private_path().is_file():
            raise ValueError(f"Missing release key: {private_path()}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, EOFError, ValueError, TypeError) as error:
        raise SystemExit(str(error)) from None
