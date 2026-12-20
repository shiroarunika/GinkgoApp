"""Kunci data lokal: dibuat otomatis, SELALU aktif, dilindungi Windows DPAPI.

Semua file sensitif (secrets.dat, peers.json, histori chat, cache gambar) dienkripsi dengan
satu kunci data (Fernet). Kunci itu disimpan di vault.dat, dan vault.dat sendiri dibungkus
Windows DPAPI: hanya akun Windows yang sama, di Windows yang sama, yang bisa membukanya.
Menyalin folder data ke PC lain, atau memasang ulang Windows, membuat semua isinya tidak
terbaca. Itu disengaja: tidak ada backup kunci.

Yang TIDAK dienkripsi: config.conf (tema, port, preferensi; tidak ada rahasia di dalamnya),
file yang kita terima atau kirim (milik pengguna), dan foto profil.

Di luar Windows (hanya untuk pengembangan/pengujian) tidak ada DPAPI: kunci disimpan polos
dengan izin 0600 dan log memberi peringatan.

Modul ini hanya bergantung pada stdlib, `cryptography`, dan userdata.
"""
import os
import threading
import time

from data import userdata as userdata

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError as _exc:   # sengaja gagal keras: enkripsi tidak boleh diam-diam mati
    raise ImportError("The 'cryptography' package is required (pip install cryptography): "
                      "all local data is encrypted with it.") from _exc

VAULT_FILE = os.path.join(userdata.DATA_DIR, "vault.dat")
SECRETS_FILE = os.path.join(userdata.DATA_DIR, "secrets.dat")

_TOKEN_PREFIX = b"gAAAA"            # awal setiap token Fernet (versi 0x80 + timestamp)
_DPAPI_TAG = b"DPAPI1:"
_PLAIN_TAG = b"PLAIN1:"             # hanya non-Windows
_ENTROPY = b"GinkgoApp.vault.v1"    # entropi tambahan DPAPI khusus aplikasi ini
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class VaultError(Exception):
    """Data tidak bisa dibuka dengan kunci yang ada (kunci lain, atau file rusak)."""


class VaultUnavailable(OSError):
    """vault.dat ADA tetapi belum bisa dibaca (mis. antivirus/pengindeks sedang mengunci file).
    Ini galat SEMENTARA: kunci data TIDAK dibuat ulang dan file TIDAK dikarantina. Karena turunan
    OSError, pemanggil yang sudah menangani OSError (peers.json, histori) otomatis menundanya."""


# Percobaan ulang untuk galat baca sementara: jeda 0.25, 0.5, 0.75 ... detik (total sekitar 9 detik).
VAULT_READ_ATTEMPTS = 8
VAULT_READ_BASE_DELAY = 0.25


# ----------------------------------------------------------------------
# DPAPI (Windows)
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


# ----------------------------------------------------------------------
# Pembacaan vault.dat yang tahan galat sementara
def _vault_exists() -> bool:
    """True/False bila keberadaan file pasti. Galat selain 'tidak ada' (izin, file terkunci) BUKAN
    berarti file tidak ada: os.path.exists() menelannya jadi False, dan itu akan membuat kunci
    baru lalu menimpa vault.dat yang asli. Di sini galat itu dilaporkan sebagai VaultUnavailable."""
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
    """DPAPI kadang gagal sesaat; ulangi beberapa kali sebelum dianggap kunci tidak bisa dibuka.
    Format tidak dikenal / bukan Windows langsung gagal (pasti permanen)."""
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


# ----------------------------------------------------------------------
# Kunci data
_lock = threading.Lock()
_fernet = None
_legacy_fernet = None     # kunci histori lama (secrets.conf versi sebelumnya), hanya untuk migrasi
_created_new = False


def _load_or_create() -> Fernet:
    global _created_new
    if _vault_exists():
        # Galat baca sementara menjadi VaultUnavailable dan MERAMBAT ke pemanggil: tidak ada kunci
        # baru dan tidak ada karantina. Hanya kunci yang pasti tidak bisa dibuka (DPAPI menolak,
        # format tidak dikenal, isi bukan kunci Fernet) yang dianggap rusak.
        try:
            blob = _read_vault_blob()
        except FileNotFoundError:
            blob = None          # dihapus di antara dua pemeriksaan: perlakukan sebagai belum ada
        if blob is not None:
            try:
                return Fernet(_unprotect_with_retry(blob))
            except Exception as e:
                moved = userdata.quarantine_corrupt(VAULT_FILE, f"{type(e).__name__}: {e}")
                userdata.add_notice(
                    "The local data key (vault.dat) could not be opened"
                    + (f" (saved as {os.path.basename(moved)})" if moved else "")
                    + ". This happens after Windows is reinstalled or the file is copied from another "
                      "account or PC. A new key was created: your identity and peer list start fresh, and "
                      "old chat history cannot be opened (the files are not deleted).")
    # Tanpa vault.dat tetapi sudah ada data: data lama (dimigrasikan pemanggil dengan reencrypt_legacy_files)
    # atau data terenkripsi yang kuncinya hilang (pemanggil memberi tahu pengguna bila gagal dibuka).
    key = Fernet.generate_key()
    blob = _protect(key)
    userdata.atomic_write_bytes(VAULT_FILE, blob)
    if os.name != "nt":
        try:
            os.chmod(VAULT_FILE, 0o600)
        except OSError as _exc:
            userdata.log_ignored("_load_or_create", _exc)
    _created_new = True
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
    """Kunci histori versi lama: hanya dipakai membaca file lama saat migrasi."""
    global _legacy_fernet
    try:
        _legacy_fernet = Fernet(key.encode("utf-8")) if key else None
    except Exception:
        _legacy_fernet = None


# ----------------------------------------------------------------------
# API
def encrypt(data: bytes) -> bytes:
    return _get().encrypt(data)


def decrypt(token: bytes) -> bytes:
    try:
        return _get().decrypt(token)
    except InvalidToken as e:
        raise VaultError("Data could not be decrypted with the current key.") from e


def decode_stored(raw: bytes, *, allow_plaintext: bool = True):
    """Buka isi file simpanan. Return (data, perlu_dienkripsi_ulang).

    - token Fernet kunci data      -> (data, False)
    - token Fernet kunci lama      -> (data, True)   [migrasi dari versi sebelumnya]
    - bukan token (JSON polos lama) -> (raw, True)   [hanya bila allow_plaintext=True]
    Raise VaultError bila itu token tetapi tidak ada kunci yang cocok, atau bila plaintext
    ditolak (allow_plaintext=False)."""
    stripped = raw.lstrip()
    if not stripped.startswith(_TOKEN_PREFIX):
        if not allow_plaintext:
            raise VaultError("Expected encrypted vault data; plaintext file rejected.")
        return raw, True
    try:
        return _get().decrypt(stripped), False
    except InvalidToken:
        pass
    if _legacy_fernet is not None:
        try:
            return _legacy_fernet.decrypt(stripped), True
        except InvalidToken:
            pass
    raise VaultError("Data could not be decrypted with the current key.")


def write_file(path: str, data: bytes):
    """Enkripsi lalu tulis secara atomik."""
    userdata.atomic_write_bytes(path, encrypt(data))


def read_file(path: str, *, allow_plaintext: bool = True):
    """Baca file simpanan. FileNotFoundError/OSError diteruskan. Return (data, perlu_dienkripsi_ulang)."""
    with open(path, "rb") as f:
        raw = f.read()
    return decode_stored(raw, allow_plaintext=allow_plaintext)


def reencrypt_legacy_files() -> int:
    """Enkripsi ulang file lama (JSON polos, atau token kunci histori lama) dengan kunci data.
    Return jumlah file yang GAGAL dibuka (dibiarkan apa adanya)."""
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
    """Status perlindungan vault.dat untuk ditampilkan di UI, TANPA mendekripsi apa pun dan
    tanpa menunggu/mengulang (aman dipanggil dari thread UI). Salah satu dari:
    "dpapi" (dibungkus Windows DPAPI), "plain" (tanpa DPAPI; hanya non-Windows), "missing"
    (belum ada), "unreadable" (sementara tidak bisa dibaca), "unknown" (format tidak dikenal)."""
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

