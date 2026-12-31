import base64
from configparser import ConfigParser
import ctypes
import os
import shutil
import threading
import time

from data.handled_log import log_handled as _log_handled

from data import userdata as userdata
from core.bound_vault import BoundVault, TAGS
from core import security_events as security_events
from core import vault_lock as vault_lock

try:
    from cryptography.fernet import Fernet, InvalidToken
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError as _exc:
    raise ImportError("The 'cryptography' package is required (pip install cryptography): "
                      "all local data is encrypted with it.") from _exc

VAULT_FILE = os.path.join(userdata.DATA_DIR, "vault.dat")
SECRETS_FILE = os.path.join(userdata.DATA_DIR, "secrets.dat")
SUBKEYS_MARKER = os.path.join(userdata.DATA_DIR, ".vault_subkeys")

_TOKEN_PREFIX = b"gAAAA"
_DPAPI_TAG = b"DPAPI1:"
_PLAIN_TAG = b"PLAIN1:"

# Domain IDs — MUST match src/security/vault_pipe.hpp and src/security/fernet.hpp!
DOMAIN_UNIFIED = 0
DOMAIN_IDENTITY = 1
DOMAIN_HISTORY = 2
DOMAIN_INDEX = 3
DOMAIN_MEDIA = 4
DOMAIN_STATE = 5

_DOMAIN_BY_NAME = {
    "": DOMAIN_UNIFIED,
    "unified": DOMAIN_UNIFIED,
    "identity": DOMAIN_IDENTITY,
    "history": DOMAIN_HISTORY,
    "index": DOMAIN_INDEX,
    "media": DOMAIN_MEDIA,
    "state": DOMAIN_STATE,
}

_HKDF_SALT = b"GinkgoApp.subkeys.salt.v1"
_HKDF_INFO = {
    DOMAIN_IDENTITY: b"GinkgoApp.subkey.identity.v1",
    DOMAIN_HISTORY: b"GinkgoApp.subkey.history.v1",
    DOMAIN_INDEX: b"GinkgoApp.subkey.index.v1",
    DOMAIN_MEDIA: b"GinkgoApp.subkey.media.v1",
    DOMAIN_STATE: b"GinkgoApp.subkey.state.v1",
}


class VaultError(Exception):
    pass


class VaultUnavailable(OSError):
    pass


VAULT_READ_ATTEMPTS = 8
VAULT_READ_BASE_DELAY = 0.25


def _resolve_domain(domain: str | int | None) -> int:
    if not domain:
        return DOMAIN_UNIFIED
    if isinstance(domain, int):
        return domain if 0 <= domain <= DOMAIN_STATE else DOMAIN_UNIFIED
    return _DOMAIN_BY_NAME.get(str(domain).strip().lower(), DOMAIN_UNIFIED)


def _derive_domain_raw_key(master_32: bytes, domain: int) -> bytes:
    if domain == DOMAIN_UNIFIED:
        return master_32
    info = _HKDF_INFO.get(domain)
    if info is None:
        raise VaultError(f"Unknown vault subkey domain: {domain}")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=info,
    ).derive(master_32)


def _read_device_flag(section: str, key: str, default: bool = False) -> bool:
    """Read a boolean from device.conf directly (safe before config.reader loads)."""
    try:
        if not os.path.isfile(userdata.DEVICE_FILE):
            return default
        parser = ConfigParser(interpolation=None)
        with open(userdata.DEVICE_FILE, "r", encoding="utf-8-sig", errors="replace") as fh:
            parser.read_string(fh.read())
        return parser.getboolean(section, key, fallback=default)
    except Exception:
        return default


def _dpapi(data: bytes, protect: bool) -> bytes:
    from core.windows_dpapi import dpapi
    try:
        return dpapi(data, protect)
    except OSError as exc:
        raise VaultError(str(exc)) from exc


def _protect(key: bytes) -> bytes:
    if os.name == "nt":
        return _DPAPI_TAG + _dpapi(key, True)
    userdata.log("[WARN] Not Windows: the data key is stored WITHOUT DPAPI protection (development only).")
    return _PLAIN_TAG + key


def _unprotect(blob: bytes) -> bytes:
    if blob.startswith(_DPAPI_TAG):
        if os.name != "nt":
            raise VaultError("vault.dat was created with Windows DPAPI and cannot be opened on this system.")
        return _dpapi(blob[len(_DPAPI_TAG):], False)
    if blob.startswith(_PLAIN_TAG):
        if os.name == "nt":
            raise VaultError("Unprotected PLAIN1 vault.dat is not allowed on Windows.")
        return blob[len(_PLAIN_TAG):]
    raise VaultError("vault.dat has an unknown format.")


def _vault_exists() -> bool:
    last = None
    for attempt in range(VAULT_READ_ATTEMPTS):
        try:
            os.stat(VAULT_FILE)
            return True
        except FileNotFoundError:
            return False
        except OSError as e:
            last = e
            time.sleep(VAULT_READ_BASE_DELAY * (attempt + 1))
    raise VaultUnavailable(f"vault.dat could not be checked: {type(last).__name__}: {last}") from last


def _read_vault_blob() -> bytes:
    last = None
    for attempt in range(VAULT_READ_ATTEMPTS):
        try:
            with open(VAULT_FILE, "rb") as f:
                return f.read()
        except FileNotFoundError:
            raise
        except OSError as e:
            last = e
            time.sleep(VAULT_READ_BASE_DELAY * (attempt + 1))
    raise VaultUnavailable(f"vault.dat could not be read: {type(last).__name__}: {last}") from last


def _unprotect_with_retry(blob: bytes) -> bytes:
    attempts = 3 if (blob.startswith(_DPAPI_TAG) and os.name == "nt") else 1
    last = None
    for attempt in range(attempts):
        try:
            return _unprotect(blob)
        except VaultError as e:
            last = e
            if attempt + 1 < attempts:
                time.sleep(0.3)
    raise last


_lock = threading.Lock()
_fernet = None
_raw_key_32 = None
_subkey_fernets: dict[int, Fernet] = {}
_created_new = False
_pending_unlocked_blob: bytes | None = None
_pending_rewrap_pw: str | None = None
_unlocked_inner_tag: bytes = b""


def provide_unlocked_vault(inner_blob: bytes, rewrap_passphrase: str | None = None) -> None:
    """Supply the Argon2id-unwrapped vault envelope before ensure_available()."""
    global _pending_unlocked_blob, _pending_rewrap_pw
    with _lock:
        _pending_unlocked_blob = bytes(inner_blob)
        _pending_rewrap_pw = rewrap_passphrase or None


def is_app_locked() -> bool:
    return vault_lock.is_vault_locked(VAULT_FILE)


def subkeys_enabled() -> bool:
    return os.path.isfile(SUBKEYS_MARKER)


def _write_vault_envelope(envelope: bytes, passphrase: str | None = None) -> None:
    """Write vault.dat, automatically re-wrapping with GVLK1: if App Lock is active."""
    locked = is_app_locked()
    if locked:
        if not passphrase:
            raise VaultError("Vault is locked with Argon2id; passphrase is required to update vault.dat.")
        data = vault_lock.lock_blob(envelope, passphrase)
    else:
        data = envelope
    userdata.atomic_write_bytes(VAULT_FILE, data)


def _open_bound(blob: bytes, rewrap_passphrase: str | None = None):
    global _unlocked_inner_tag
    try:
        session = BoundVault(blob)
        if session.envelope != blob:
            # Confirm the new envelope can be reopened before replacing the old file.
            probe = os.urandom(32)
            token = session.encrypt(probe)
            session = BoundVault(session.envelope)
            if session.decrypt(token) != probe:
                raise VaultUnavailable("Vault key verification failed.")
            if os.path.isfile(SECRETS_FILE):
                with open(SECRETS_FILE, "rb") as handle:
                    dom = DOMAIN_IDENTITY if subkeys_enabled() else DOMAIN_UNIFIED
                    session.decrypt(handle.read(), domain=dom)
            _write_vault_envelope(session.envelope, passphrase=rewrap_passphrase)
        _unlocked_inner_tag = session.envelope[:5]
        return session
    except (OSError, InvalidToken, VaultError, vault_lock.VaultLockError) as exc:
        detail = str(exc).strip()
        msg = detail if detail else "Cannot unlock the app-bound vault. Check GinkgoVault and the TPM."
        raise VaultUnavailable(msg) from exc


def _enforce_force_tpm(backend) -> None:
    """Enforce [advanced] force_tpm = true with deep TPM 2.0 verification."""
    if not _read_device_flag("advanced", "force_tpm", False):
        return
    if isinstance(backend, BoundVault):
        if not backend.envelope.startswith(TAGS[0]):
            security_events.emit(
                "VAULT", "force_tpm_blocked",
                "Startup blocked: Force TPM 2.0 is enabled but vault envelope is not GVA1T",
                level="ERROR",
            )
            raise VaultUnavailable(
                "Force TPM 2.0 is enabled, but this profile's vault is not sealed with TPM 2.0 (GVA1T).\n"
                "Migrate the vault to TPM 2.0 or disable Force TPM 2.0 in device.conf."
            )
        ok, detail = backend.probe_tpm()
        if not ok:
            security_events.emit(
                "VAULT", "force_tpm_probe_failed",
                f"Startup blocked: Deep TPM 2.0 check failed ({detail})",
                level="ERROR",
            )
            raise VaultUnavailable(
                f"Force TPM 2.0 is enabled, but deep TPM 2.0 hardware verification failed ({detail}).\n"
                "Ensure TPM 2.0 is enabled and ready in BIOS/UEFI and Windows Security."
            )
        security_events.emit("VAULT", "force_tpm_verified", f"Deep TPM 2.0 check passed ({detail})")
    else:
        # Dev/non-bound build: still check local hardware TPM 2.0 presence if Force TPM is enabled.
        ok, detail = probe_tpm_hardware_local()
        if not ok:
            security_events.emit(
                "VAULT", "force_tpm_hw_missing",
                f"Startup blocked: Force TPM 2.0 enabled, local TPM 2.0 unavailable ({detail})",
                level="ERROR",
            )
            raise VaultUnavailable(
                f"Force TPM 2.0 is enabled, but no working TPM 2.0 hardware was detected ({detail})."
            )


def _load_or_create() -> Fernet | BoundVault:
    global _created_new, _raw_key_32, _pending_unlocked_blob, _pending_rewrap_pw, _unlocked_inner_tag
    rewrap_pw = _pending_rewrap_pw
    unlocked_blob = _pending_unlocked_blob
    _pending_unlocked_blob = None
    _pending_rewrap_pw = None
    try:
        if _vault_exists():
            try:
                blob = _read_vault_blob()
            except FileNotFoundError:
                blob = None
            if blob is not None:
                if not blob:
                    raise VaultUnavailable("Empty vault.dat. Restore its original contents.")
                if vault_lock.is_locked_blob(blob):
                    if unlocked_blob is None:
                        raise VaultUnavailable(
                            "This profile is protected by an Argon2id App Lock passphrase. "
                            "Unlock Ginkgo App before opening the vault."
                        )
                    blob = unlocked_blob
                if blob.startswith(TAGS) or userdata.BOUND_BUILD:
                    backend = _open_bound(blob, rewrap_passphrase=rewrap_pw)
                    _enforce_force_tpm(backend)
                    return backend
                try:
                    raw_b64 = _unprotect_with_retry(blob)
                    f = Fernet(raw_b64)
                    _raw_key_32 = base64.urlsafe_b64decode(raw_b64)
                    _subkey_fernets.clear()
                    _unlocked_inner_tag = blob[:7]
                    _enforce_force_tpm(f)
                    return f
                except VaultUnavailable:
                    raise
                except Exception as e:
                    raise VaultUnavailable("Could not unlock vault.dat. The existing key was preserved.") from e
        if os.path.exists(SECRETS_FILE) or os.path.exists(os.path.join(userdata.HISTORY_DIR, "history.db")):
            raise VaultUnavailable("Existing profile has no vault.dat. Restore its original key.")
        if userdata.BOUND_BUILD:
            session = _open_bound(b"")
            _enforce_force_tpm(session)
            _created_new = True
            return session
        key = Fernet.generate_key()
        blob = _protect(key)
        userdata.atomic_write_bytes(VAULT_FILE, blob)
        if os.name != "nt":
            try:
                os.chmod(VAULT_FILE, 0o600)
            except OSError as _exc:
                userdata.log_ignored("_load_or_create", _exc)
        _created_new = True
        _raw_key_32 = base64.urlsafe_b64decode(key)
        _subkey_fernets.clear()
        _unlocked_inner_tag = blob[:7]
        f = Fernet(key)
        _enforce_force_tpm(f)
        return f
    finally:
        rewrap_pw = None
        unlocked_blob = None


def _get() -> Fernet | BoundVault:
    global _fernet
    if _fernet is None:
        with _lock:
            if _fernet is None:
                _fernet = _load_or_create()
    return _fernet


def _local_fernet_for_domain(domain_id: int) -> Fernet:
    backend = _get()
    if domain_id == DOMAIN_UNIFIED:
        return backend
    f = _subkey_fernets.get(domain_id)
    if f is None:
        if _raw_key_32 is None or len(_raw_key_32) != 32:
            raise VaultError("Vault key is not initialized.")
        sub_raw = _derive_domain_raw_key(_raw_key_32, domain_id)
        f = Fernet(base64.urlsafe_b64encode(sub_raw))
        _subkey_fernets[domain_id] = f
    return f


def _encrypt_with_domain(data: bytes, domain_id: int) -> bytes:
    backend = _get()
    if isinstance(backend, BoundVault):
        return backend.encrypt(data, domain=domain_id)
    return _local_fernet_for_domain(domain_id).encrypt(data)


def _decrypt_with_domain(token: bytes, domain_id: int) -> bytes:
    backend = _get()
    try:
        if isinstance(backend, BoundVault):
            return backend.decrypt(token, domain=domain_id)
        return _local_fernet_for_domain(domain_id).decrypt(token)
    except InvalidToken as e:
        raise VaultError("Data could not be decrypted with the current key.") from e


def created_new_key() -> bool:
    _get()
    return _created_new


def ensure_available():
    _get()


def history_credentials() -> bytes:
    if isinstance(_get(), BoundVault):
        return b""
    return raw_fernet_key()


def raw_fernet_key() -> bytes:
    _get()
    if _raw_key_32 is None or len(_raw_key_32) != 32:
        raise VaultError("Vault key is not initialized.")
    return _raw_key_32


def _active_domain_id(domain: str | int | None) -> int:
    if not subkeys_enabled():
        return DOMAIN_UNIFIED
    return _resolve_domain(domain)


def encrypt(data: bytes, *, domain: str | int = DOMAIN_UNIFIED) -> bytes:
    return _encrypt_with_domain(data, _active_domain_id(domain))


def decrypt(token: bytes, *, domain: str | int = DOMAIN_UNIFIED) -> bytes:
    return _decrypt_with_domain(token, _active_domain_id(domain))


def decode_stored(raw: bytes, *, allow_plaintext: bool = True, domain: str | int = DOMAIN_UNIFIED):
    stripped = raw.lstrip()
    if not stripped.startswith(_TOKEN_PREFIX):
        if not allow_plaintext:
            raise VaultError("Expected encrypted vault data; plaintext file rejected.")
        return raw, True
    try:
        return _decrypt_with_domain(stripped, _active_domain_id(domain)), False
    except VaultError:
        _log_handled("[VAULT] decode_stored | Current key did not match", "DEBUG")
    raise VaultError("Data could not be decrypted with the current key.")


def write_file(path: str, data: bytes, *, domain: str | int = DOMAIN_UNIFIED):
    userdata.atomic_write_bytes(path, encrypt(data, domain=domain))


def read_file(path: str, *, allow_plaintext: bool = True, domain: str | int = DOMAIN_UNIFIED):
    with open(path, "rb") as f:
        raw = f.read()
    return decode_stored(raw, allow_plaintext=allow_plaintext, domain=domain)


def probe_tpm_hardware_local() -> tuple[bool, str]:
    """Check Windows TBS directly for TPM 2.0 device presence (no service required)."""
    if os.name != "nt":
        return False, "NON_WINDOWS"
    try:
        tbs = ctypes.WinDLL("tbs", use_last_error=True)

        class _TPM_DEVICE_INFO(ctypes.Structure):
            _fields_ = [
                ("structVersion", ctypes.c_uint32),
                ("tpmVersion", ctypes.c_uint32),
                ("tpmInterfaceType", ctypes.c_uint32),
                ("tpmImpRevision", ctypes.c_uint32),
            ]

        tbs.Tbsi_GetDeviceInfo.argtypes = [ctypes.c_uint32, ctypes.POINTER(_TPM_DEVICE_INFO)]
        tbs.Tbsi_GetDeviceInfo.restype = ctypes.c_uint32
        info = _TPM_DEVICE_INFO()
        rc = tbs.Tbsi_GetDeviceInfo(ctypes.sizeof(info), ctypes.byref(info))
        if rc != 0:
            return False, f"TBS_ERR:0x{rc:08X}"
        if info.tpmVersion != 2:
            return False, f"TPM_VERSION:{info.tpmVersion}"
        return True, f"HW_TPM2_PRESENT:if={info.tpmInterfaceType}:rev={info.tpmImpRevision}"
    except Exception as exc:
        return False, f"TBS_LOAD_ERR:{type(exc).__name__}"


def probe_tpm_deep() -> tuple[bool, str]:
    """Run deep TPM 2.0 verification (TBS + PCP + non-exportable RSA-OAEP round-trip via service)."""
    backend = _fernet
    if isinstance(backend, BoundVault):
        ok, detail = backend.probe_tpm()
        security_events.emit(
            "VAULT", "tpm_deep_probe",
            f"Deep TPM 2.0 probe: {'PASS' if ok else 'FAIL'} ({detail})",
            level="INFO" if ok else "WARN",
        )
        return ok, detail
    hw_ok, hw_detail = probe_tpm_hardware_local()
    return False, f"NO_BOUND_SERVICE|{hw_detail}" if hw_ok else f"NO_BOUND_SERVICE|{hw_detail}"


def migrate_vault_mode(target_mode: str, *, passphrase: str | None = None) -> str:
    """Migrate vault.dat between 'T' (GVA1T TPM 2.0) and 'S' (GVA1S DPAPI-only)."""
    global _unlocked_inner_tag
    mode = str(target_mode or "").strip().upper()
    if mode not in ("T", "S"):
        raise VaultError("Target mode must be 'T' (TPM 2.0) or 'S' (GVA1S).")
    backend = _get()
    if not isinstance(backend, BoundVault):
        raise VaultError("TPM/GVA1S vault migration is only available in signed Release builds with GinkgoVaultService.")
    if is_app_locked():
        if not passphrase:
            raise VaultError("Passphrase is required to re-wrap vault.dat while App Lock is enabled.")
        vault_lock.verify_current_vault(passphrase, VAULT_FILE)
    if mode == "T":
        ok, detail = backend.probe_tpm()
        if not ok:
            raise VaultError(f"Deep TPM 2.0 check failed ({detail}); cannot migrate to GVA1T.")
    new_env = backend.migrate_mode(mode)
    # Verify the new envelope reopens cleanly before replacing vault.dat
    probe = os.urandom(32)
    token = backend.encrypt(probe)
    check = BoundVault(new_env)
    if check.decrypt(token) != probe:
        raise VaultError("Re-wrapped vault envelope failed verification.")
    _write_vault_envelope(new_env, passphrase=passphrase)
    _unlocked_inner_tag = new_env[:5]
    label = "bound_tpm" if mode == "T" else "bound"
    security_events.emit(
        "VAULT", "vault_mode_migrated",
        f"Migrated vault.dat envelope to {'GVA1T (TPM 2.0)' if mode == 'T' else 'GVA1S (DPAPI-only)'}",
        level="INFO" if mode == "T" else "WARN",
    )
    return label


def _prune_subkey_backups(keep: int = 2) -> None:
    backups_dir = os.path.join(userdata.DATA_DIR, "backups")
    try:
        entries = sorted(
            (n for n in os.listdir(backups_dir) if n.startswith("pre-subkeys-")),
            reverse=True,
        )
    except OSError:
        return
    for old_name in entries[keep:]:
        shutil.rmtree(os.path.join(backups_dir, old_name), ignore_errors=True)


def _subkey_migration_targets() -> list[tuple[str, int, bool]]:
    """Return list of (abs_path, separated_domain_id, require_encrypted) for all vault-encrypted files.

    Explicitly includes:
      - identity: secrets.dat
      - state:    peers.json, fixed_groups.json, peer_prefs.json, window_state.json, transfers/resume_state.json
      - media:    voicenotes/*, clipboard/*, profile/*, peer_photos/*, default_avatars/*, thumbs/*
      - history:  any remaining legacy history/*.json
    (history/history.db is rekeyed atomically in SQLite by _history_native.engine_rekey_subkeys.)
    """
    targets: list[tuple[str, int, bool]] = []
    single_files = (
        (SECRETS_FILE, DOMAIN_IDENTITY, True),
        (userdata.PEERS_FILE, DOMAIN_STATE, False),
        (userdata.FIXED_GROUPS_FILE, DOMAIN_STATE, True),
        (os.path.join(userdata.DATA_DIR, "peer_prefs.json"), DOMAIN_STATE, False),
        (os.path.join(userdata.DATA_DIR, "window_state.json"), DOMAIN_STATE, False),
        (os.path.join(userdata.TRANSFERS_DIR, "resume_state.json"), DOMAIN_STATE, False),
    )
    for path, dom, req_enc in single_files:
        if os.path.isfile(path):
            targets.append((path, dom, req_enc))

    media_dirs = (
        userdata.VOICE_DIR,
        userdata.CLIPBOARD_DIR,
        userdata.MY_PROFILE_DIR,
        userdata.PEER_PHOTO_DIR,
        userdata.DEFAULT_AVATAR_DIR,
        os.path.join(userdata.DATA_DIR, "thumbs"),
    )
    for folder in media_dirs:
        if not folder or not os.path.isdir(folder):
            continue
        try:
            for entry in os.scandir(folder):
                if not entry.is_file(follow_symlinks=False):
                    continue
                low = entry.name.lower()
                if low.endswith((".tmp", ".part", ".subkey_mig")) or ".corrupt-" in low:
                    continue
                targets.append((entry.path, DOMAIN_MEDIA, False))
        except OSError:
            continue

    if os.path.isdir(userdata.HISTORY_DIR):
        try:
            for entry in os.scandir(userdata.HISTORY_DIR):
                if entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".json"):
                    targets.append((entry.path, DOMAIN_HISTORY, False))
        except OSError:
            pass

    return targets


def migrate_subkeys(
    enable: bool,
    *,
    on_close_history=None,
    on_reopen_history=None,
) -> dict:
    """Atomically migrate all local profile data between unified key and separated HKDF subkeys.

    Creates a pre-migration backup under DATA_DIR/backups/pre-subkeys-<stamp>/ and rolls back
    automatically if any file or history.db rekey fails.
    """
    enable = bool(enable)
    currently = subkeys_enabled()
    if enable == currently:
        return {"changed": False, "migrated_files": 0, "history_rows": 0, "backup_dir": ""}

    _get()
    if callable(on_close_history):
        on_close_history()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = os.path.join(userdata.DATA_DIR, "backups", f"pre-subkeys-{stamp}")
    os.makedirs(backup_dir, exist_ok=True)

    targets = _subkey_migration_targets()
    db_path = os.path.join(userdata.HISTORY_DIR, "history.db")
    has_db = os.path.isfile(db_path)

    # 1. Pre-migration backup of every target file + history.db + marker
    backed_up: list[tuple[str, str]] = []
    try:
        for path, _dom, _req in targets:
            rel = os.path.relpath(path, userdata.DATA_DIR)
            dst = os.path.join(backup_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(path, dst)
            backed_up.append((path, dst))
        if has_db:
            for suf in ("", "-wal", "-shm", "-journal"):
                src_db = db_path + suf
                if os.path.isfile(src_db):
                    rel = os.path.relpath(src_db, userdata.DATA_DIR)
                    dst = os.path.join(backup_dir, rel)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src_db, dst)
                    backed_up.append((src_db, dst))
        if os.path.isfile(SUBKEYS_MARKER):
            shutil.copy2(SUBKEYS_MARKER, os.path.join(backup_dir, ".vault_subkeys"))
    except Exception as exc:
        shutil.rmtree(backup_dir, ignore_errors=True)
        if callable(on_reopen_history):
            on_reopen_history()
        raise VaultError(f"Pre-migration backup failed: {exc}") from exc

    # 2. Stage re-encrypted copies into sibling *.subkey_mig files BEFORE mutating live files
    staged: list[tuple[str, str]] = []
    try:
        for path, sep_dom, req_enc in targets:
            with open(path, "rb") as fh:
                raw = fh.read()
            if not raw:
                continue
            src_dom = sep_dom if currently else DOMAIN_UNIFIED
            dst_dom = sep_dom if enable else DOMAIN_UNIFIED
            stripped = raw.lstrip()
            if stripped.startswith(_TOKEN_PREFIX):
                plain = _decrypt_with_domain(stripped, src_dom)
                new_blob = _encrypt_with_domain(plain, dst_dom)
            else:
                if req_enc:
                    raise VaultError(f"Expected encrypted vault token in {os.path.basename(path)}")
                # Plaintext media (e.g. written while Disable file encryption was on) stays plaintext;
                # legacy plaintext state/history JSON gets encrypted under the destination domain.
                if sep_dom == DOMAIN_MEDIA:
                    continue
                new_blob = _encrypt_with_domain(raw, dst_dom)
            tmp_path = path + ".subkey_mig"
            userdata.atomic_write_bytes(tmp_path, new_blob)
            staged.append((tmp_path, path))

        # 3. Rekey history.db atomically in SQLite (v2 <-> v3)
        history_rekeyed = False
        if has_db:
            from data import _history_native
            cred = history_credentials()
            history_rekeyed = bool(_history_native.engine_rekey_subkeys(db_path, cred, enable))

        # 4. Commit all staged files + marker
        for tmp_path, dst_path in staged:
            userdata.replace_file(tmp_path, dst_path)
        staged.clear()

        if enable:
            userdata.atomic_write_text(
                SUBKEYS_MARKER,
                f"version=1\nkdf=HKDF-SHA256\ncreated={time.strftime('%Y-%m-%dT%H:%M:%S')}\n",
            )
        elif os.path.isfile(SUBKEYS_MARKER):
            os.remove(SUBKEYS_MARKER)

        _prune_subkey_backups(keep=2)
    except Exception as exc:
        # Clean up staged temps
        for tmp_path, _dst_path in staged:
            try:
                if os.path.isfile(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
        # Roll back from pre-migration backup
        for orig_path, bak_path in backed_up:
            try:
                if os.path.isfile(bak_path):
                    shutil.copy2(bak_path, orig_path)
            except OSError:
                pass
        bak_marker = os.path.join(backup_dir, ".vault_subkeys")
        try:
            if os.path.isfile(bak_marker):
                shutil.copy2(bak_marker, SUBKEYS_MARKER)
            elif os.path.isfile(SUBKEYS_MARKER):
                os.remove(SUBKEYS_MARKER)
        except OSError:
            pass
        if callable(on_reopen_history):
            on_reopen_history()
        security_events.emit(
            "VAULT", "subkeys_migration_failed",
            f"Subkey migration ({'enable' if enable else 'disable'}) failed and rolled back: {type(exc).__name__}",
            level="ERROR",
        )
        raise VaultError(f"Vault subkey migration failed (original data restored): {exc}") from exc

    if callable(on_reopen_history):
        on_reopen_history()

    security_events.emit(
        "VAULT", "subkeys_migrated",
        f"{'Enabled' if enable else 'Disabled'} separate vault subkeys "
        f"({len(targets)} files checked, history_db={'rekeyed' if history_rekeyed else 'absent'})",
        level="INFO",
    )
    return {
        "changed": True,
        "enabled": enable,
        "migrated_files": len(targets),
        "history_rekeyed": history_rekeyed,
        "backup_dir": backup_dir,
    }


def reencrypt_legacy_files() -> int:
    failures = 0
    paths: list[tuple[str, str]] = []
    if os.path.isfile(userdata.PEERS_FILE):
        paths.append((userdata.PEERS_FILE, "state"))
    try:
        paths += [
            (os.path.join(userdata.HISTORY_DIR, n), "history")
            for n in os.listdir(userdata.HISTORY_DIR)
            if n.endswith(".json")
        ]
    except OSError as _exc:
        userdata.log_ignored("reencrypt_legacy_files", _exc)
    for path, dom in paths:
        try:
            data, legacy = read_file(path, domain=dom)
            if legacy and data.strip():
                write_file(path, data, domain=dom)
        except VaultError:
            failures += 1
        except OSError as e:
            failures += 1
            userdata.log(f"[WARN] Encryption migration of {path!r} postponed: {type(e).__name__}: {e}")
    try:
        from core import vault_media as vault_media
        vault_media.migrate_legacy_media()
    except Exception as _exc:
        userdata.log_ignored("reencrypt_legacy_files.media", _exc)
    return failures


def protection_status() -> str:
    try:
        with open(VAULT_FILE, "rb") as f:
            head = f.read(16)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if head.startswith(vault_lock.LOCK_MAGIC):
        inner = _unlocked_inner_tag
        if inner.startswith(TAGS):
            return "bound_tpm" if inner.startswith(TAGS[0]) else "bound"
        if inner.startswith(_DPAPI_TAG):
            return "dpapi"
        if inner.startswith(_PLAIN_TAG):
            return "plain"
        return "locked"
    if head.startswith(TAGS):
        return "bound_tpm" if head.startswith(TAGS[0]) else "bound"
    if head.startswith(_DPAPI_TAG):
        return "dpapi"
    if head.startswith(_PLAIN_TAG):
        return "plain"
    return "unknown"


def service_health() -> str:
    """Return live bound-vault service state ('connected', 'disconnected', 'idle', or 'local')."""
    if not userdata.BOUND_BUILD and not isinstance(_fernet, BoundVault):
        return "local"
    try:
        from data import _history_native
        fn = getattr(_history_native, "vault_status", None)
        return str(fn()) if callable(fn) else "idle"
    except Exception:
        return "disconnected"
