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

from data import userdata, profile_settings
from pathlib import Path

FORMAT_VERSION = 1
APP_NAME = "GinkgoApp"
MAGIC = b"GINKGOBK"
EXT_ENCRYPTED = ".ginkgobak"
EXT_PLAIN = ".zip"

KDF_SCRYPT = 1
SCRYPT_LOG2N, SCRYPT_R, SCRYPT_P = 17, 8, 1
CHUNK_LOG2 = 20
TAG_LEN = 16
SALT_LEN = 16
HEADER_LEN = len(MAGIC) + 6 + SALT_LEN
SPOOL_MAX = 64 * 1024 * 1024

MAX_KDF_MEMORY = 1 << 30
MAX_FILES = 200_000
MAX_FILE_BYTES = 1 << 30
MAX_TOTAL_BYTES = 8 << 30
MAX_MANIFEST_BYTES = 32 * 1024 * 1024

ROOT_FILES = ("config.conf", "theme.json", "secrets.dat", "peers.json", "peer_prefs.json")
ROOT_DIRS = ("history", "profile", "peer_photos", "clipboard", "voicenotes", "themes")
_TOKEN_PREFIX = b"gAAAA"

PENDING_DIR = os.path.join(userdata.DATA_DIR, "import_pending")
_STAGED = "staged"
_PLAN = "plan.json"
BACKUPS_DIR = os.path.join(userdata.DATA_DIR, "backups")


_MUST_ENCRYPT_ROOT = frozenset({"secrets.dat", "peers.json", "fixed_groups.json", "peer_prefs.json"})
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


_MUST_ENCRYPT_PREFIXES = ("history/", "voicenotes/", "clipboard/", "profile/", "peer_photos/", "default_avatars/")


def _must_encrypt_rel(rel: str) -> bool:
    return rel in _MUST_ENCRYPT_ROOT or rel.startswith(_MUST_ENCRYPT_PREFIXES)


def _sanitize_imported_config(text: str, data_dir: str, *, encrypted_backup: bool) -> str:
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
    pass


class WrongPasswordError(DataTransferError):
    pass


def _derive_key(password: str, salt: bytes, log2n: int, r: int, p: int) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    pw = unicodedata.normalize("NFC", password).encode("utf-8")
    return Scrypt(salt=salt, length=32, n=1 << log2n, r=r, p=p).derive(pw)


def _make_header(salt: bytes) -> bytes:
    return MAGIC + struct.pack("BBBBBB", FORMAT_VERSION, KDF_SCRYPT, SCRYPT_LOG2N, SCRYPT_R,
                               SCRYPT_P, CHUNK_LOG2) + salt


def _parse_header(header: bytes):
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


def detect_format(path: str) -> str:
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


def _safe_relpath(rel):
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
    if os.path.islink(path):
        return True
    try:
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
        return bool(attrs & 0x0400)
    except OSError:
        return True


def _profile_root(name):
    return userdata.ROAMING_DIR if name in {"config.conf", "theme.json", "themes"} else userdata.DATA_DIR


def _collect_files():
    items = []
    for name in ROOT_FILES:
        full = os.path.join(_profile_root(name), name)
        if os.path.isfile(full) and not _is_reparse_or_link(full):
            items.append((name, full))
    for folder in ROOT_DIRS:
        root = _profile_root(folder)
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


def _domain_for_rel(rel: str) -> str:
    if rel == "secrets.dat":
        return "identity"
    if rel in ("peers.json", "fixed_groups.json", "peer_prefs.json", "window_state.json", "transfers/resume_state.json"):
        return "state"
    if rel.startswith("history/"):
        return "history"
    if rel.startswith(("voicenotes/", "clipboard/", "profile/", "peer_photos/", "default_avatars/", "thumbs/")):
        return "media"
    return "unified"


def _read_for_export(path: str, rel: str = ""):
    if path == userdata.CONFIG_FILE:
        merged = profile_settings.read(path, userdata.DEVICE_FILE)
        return False, profile_settings.dump(merged).encode("utf-8")
    with open(path, "rb") as f:
        raw = f.read()
    if raw.lstrip().startswith(_TOKEN_PREFIX):
        from core import vault as vault
        data, _legacy = vault.decode_stored(raw, domain=_domain_for_rel(rel))
        return True, data
    return False, raw


def export_data(dest_path: str, password: str = "") -> dict:
    password = password or ""
    if not password:
        raise DataTransferError(
            "A password is required to export data so your chats and identity key stay encrypted."
        )
    encrypted = True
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
                        was_encrypted, data = _read_for_export(full, rel)
                    except Exception as e:
                        skipped.append((rel, f"{type(e).__name__}"))
                        continue
                    zf.writestr(f"data/{rel}", data)
                    entries.append({"path": rel, "enc": was_encrypted, "size": len(data),
                                    "sha256": hashlib.sha256(data).hexdigest()})
                    total += len(data)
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


class Archive:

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

    def stage(self) -> dict:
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
                dom = _domain_for_rel(rel)
                userdata.atomic_write_bytes(target, vault.encrypt(data, domain=dom) if encrypt_file else data)
                written.append(rel)
            plan = {"created": time.strftime("%Y-%m-%d %H:%M:%S"), "files": written,
                    "backup_created": self.info["created"], "source_dir": old_dir}
            userdata.atomic_write_text(os.path.join(PENDING_DIR, _PLAN), json.dumps(plan, indent=1))
        except BaseException:
            shutil.rmtree(PENDING_DIR, ignore_errors=True)
            raise
        return {"files": len(written), "bytes": self.info["bytes"]}


def pending_import_info():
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
    if not os.path.isdir(PENDING_DIR):
        return
    from core import single_instance as single_instance
    if not single_instance.acquire():
        return

    plan_path = os.path.join(PENDING_DIR, _PLAN)
    try:
        with open(plan_path, encoding="utf-8") as f:
            plan = json.load(f)
        names = sorted({rel.split("/")[0] for rel in plan["files"] if _safe_relpath(rel)})
    except (OSError, ValueError, KeyError, TypeError):
        shutil.rmtree(PENDING_DIR, ignore_errors=True)
        return
    if not names:
        shutil.rmtree(PENDING_DIR, ignore_errors=True)
        return

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(BACKUPS_DIR, f"pre-import-{stamp}")
    moved, installed = [], []
    stage = Path(PENDING_DIR, _STAGED)
    try:
        if "config.conf" in names:
            full = (stage / "config.conf").read_text(encoding="utf-8-sig")
            parsed = profile_settings.parse(full)
            portable, device = profile_settings.split(parsed)
            userdata.atomic_write_text(str(stage / "device.conf"), device)
            userdata.atomic_write_text(str(stage / "config.conf"), portable)
            names.append("device.conf")
        for name in names:
            item = stage / name
            if _is_reparse_or_link(str(item)):
                raise DataTransferError("Invalid staged item.")
            if name in {"theme.json", "themes"}:
                for theme in ([item] if item.is_file() else item.rglob("*")):
                    if _is_reparse_or_link(str(theme)) or (theme.is_file() and (
                            theme.suffix.lower() != ".json" or not profile_settings.portable_theme(theme))):
                        raise DataTransferError("Invalid portable theme.")
        os.makedirs(backup, exist_ok=False)
        for name in names:
            current = os.path.join(_profile_root(name), name)
            if os.path.lexists(current):
                shutil.move(current, os.path.join(backup, name))
                moved.append(name)
        for name in names:
            installed.append(name)
            shutil.move(str(stage / name), os.path.join(_profile_root(name), name))
        shutil.rmtree(PENDING_DIR, ignore_errors=True)
        _prune_old_backups(keep=2)
    except Exception as e:
        userdata.log(f"[ERROR] Applying the data import failed, restoring the old data: {type(e).__name__}: {e}")
        for name in set(moved + installed):
            dst = os.path.join(_profile_root(name), name)
            try:
                if name in installed and os.path.lexists(dst):
                    if os.path.isdir(dst) and not os.path.islink(dst):
                        shutil.rmtree(dst)
                    else:
                        os.remove(dst)
                if name in moved:
                    shutil.move(os.path.join(backup, name), dst)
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
