"""Ekspor / impor semua data pengguna (%APPDATA%\\GinkgoApp) ke SATU file cadangan.

EKSPOR
  1. File yang dikenal dibaca dari folder data; yang terenkripsi kunci data lokal (vault) DIDEKRIPSI.
  2. Semuanya dimasukkan ke satu zip (data/<path> + manifest.json).
  3. Ada password  -> zip dienkripsi per potongan 1 MiB dengan ChaCha20-Poly1305 (AEAD: enkripsi +
                      autentikasi), kunci dari password lewat scrypt. Dienkripsi langsung saat
                      ditulis, jadi isi yang sudah didekripsi tidak pernah menyentuh disk.
     Password kosong -> zip biasa TANPA enkripsi (bisa dibuka alat apa pun).

IMPOR
  File dibuka (password diminta bila terenkripsi), SELURUH isinya diautentikasi sebelum dibaca, lalu
  disiapkan (staging) dalam bentuk akhirnya: data yang dulu terenkripsi dienkripsi ulang dengan kunci
  data PC ini. Penerapannya dilakukan saat aplikasi dijalankan ulang (apply_pending_import_early),
  SEBELUM config dibaca, supaya tidak tertimpa data yang masih ada di memori. Data lama dipindahkan
  ke backups/pre-import-<waktu>, tidak dihapus.

Tidak ikut diekspor: vault.dat (kunci terikat akun Windows; PC tujuan membuat kunci sendiri), log,
cache thumbnail, dan file yang kita terima (Documents\\GinkgoApp, milik pengguna).

Modul ini hanya memakai stdlib + userdata di level modul; vault dan cryptography diimpor saat
dipakai, jadi apply_pending_import_early() aman dipanggil paling awal.
"""
import configparser
import hashlib
import io
import json
import os
import re
import shutil
import struct
import tempfile
import time
import unicodedata
import zipfile

from data import userdata as userdata

FORMAT_VERSION = 1
APP_NAME = "GinkgoApp"
MAGIC = b"GINKGOBK"
EXT_ENCRYPTED = ".ginkgobak"
EXT_PLAIN = ".zip"

# --- Kontainer terenkripsi -------------------------------------------------
#   MAGIC(8) | versi(1) | kdf(1)=1 scrypt | log2N(1) | r(1) | p(1) | log2(ukuran potongan)(1) | salt(16)
#   lalu potongan: ciphertext(<= ukuran potongan) + tag(16). Nonce = counter(8) + penanda-terakhir(1)
#   + 3 nol; seluruh header menjadi AAD tiap potongan. Penanda terakhir mencegah pemotongan file.
KDF_SCRYPT = 1
SCRYPT_LOG2N, SCRYPT_R, SCRYPT_P = 17, 8, 1          # 128 MiB, sekitar 0,3-0,5 detik
CHUNK_LOG2 = 20
TAG_LEN = 16
SALT_LEN = 16
HEADER_LEN = len(MAGIC) + 6 + SALT_LEN
SPOOL_MAX = 64 * 1024 * 1024                          # lebih dari ini, hasil dekripsi dialihkan ke disk sementara

# Batas pengaman terhadap file buatan jahat
MAX_KDF_MEMORY = 1 << 30
MAX_FILES = 200_000
MAX_FILE_BYTES = 1 << 30
MAX_TOTAL_BYTES = 8 << 30
MAX_MANIFEST_BYTES = 32 * 1024 * 1024

# --- Isi yang dikenal (ekspor dan impor memakai daftar yang sama) ---------------
ROOT_FILES = ("config.conf", "secrets.dat", "peers.json", "peer_prefs.json")
ROOT_DIRS = ("history", "profile", "peer_photos", "clipboard")
_TOKEN_PREFIX = b"gAAAA"                              # awal token Fernet (kunci data vault)

PENDING_DIR = os.path.join(userdata.DATA_DIR, "import_pending")
_STAGED = "staged"
_PLAN = "plan.json"
BACKUPS_DIR = os.path.join(userdata.DATA_DIR, "backups")


_MUST_ENCRYPT_ROOT = frozenset({"secrets.dat", "peers.json", "fixed_groups.json", "peer_prefs.json"})
# Security-sensitive config keys stripped when importing an unauthenticated plaintext .zip
_PLAIN_IMPORT_BLOCKED_OPTIONS = (
    ("security", "ignore_key_change"),
    ("security", "require_signed"),
    ("security", "require_signed_discovery"),
    ("security", "forward_secrecy"),
    ("security", "allow_ip_roaming"),
    ("security", "allow_broadcast_discovery"),
    ("paste", "unc_advanced"),
    ("paste", "unc_mode"),
    ("transfer", "auto_accept_safe_files"),
    ("groups", "invite_mode"),
)


def _must_encrypt_rel(rel: str) -> bool:
    return rel in _MUST_ENCRYPT_ROOT or rel.startswith("history/")


def _sanitize_imported_config(text: str, data_dir: str, *, encrypted_backup: bool) -> str:
    """Validate imported config.conf: always strip UNC/external pp_path; for unencrypted .zip
    backups also strip security-downgrade overrides that could have been tampered with."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except Exception:
        return text
    changed = False
    if parser.has_option("rootacc", "pp_path"):
        pp = parser.get("rootacc", "pp_path", fallback="").strip()
        bad_pp = False
        if not pp or pp.startswith("\\\\") or pp.startswith("//"):
            bad_pp = True
        else:
            try:
                prof_dir = os.path.normcase(os.path.abspath(os.path.join(data_dir, "profile")))
                pp_abs = os.path.normcase(os.path.abspath(pp))
                bad_pp = os.path.commonpath([pp_abs, prof_dir]) != prof_dir
            except ValueError:
                bad_pp = True
        if bad_pp:
            parser.remove_option("rootacc", "pp_path")
            changed = True
    if not encrypted_backup:
        for sec, opt in _PLAIN_IMPORT_BLOCKED_OPTIONS:
            if parser.has_option(sec, opt):
                parser.remove_option(sec, opt)
                changed = True
    if not changed:
        return text
    buf = io.StringIO()
    parser.write(buf)
    return buf.getvalue()


class _Spool:
    """Seekable backup decryption buffer: stays in RAM up to `max_size`, then spills to an
    ephemerally ChaCha20-Poly1305-encrypted TemporaryFile inside DATA_DIR (never plaintext %TEMP%)."""

    _PAGE_SIZE = 65536
    _DISK_PAGE = _PAGE_SIZE + TAG_LEN

    def __init__(self, max_size: int = SPOOL_MAX, spill_dir: str = None):
        self._max_size = max_size
        self._dir = spill_dir or userdata.DATA_DIR
        self._mem = io.BytesIO()
        self._fp = None
        self._aead = None
        self._salt = b""
        self._tail = bytearray()
        self._page_count = 0
        self._finalized = False
        self._length = 0
        self._pos = 0
        self._cache_idx = -1
        self._cache_data = b""

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return True

    def _rollover(self):
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        os.makedirs(self._dir, exist_ok=True)
        self._fp = tempfile.TemporaryFile(dir=self._dir)
        self._aead = ChaCha20Poly1305(os.urandom(32))
        self._salt = os.urandom(4)
        existing = self._mem.getvalue()
        self._mem.close()
        self._mem = None
        self._write_spilled(existing)

    def _encrypt_page(self, idx: int, plain: bytes):
        nonce = self._salt + struct.pack(">Q", idx)
        aad = struct.pack(">Q", idx)
        self._fp.seek(idx * self._DISK_PAGE)
        self._fp.write(self._aead.encrypt(nonce, plain, aad))

    def _write_spilled(self, data: bytes):
        self._tail += data
        while len(self._tail) >= self._PAGE_SIZE:
            page = bytes(self._tail[:self._PAGE_SIZE])
            del self._tail[:self._PAGE_SIZE]
            self._encrypt_page(self._page_count, page)
            self._page_count += 1

    def _finalize_spilled(self):
        if self._fp is not None and not self._finalized:
            if self._tail:
                self._encrypt_page(self._page_count, bytes(self._tail))
                self._tail.clear()
                self._page_count += 1
            self._finalized = True

    def write(self, data) -> int:
        if not data:
            return 0
        b = bytes(data)
        if self._fp is None:
            if self._length + len(b) > self._max_size:
                self._rollover()
                self._write_spilled(b)
            else:
                self._mem.write(b)
        else:
            self._write_spilled(b)
        self._length += len(b)
        self._pos = self._length
        return len(b)

    def tell(self) -> int:
        return self._pos if self._fp is not None else self._mem.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if self._fp is None:
            pos = self._mem.seek(offset, whence)
            self._pos = pos
            return pos
        self._finalize_spilled()
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._length + offset
        else:
            raise ValueError(f"invalid whence: {whence}")
        if target < 0:
            raise ValueError("negative seek position")
        self._pos = target
        return self._pos

    def _read_page(self, idx: int) -> bytes:
        if idx == self._cache_idx:
            return self._cache_data
        start = idx * self._PAGE_SIZE
        plain_len = min(self._PAGE_SIZE, self._length - start)
        self._fp.seek(idx * self._DISK_PAGE)
        ct = self._fp.read(plain_len + TAG_LEN)
        nonce = self._salt + struct.pack(">Q", idx)
        aad = struct.pack(">Q", idx)
        plain = self._aead.decrypt(nonce, ct, aad)
        self._cache_idx = idx
        self._cache_data = plain
        return plain

    def read(self, size: int = -1) -> bytes:
        if self._fp is None:
            data = self._mem.read(size)
            self._pos = self._mem.tell()
            return data
        self._finalize_spilled()
        if self._pos >= self._length or size == 0:
            return b""
        remaining = self._length - self._pos if (size is None or size < 0) else min(size, self._length - self._pos)
        chunks = []
        while remaining > 0:
            idx = self._pos // self._PAGE_SIZE
            off = self._pos % self._PAGE_SIZE
            page = self._read_page(idx)
            take = min(remaining, len(page) - off)
            if take <= 0:
                break
            chunks.append(page[off:off + take])
            self._pos += take
            remaining -= take
        return b"".join(chunks)

    def flush(self):
        if self._fp is not None:
            self._fp.flush()

    def close(self):
        self._cache_idx = -1
        self._cache_data = b""
        self._tail.clear()
        self._aead = None
        if self._mem is not None:
            self._mem.close()
            self._mem = None
        if self._fp is not None:
            self._fp.close()
            self._fp = None


class DataTransferError(Exception):
    """Galat yang pesannya aman ditampilkan langsung ke pengguna."""


class WrongPasswordError(DataTransferError):
    """Password salah (atau file cadangan diubah)."""


# ======================================================================
# Kriptografi
def _derive_key(password: str, salt: bytes, log2n: int, r: int, p: int) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    pw = unicodedata.normalize("NFC", password).encode("utf-8")
    return Scrypt(salt=salt, length=32, n=1 << log2n, r=r, p=p).derive(pw)


def _make_header(salt: bytes) -> bytes:
    return MAGIC + struct.pack("BBBBBB", FORMAT_VERSION, KDF_SCRYPT, SCRYPT_LOG2N, SCRYPT_R,
                               SCRYPT_P, CHUNK_LOG2) + salt


def _parse_header(header: bytes):
    """-> (log2n, r, p, chunk_log2, salt). Menolak parameter di luar batas (anti-DoS)."""
    if len(header) < HEADER_LEN or header[:len(MAGIC)] != MAGIC:
        raise DataTransferError("This is not a Ginkgo backup file.")
    version, kdf, log2n, r, p, chunk_log2 = struct.unpack("BBBBBB", header[len(MAGIC):len(MAGIC) + 6])
    if version > FORMAT_VERSION:
        raise DataTransferError("This backup was made by a newer version of Ginkgo. Please update the app.")
    if version != FORMAT_VERSION or kdf != KDF_SCRYPT:
        raise DataTransferError("Unsupported backup format.")
    if not (12 <= log2n <= 22 and 1 <= r <= 32 and 1 <= p <= 8 and 12 <= chunk_log2 <= 24):
        raise DataTransferError("The backup file header is invalid.")
    if 128 * (1 << log2n) * r * p > MAX_KDF_MEMORY:
        raise DataTransferError("The backup file asks for too much memory or CPU to open.")
    return log2n, r, p, chunk_log2, header[len(MAGIC) + 6:HEADER_LEN]


def _nonce(counter: int, final: bool) -> bytes:
    return struct.pack(">QBxxx", counter, 1 if final else 0)


class _AeadWriter:
    """File-like (hanya write/close) yang mengenkripsi aliran ke `fp` per potongan. Potongan terakhir
    selalu ditahan sampai close() supaya bisa diberi penanda 'terakhir'."""

    def __init__(self, fp, key: bytes, header: bytes, chunk_size: int):
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        self._fp = fp
        self._aead = ChaCha20Poly1305(key)
        self._aad = header
        self._size = chunk_size
        self._buf = bytearray()
        self._counter = 0
        self._closed = False
        fp.write(header)

    def write(self, data) -> int:
        self._buf += data
        while len(self._buf) > self._size:
            self._emit(bytes(self._buf[:self._size]), False)
            del self._buf[:self._size]
        return len(data)

    def flush(self):
        pass

    def _emit(self, chunk: bytes, final: bool):
        self._fp.write(self._aead.encrypt(_nonce(self._counter, final), chunk, self._aad))
        self._counter += 1

    def close(self):
        if not self._closed:
            self._closed = True
            self._emit(bytes(self._buf), True)
            self._buf.clear()


def _decrypt_to_spool(src, password: str):
    """Dekripsi + autentikasi SELURUH isi `src` (file terbuka di awal) ke file sementara yang bisa di-seek.
    Tidak ada byte yang dipakai sebelum semua potongan lolos autentikasi."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    header = src.read(HEADER_LEN)
    log2n, r, p, chunk_log2, salt = _parse_header(header)
    key = _derive_key(password, salt, log2n, r, p)
    aead = ChaCha20Poly1305(key)
    size = (1 << chunk_log2) + TAG_LEN

    out = _Spool(max_size=SPOOL_MAX)
    counter, carry = 0, b""
    try:
        while True:
            block = carry + src.read(size - len(carry))
            carry = b""
            if len(block) < TAG_LEN:
                raise DataTransferError("The backup file is incomplete.")
            if len(block) == size:
                carry = src.read(1)
                final = not carry
            else:
                final = True
            try:
                out.write(aead.decrypt(_nonce(counter, final), block, header))
            except InvalidTag:
                if counter == 0:
                    raise WrongPasswordError("Wrong password, or the backup file was modified.") from None
                raise DataTransferError("The backup file is damaged or was modified.") from None
            counter += 1
            if final:
                break
        out.seek(0)
        return out
    except BaseException:
        out.close()
        raise


# ======================================================================
# Format file
def detect_format(path: str) -> str:
    """'encrypted' (kontainer password) atau 'plain' (zip biasa). DataTransferError bila bukan cadangan."""
    try:
        with open(path, "rb") as f:
            head = f.read(len(MAGIC))
    except OSError as e:
        raise DataTransferError(f"The file could not be opened: {e}") from e
    if head == MAGIC:
        return "encrypted"
    if head[:4] == b"PK\x03\x04":
        return "plain"
    raise DataTransferError("This is not a Ginkgo backup file.")


# ======================================================================
# Jalur dan pemetaan path
def _safe_relpath(rel):
    """Path relatif aman di dalam folder data, atau None. Hanya isi yang dikenal yang diterima."""
    if not isinstance(rel, str) or not rel or len(rel) > 400 or "\\" in rel or "\x00" in rel:
        return None
    parts = rel.split("/")
    for part in parts:
        if (not part or part in (".", "..") or len(part) > 200 or ":" in part
                or part != part.strip() or part.endswith(".")
                or part.split(".")[0].lower() in userdata._RESERVED_NAMES):
            return None
    if len(parts) == 1 and parts[0] in ROOT_FILES:
        return rel
    if len(parts) >= 2 and parts[0] in ROOT_DIRS:
        return rel
    return None


def _valid_source_dir(old_dir: str) -> bool:
    if not isinstance(old_dir, str):
        return False
    cleaned = old_dir.strip().rstrip("/\\")
    return len(cleaned) >= 6 and ("/" in cleaned or "\\" in cleaned)


def _make_remapper(old_dir: str, new_dir: str):
    """Fungsi str -> str yang mengganti awalan folder data LAMA dengan yang BARU (path absolut di histori
    dan config menunjuk ke folder data PC asal). None bila sama atau tidak diketahui."""
    if not _valid_source_dir(old_dir) or not new_dir:
        return None
    old_clean = old_dir.rstrip("/\\")
    new_base = new_dir.rstrip("/\\")
    n = len(old_clean)
    old_key = old_clean.replace("/", "\\").lower()
    if old_key == new_base.replace("/", "\\").lower():
        return None

    def remap(s: str) -> str:
        if len(s) >= n and s[:n].replace("/", "\\").lower() == old_key and (len(s) == n or s[n] in "/\\"):
            return new_base + s[n:]
        return s
    return remap


def _remap_json(obj, remap):
    if isinstance(obj, str):
        return remap(obj)
    if isinstance(obj, list):
        return [_remap_json(x, remap) for x in obj]
    if isinstance(obj, dict):
        return {k: _remap_json(v, remap) for k, v in obj.items()}
    return obj


def _remap_text(text: str, old_dir: str, new_dir: str) -> str:
    if not _valid_source_dir(old_dir):
        return text
    old_clean = old_dir.rstrip("/\\")
    new_base = new_dir.rstrip("/\\")
    pattern = re.compile("|".join(re.escape(v) for v in {old_clean, old_clean.replace("\\", "/")}), re.I)
    return pattern.sub(lambda _m: new_base, text)


def _is_reparse_or_link(path: str) -> bool:
    """True for symlinks AND Windows NTFS directory junctions (which os.path.islink misses on Python 3.10)."""
    if os.path.islink(path):
        return True
    try:
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
        return bool(attrs & 0x0400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return True


# ======================================================================
# EKSPOR
def _collect_files():
    """[(relpath, abspath)] untuk isi yang dikenal di folder data."""
    root = userdata.DATA_DIR
    items = []
    for name in ROOT_FILES:
        full = os.path.join(root, name)
        if os.path.isfile(full) and not _is_reparse_or_link(full):
            items.append((name, full))
    for folder in ROOT_DIRS:
        base = os.path.join(root, folder)
        if not os.path.isdir(base) or _is_reparse_or_link(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not _is_reparse_or_link(os.path.join(dirpath, d)))
            for fname in sorted(filenames):
                if fname.endswith(".tmp") or ".corrupt-" in fname:
                    continue
                if folder == "history" and fname in ("history.db", "history.db-wal", "history.db-shm", "history.db-journal"):
                    continue
                full = os.path.join(dirpath, fname)
                if _is_reparse_or_link(full) or not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                if _safe_relpath(rel) is not None:
                    items.append((rel, full))
    return items


def _read_for_export(path: str):
    """-> (terenkripsi_vault, data_terdekripsi)."""
    with open(path, "rb") as f:
        raw = f.read()
    if raw.lstrip().startswith(_TOKEN_PREFIX):
        from core import vault as vault
        data, _legacy = vault.decode_stored(raw)
        return True, data
    return False, raw


def export_data(dest_path: str, password: str = "") -> dict:
    """Tulis cadangan ke dest_path. Password kosong -> zip biasa tanpa enkripsi.
    Return {path, files, bytes, size, encrypted, skipped:[(path, alasan)]}."""
    password = password or ""
    encrypted = bool(password)
    items = _collect_files()
    entries, skipped, total = [], [], 0
    dest_dir = os.path.dirname(os.path.abspath(dest_path)) or "."
    os.makedirs(dest_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dest_dir, prefix=".ginkgo_exp_", suffix=".part")

    try:
        with os.fdopen(fd, "wb") as fp:
            if encrypted:
                salt = os.urandom(SALT_LEN)
                header = _make_header(salt)
                key = _derive_key(password, salt, SCRYPT_LOG2N, SCRYPT_R, SCRYPT_P)
                sink = _AeadWriter(fp, key, header, 1 << CHUNK_LOG2)
            else:
                sink = fp
            with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for rel, full in items:
                    try:
                        was_encrypted, data = _read_for_export(full)
                    except Exception as e:      # kunci lain / file terkunci / rusak: lewati, jangan gagalkan semuanya
                        skipped.append((rel, f"{type(e).__name__}"))
                        continue
                    zf.writestr(f"data/{rel}", data)
                    entries.append({"path": rel, "enc": was_encrypted, "size": len(data),
                                    "sha256": hashlib.sha256(data).hexdigest()})
                    total += len(data)
                # Ekspor chat dari SQLite history.db sebagai history/<stem>.json portabel
                exported_rels = {e["path"] for e in entries}
                try:
                    from data.history_store import HistoryStore
                    store = HistoryStore(userdata.HISTORY_DIR)
                    try:
                        for stem, payload in store.export_all_chats():
                            rel = f"history/{stem}.json"
                            if rel in exported_rels:
                                continue
                            zf.writestr(f"data/{rel}", payload)
                            entries.append({"path": rel, "enc": True, "size": len(payload),
                                            "sha256": hashlib.sha256(payload).hexdigest()})
                            total += len(payload)
                    finally:
                        store.close()
                except Exception as e:
                    skipped.append(("history/history.db", f"{type(e).__name__}"))
                manifest = {
                    "format": FORMAT_VERSION, "app": APP_NAME,
                    "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "source_data_dir": userdata.DATA_DIR, "source_os": os.name,
                    "files": entries,
                }
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
            if encrypted:
                sink.close()
            fp.flush()
            os.fsync(fp.fileno())
        userdata.replace_file(tmp_path, dest_path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError as _exc:
            userdata.log_ignored("export_data", _exc)
        raise
    return {"path": dest_path, "files": len(entries), "bytes": total, "size": os.path.getsize(dest_path),
            "encrypted": encrypted, "skipped": skipped}


# ======================================================================
# IMPOR
class Archive:
    """Cadangan yang sudah dibuka dan lolos autentikasi. Pakai: Archive(path, password) -> .info ->
    .stage() -> .close()  (atau `with`)."""

    def __init__(self, path: str, password: str = ""):
        self.path = path
        self.encrypted = detect_format(path) == "encrypted"
        self._src = None
        self._zip = None
        self._spool = None
        try:
            if self.encrypted:
                if not password:
                    raise WrongPasswordError("This backup is encrypted. Enter its password.")
                with open(path, "rb") as f:
                    self._spool = _decrypt_to_spool(f, password)
                self._zip = zipfile.ZipFile(self._spool)
            else:
                self._src = open(path, "rb")
                self._zip = zipfile.ZipFile(self._src)
            self.manifest = self._read_manifest()
            self.info = self._build_info()
        except zipfile.BadZipFile as e:
            self.close()
            raise DataTransferError("The backup file is damaged.") from e
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        for obj in (self._zip, self._spool, self._src):
            if obj is not None:
                try:
                    obj.close()
                except Exception as _exc:
                    userdata.log_ignored("close", _exc)
        self._zip = self._spool = self._src = None

    # ------------------------------------------------------------------
    def _read_manifest(self) -> dict:
        try:
            info = self._zip.getinfo("manifest.json")
        except KeyError:
            raise DataTransferError("This is not a Ginkgo backup (manifest is missing).") from None
        if info.file_size > MAX_MANIFEST_BYTES:
            raise DataTransferError("The backup manifest is too large.")
        try:
            with self._zip.open(info) as mf:
                raw_manifest = mf.read(MAX_MANIFEST_BYTES + 1)
            if len(raw_manifest) > MAX_MANIFEST_BYTES:
                raise DataTransferError("The backup manifest is too large.")
            manifest = json.loads(raw_manifest.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise DataTransferError("The backup manifest is damaged.") from None
        if not isinstance(manifest, dict) or manifest.get("app") != APP_NAME:
            raise DataTransferError("This is not a Ginkgo backup.")
        if not isinstance(manifest.get("format"), int) or manifest["format"] > FORMAT_VERSION:
            raise DataTransferError("This backup was made by a newer version of Ginkgo. Please update the app.")
        files = manifest.get("files")
        if not isinstance(files, list) or len(files) > MAX_FILES:
            raise DataTransferError("The backup manifest is invalid.")
        seen, total = set(), 0
        for f in files:
            if not isinstance(f, dict):
                raise DataTransferError("The backup manifest is invalid.")
            rel = _safe_relpath(f.get("path"))
            size = f.get("size")
            digest = f.get("sha256")
            if (rel is None or not isinstance(f.get("enc"), bool) or not isinstance(size, int)
                    or isinstance(size, bool) or not 0 <= size <= MAX_FILE_BYTES
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise DataTransferError("The backup contains an invalid entry and was rejected.")
            key = rel.lower()
            if key in seen:
                raise DataTransferError("The backup contains duplicate entries and was rejected.")
            seen.add(key)
            total += size
            try:
                zinfo = self._zip.getinfo(f"data/{rel}")
            except KeyError:
                raise DataTransferError(f"The backup is incomplete ({rel} is missing).") from None
            if zinfo.file_size != size:
                raise DataTransferError(f"The backup is damaged ({rel} has the wrong size).")
        if total > MAX_TOTAL_BYTES:
            raise DataTransferError("The backup is too large.")
        return manifest

    def _build_info(self) -> dict:
        files = self.manifest["files"]
        paths = [f["path"] for f in files]
        return {
            "created": str(self.manifest.get("created", "")),
            "encrypted": self.encrypted,
            "files": len(files),
            "bytes": sum(f["size"] for f in files),
            "chats": sum(1 for p in paths if p.startswith("history/")),
            "identity": "secrets.dat" in paths,
            "contacts": "peers.json" in paths,
            "source_dir": str(self.manifest.get("source_data_dir", "")),
        }

    # ------------------------------------------------------------------
    def stage(self) -> dict:
        """Siapkan data dalam bentuk akhir di import_pending/. Belum mengubah data aktif: diterapkan
        saat aplikasi dijalankan ulang. Return ringkasan."""
        from core import vault as vault

        remap = _make_remapper(str(self.manifest.get("source_data_dir", "")), userdata.DATA_DIR)
        old_dir = str(self.manifest.get("source_data_dir", ""))
        shutil.rmtree(PENDING_DIR, ignore_errors=True)
        staged_root = os.path.join(PENDING_DIR, _STAGED)
        os.makedirs(staged_root, exist_ok=True)
        written = []
        try:
            for f in self.manifest["files"]:
                rel = f["path"]
                with self._zip.open(f"data/{rel}") as member:
                    data = member.read(f["size"] + 1)
                if len(data) != f["size"] or hashlib.sha256(data).hexdigest() != f["sha256"]:
                    raise DataTransferError(f"The backup is damaged ({rel} failed its integrity check).")

                if rel == "config.conf":
                    try:
                        text = data.decode("utf-8")
                        if remap is not None:
                            text = _remap_text(text, old_dir, userdata.DATA_DIR)
                        text = _sanitize_imported_config(text, userdata.DATA_DIR,
                                                         encrypted_backup=self.encrypted)
                        data = text.encode("utf-8")
                    except UnicodeDecodeError as _exc:
                        userdata.log_ignored("stage", _exc)
                elif remap is not None:
                    if rel == "peers.json" or (rel.startswith("history/") and rel.endswith(".json")):
                        try:
                            obj = json.loads(data.decode("utf-8-sig"))
                            data = json.dumps(_remap_json(obj, remap), ensure_ascii=False,
                                              separators=(",", ":")).encode("utf-8")
                        except (ValueError, UnicodeDecodeError) as _exc:
                            userdata.log_ignored("stage", _exc)

                target = os.path.join(staged_root, *rel.split("/"))
                encrypt_file = f["enc"] or _must_encrypt_rel(rel)
                userdata.atomic_write_bytes(target, vault.encrypt(data) if encrypt_file else data)
                written.append(rel)
            plan = {"created": time.strftime("%Y-%m-%d %H:%M:%S"), "files": written,
                    "backup_created": self.info["created"], "source_dir": old_dir}
            userdata.atomic_write_text(os.path.join(PENDING_DIR, _PLAN), json.dumps(plan, indent=1))
        except BaseException:
            shutil.rmtree(PENDING_DIR, ignore_errors=True)
            raise
        return {"files": len(written), "bytes": self.info["bytes"]}


# ======================================================================
# Impor yang menunggu
def pending_import_info():
    """Info impor yang sudah disiapkan tapi belum diterapkan, atau None."""
    try:
        with open(os.path.join(PENDING_DIR, _PLAN), encoding="utf-8") as f:
            plan = json.load(f)
        return {"created": plan.get("created", ""), "files": len(plan.get("files", [])),
                "backup_created": plan.get("backup_created", "")}
    except (OSError, ValueError):
        return None


def discard_pending_import():
    shutil.rmtree(PENDING_DIR, ignore_errors=True)


def _prune_old_backups(keep: int = 2):
    """Keep only the most recent `keep` pre-import backups so old secrets/histories don't linger indefinitely."""
    try:
        entries = sorted(
            (n for n in os.listdir(BACKUPS_DIR) if n.startswith("pre-import-")),
            reverse=True,
        )
    except OSError:
        return
    for old_name in entries[keep:]:
        shutil.rmtree(os.path.join(BACKUPS_DIR, old_name), ignore_errors=True)


def apply_pending_import_early():
    """Dipanggil start.py SEBELUM configreader dibaca. Hanya bekerja bila ada impor yang menunggu dan
    instance ini memegang kunci satu-instance (instance lama sudah keluar). Data lama dipindahkan ke
    backups/pre-import-<waktu>; bila gagal di tengah jalan, semuanya dikembalikan."""
    if not os.path.isdir(PENDING_DIR):
        return
    from core import single_instance as single_instance
    if not single_instance.acquire():
        return                      # ada instance lain: jangan sentuh data (main() menampilkan pesannya)

    plan_path = os.path.join(PENDING_DIR, _PLAN)
    try:
        with open(plan_path, encoding="utf-8") as f:
            plan = json.load(f)
        names = sorted({rel.split("/")[0] for rel in plan["files"] if _safe_relpath(rel)})
    except (OSError, ValueError, KeyError, TypeError):
        shutil.rmtree(PENDING_DIR, ignore_errors=True)       # penyiapan yang terputus: sisa tak lengkap
        return
    if not names:
        shutil.rmtree(PENDING_DIR, ignore_errors=True)
        return

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(BACKUPS_DIR, f"pre-import-{stamp}")
    moved = []
    try:
        os.makedirs(backup, exist_ok=True)
        for name in names:
            current = os.path.join(userdata.DATA_DIR, name)
            if os.path.lexists(current):
                os.replace(current, os.path.join(backup, name))
                moved.append(name)
        for name in names:
            os.replace(os.path.join(PENDING_DIR, _STAGED, name), os.path.join(userdata.DATA_DIR, name))
        shutil.rmtree(PENDING_DIR, ignore_errors=True)
        _prune_old_backups(keep=2)
    except Exception as e:
        userdata.log(f"[ERROR] Applying the data import failed, restoring the old data: {type(e).__name__}: {e}")
        for name in names:
            dst = os.path.join(userdata.DATA_DIR, name)
            if name in moved:
                try:
                    if os.path.isdir(dst) and not os.path.islink(dst):
                        shutil.rmtree(dst)
                    elif os.path.lexists(dst):
                        os.remove(dst)
                    os.replace(os.path.join(backup, name), dst)
                except OSError as e2:
                    userdata.log(f"[ERROR] Failed to restore {name}: {type(e2).__name__}: {e2}")
        try:
            os.replace(PENDING_DIR, os.path.join(userdata.DATA_DIR, f"import_failed-{stamp}"))
        except OSError as _exc:
            userdata.log_ignored("apply_pending_import_early", _exc)
        userdata.add_notice("The imported backup could not be applied, so your previous data was kept. "
                            f"Details are in the log ({type(e).__name__}).")
        return

    userdata.add_notice(
        f"The imported backup ({plan.get('backup_created') or 'unknown date'}) was applied. "
        f"Your previous data was saved to: {backup}")
