import base64
import os
import threading
import time

from data.handled_log import log_handled as _log_handled

from data import userdata as userdata

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError as _exc:
    raise ImportError("The 'cryptography' package is required (pip install cryptography): "
                      "all local data is encrypted with it.") from _exc

VAULT_FILE = os.path.join(userdata.DATA_DIR, "vault.dat")
SECRETS_FILE = os.path.join(userdata.DATA_DIR, "secrets.dat")

_TOKEN_PREFIX = b"gAAAA"
_DPAPI_TAG = b"DPAPI1:"
_PLAIN_TAG = b"PLAIN1:"
_ENTROPY = b"GinkgoApp.vault.v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class VaultError(Exception):
    pass


class VaultUnavailable(OSError):
    pass

VAULT_READ_ATTEMPTS = 8
VAULT_READ_BASE_DELAY = 0.25


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    def blob_of(raw: bytes):
        buf = ctypes.create_string_buffer(raw, len(raw))
        return DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    blob_in, _keep_in = blob_of(data)
    blob_ent, _keep_ent = blob_of(_ENTROPY)
    blob_out = DATA_BLOB()
    try:
        if protect:
            ok = crypt32.CryptProtectData(ctypes.byref(blob_in), "GinkgoApp", ctypes.byref(blob_ent),
                                          None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
        else:
            ok = crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, ctypes.byref(blob_ent),
                                            None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    finally:
        if len(_keep_in):
            ctypes.memset(_keep_in, 0, len(_keep_in))
    if not ok:
        raise VaultError(f"Windows DPAPI failed (error {ctypes.get_last_error()}).")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData and blob_out.cbData:
            ctypes.memset(blob_out.pbData, 0, blob_out.cbData)
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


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
_legacy_fernet = None
_created_new = False


def _load_or_create() -> Fernet:
    global _created_new, _raw_key_32
    if _vault_exists():
        try:
            blob = _read_vault_blob()
        except FileNotFoundError:
            blob = None
        if blob is not None:
            try:
                raw_b64 = _unprotect_with_retry(blob)
                f = Fernet(raw_b64)
                _raw_key_32 = base64.urlsafe_b64decode(raw_b64)
                return f
            except Exception as e:
                moved = userdata.quarantine_corrupt(VAULT_FILE, f"{type(e).__name__}: {e}")
                userdata.add_notice(
                    "The local data key (vault.dat) could not be opened"
                    + (f" (saved as {os.path.basename(moved)})" if moved else "")
                    + ". This happens after Windows is reinstalled or the file is copied from another "
                      "account or PC. A new key was created: your identity and peer list start fresh, and "
                      "old chat history cannot be opened (the files are not deleted).")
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
    return Fernet(key)


def _get() -> Fernet:
    global _fernet
    if _fernet is None:
        with _lock:
            if _fernet is None:
                _fernet = _load_or_create()
    return _fernet


def created_new_key() -> bool:
    _get()
    return _created_new


def set_legacy_key(key: str):
    global _legacy_fernet
    try:
        _legacy_fernet = Fernet(key.encode("utf-8")) if key else None
    except Exception:
        _legacy_fernet = None


def raw_fernet_key() -> bytes:
    _get()
    if _raw_key_32 is None or len(_raw_key_32) != 32:
        raise VaultError("Vault key is not initialized.")
    return _raw_key_32


def encrypt(data: bytes) -> bytes:
    return _get().encrypt(data)


def decrypt(token: bytes) -> bytes:
    try:
        return _get().decrypt(token)
    except InvalidToken as e:
        raise VaultError("Data could not be decrypted with the current key.") from e


def decode_stored(raw: bytes, *, allow_plaintext: bool = True):
    stripped = raw.lstrip()
    if not stripped.startswith(_TOKEN_PREFIX):
        if not allow_plaintext:
            raise VaultError("Expected encrypted vault data; plaintext file rejected.")
        return raw, True
    try:
        return _get().decrypt(stripped), False
    except InvalidToken:
        _log_handled("[VAULT] decode_stored | Current key did not match", "DEBUG")
    if _legacy_fernet is not None:
        try:
            return _legacy_fernet.decrypt(stripped), True
        except InvalidToken:
            _log_handled("[VAULT] decode_stored | Legacy key did not match", "DEBUG")
    raise VaultError("Data could not be decrypted with the current key.")


def write_file(path: str, data: bytes):
    userdata.atomic_write_bytes(path, encrypt(data))


def read_file(path: str, *, allow_plaintext: bool = True):
    with open(path, "rb") as f:
        raw = f.read()
    return decode_stored(raw, allow_plaintext=allow_plaintext)


def reencrypt_legacy_files() -> int:
    failures = 0
    paths = []
    if os.path.isfile(userdata.PEERS_FILE):
        paths.append(userdata.PEERS_FILE)
    try:
        paths += [os.path.join(userdata.HISTORY_DIR, n) for n in os.listdir(userdata.HISTORY_DIR)
                  if n.endswith(".json")]
    except OSError as _exc:
        userdata.log_ignored("reencrypt_legacy_files", _exc)
    for path in paths:
        try:
            data, legacy = read_file(path)
            if legacy and data.strip():
                write_file(path, data)
        except VaultError:
            failures += 1
        except OSError as e:
            failures += 1
            userdata.log(f"[WARN] Encryption migration of {path!r} postponed: {type(e).__name__}: {e}")
    return failures


def protection_status() -> str:
    try:
        with open(VAULT_FILE, "rb") as f:
            head = f.read(16)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if head.startswith(_DPAPI_TAG):
        return "dpapi"
    if head.startswith(_PLAIN_TAG):
        return "plain"
    return "unknown"

