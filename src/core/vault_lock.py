"""Argon2id + ChaCha20-Poly1305 passphrase wrapper for vault.dat (GVLK1: format).

Protects vault.dat at rest with an interactive user passphrase before the
underlying DPAPI or GinkgoVaultService (TPM/DPAPI) envelope can be opened.
No passphrase is retained in memory after unlock or modification.
"""
from __future__ import annotations

import os
import struct
import unicodedata

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from data import userdata as userdata

LOCK_MAGIC = b"GVLK1:"
_HEADER_FMT = ">6sHBI16s12s"
_HEADER_LEN = struct.calcsize(_HEADER_FMT)

# OWASP-aligned interactive Argon2id defaults (64 MiB, 3 iterations, 4 lanes).
DEFAULT_ITERATIONS = 3
DEFAULT_LANES = 4
DEFAULT_MEMORY_KIB = 65536
MIN_PASSPHRASE_LEN = 8

_MAX_ITERATIONS = 20
_MAX_LANES = 16
_MIN_MEMORY_KIB = 8192
_MAX_MEMORY_KIB = 524288

_VALID_INNER_TAGS = (b"GVA1T", b"GVA1S", b"DPAPI1:", b"PLAIN1:")


class VaultLockError(Exception):
    """Base error for vault passphrase lock operations."""


class WrongPassphraseError(VaultLockError):
    """Raised when the supplied passphrase fails Argon2id / AEAD verification."""


def is_locked_blob(blob: bytes | None) -> bool:
    return bool(blob) and bytes(blob).startswith(LOCK_MAGIC)


def is_vault_locked(vault_file: str | None = None) -> bool:
    path = vault_file or os.path.join(userdata.DATA_DIR, "vault.dat")
    try:
        with open(path, "rb") as fh:
            head = fh.read(len(LOCK_MAGIC))
        return head == LOCK_MAGIC
    except OSError:
        return False


def _derive_key(passphrase: str, salt: bytes, iterations: int, lanes: int, memory_kib: int) -> bytes:
    if not isinstance(passphrase, str) or not passphrase:
        raise WrongPassphraseError("Passphrase is required.")
    pw_bytes = unicodedata.normalize("NFC", passphrase).encode("utf-8")
    kdf = Argon2id(
        salt=salt,
        length=32,
        iterations=int(iterations),
        lanes=int(lanes),
        memory_cost=int(memory_kib),
    )
    return kdf.derive(pw_bytes)


def lock_blob(
    inner_blob: bytes,
    passphrase: str,
    *,
    iterations: int = DEFAULT_ITERATIONS,
    lanes: int = DEFAULT_LANES,
    memory_kib: int = DEFAULT_MEMORY_KIB,
) -> bytes:
    if not inner_blob:
        raise VaultLockError("Cannot lock an empty vault envelope.")
    if is_locked_blob(inner_blob):
        raise VaultLockError("Vault envelope is already locked.")
    if not isinstance(passphrase, str) or len(passphrase) < MIN_PASSPHRASE_LEN:
        raise VaultLockError(f"Passphrase must be at least {MIN_PASSPHRASE_LEN} characters.")
    salt = os.urandom(16)
    nonce = os.urandom(12)
    header = struct.pack(
        _HEADER_FMT, LOCK_MAGIC, int(iterations), int(lanes), int(memory_kib), salt, nonce,
    )
    key = _derive_key(passphrase, salt, iterations, lanes, memory_kib)
    ct = ChaCha20Poly1305(key).encrypt(nonce, bytes(inner_blob), header)
    return header + ct


def parse_header(locked_blob: bytes) -> tuple[int, int, int, bytes, bytes]:
    if not locked_blob or len(locked_blob) <= _HEADER_LEN + 16:
        raise VaultLockError("Locked vault file is truncated or corrupted.")
    magic, iterations, lanes, memory_kib, salt, nonce = struct.unpack(
        _HEADER_FMT, locked_blob[:_HEADER_LEN],
    )
    if magic != LOCK_MAGIC:
        raise VaultLockError("Not an Argon2id-locked vault file.")
    if not (1 <= iterations <= _MAX_ITERATIONS
            and 1 <= lanes <= _MAX_LANES
            and _MIN_MEMORY_KIB <= memory_kib <= _MAX_MEMORY_KIB):
        raise VaultLockError("Locked vault header parameters are out of allowed bounds.")
    return iterations, lanes, memory_kib, salt, nonce


def unlock_blob(locked_blob: bytes, passphrase: str) -> bytes:
    iterations, lanes, memory_kib, salt, nonce = parse_header(locked_blob)
    header = locked_blob[:_HEADER_LEN]
    ciphertext = locked_blob[_HEADER_LEN:]
    key = _derive_key(passphrase, salt, iterations, lanes, memory_kib)
    try:
        inner = ChaCha20Poly1305(key).decrypt(nonce, ciphertext, header)
    except InvalidTag:
        raise WrongPassphraseError("Incorrect passphrase.") from None
    if not inner or not inner.startswith(_VALID_INNER_TAGS):
        raise VaultLockError("Unlocked vault envelope has an unrecognized format.")
    return inner


def verify_current_vault(passphrase: str, vault_file: str | None = None) -> bytes:
    """Verify passphrase against the on-disk locked vault.dat and return the inner blob."""
    path = vault_file or os.path.join(userdata.DATA_DIR, "vault.dat")
    try:
        with open(path, "rb") as fh:
            blob = fh.read()
    except OSError as exc:
        raise VaultLockError(f"Could not read vault.dat: {exc}") from exc
    if not is_locked_blob(blob):
        raise VaultLockError("App lock is not enabled on vault.dat.")
    return unlock_blob(blob, passphrase)


def enable_app_lock(passphrase: str, vault_file: str | None = None) -> None:
    """Wrap the existing vault.dat with Argon2id + ChaCha20-Poly1305."""
    from core import security_events
    path = vault_file or os.path.join(userdata.DATA_DIR, "vault.dat")
    if not os.path.isfile(path):
        raise VaultLockError("vault.dat does not exist yet.")
    with open(path, "rb") as fh:
        raw = fh.read()
    if is_locked_blob(raw):
        raise VaultLockError("App lock is already enabled.")
    if not raw.startswith(_VALID_INNER_TAGS):
        raise VaultLockError("vault.dat has an unsupported format.")
    wrapped = lock_blob(raw, passphrase)
    if unlock_blob(wrapped, passphrase) != raw:
        raise VaultLockError("App lock self-verification failed.")
    userdata.atomic_write_bytes(path, wrapped)
    security_events.emit("VAULT", "app_lock_enabled", "Enabled Argon2id app lock on vault.dat")


def change_passphrase(old_passphrase: str, new_passphrase: str, vault_file: str | None = None) -> None:
    from core import security_events
    path = vault_file or os.path.join(userdata.DATA_DIR, "vault.dat")
    inner = verify_current_vault(old_passphrase, path)
    wrapped = lock_blob(inner, new_passphrase)
    if unlock_blob(wrapped, new_passphrase) != inner:
        raise VaultLockError("New passphrase verification failed.")
    userdata.atomic_write_bytes(path, wrapped)
    security_events.emit("VAULT", "app_lock_changed", "Updated Argon2id app lock passphrase")


def disable_app_lock(old_passphrase: str, vault_file: str | None = None) -> None:
    from core import security_events
    path = vault_file or os.path.join(userdata.DATA_DIR, "vault.dat")
    inner = verify_current_vault(old_passphrase, path)
    userdata.atomic_write_bytes(path, inner)
    security_events.emit("VAULT", "app_lock_disabled", "Disabled Argon2id app lock on vault.dat", level="WARN")


def get_lock_params(vault_file: str | None = None) -> dict | None:
    """Return Argon2id KDF parameters of vault.dat if locked, else None."""
    path = vault_file or os.path.join(userdata.DATA_DIR, "vault.dat")
    try:
        with open(path, "rb") as fh:
            head = fh.read(_HEADER_LEN + 32)
        if not is_locked_blob(head):
            return None
        iterations, lanes, memory_kib, _salt, _nonce = parse_header(head)
        return {
            "kdf": "Argon2id",
            "iterations": iterations,
            "lanes": lanes,
            "memory_kib": memory_kib,
            "cipher": "ChaCha20-Poly1305",
        }
    except Exception:
        return None
