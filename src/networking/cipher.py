"""Kriptografi jaringan: kunci rahasia UNIK per pasang peer (X25519) + enkripsi AEAD.

Alur:
  1. Tiap node punya kunci statis X25519 yang DITURUNKAN dari seed identitas Ed25519
     (HKDF), jadi tidak ada rahasia baru yang disimpan. Public key-nya (`xpk`) disiarkan di
     paket discovery yang ditandatangani Ed25519, sehingga terikat ke identitas (TOFU).
  2. Dua peer menghitung shared secret X25519 di RAM (tidak pernah ditulis ke disk), lalu
     menurunkan dua kunci terpisah lewat HKDF-SHA256:
         "ginkgo-chat-v1"  -> kunci pesan/kontrol TCP
         "ginkgo-file-v1"  -> kunci aliran file TCP
     Salt HKDF = kedua public key (diurutkan), jadi kedua sisi mendapat kunci yang sama.
  3. Isi dienkripsi ChaCha20-Poly1305 (biner murni, tanpa Base64).

Format pesan/kontrol (di dalam frame [4 byte panjang]), protokol v3:
    [12 byte nonce acak][ciphertext + 16 byte tag]
  Plaintext = [8 byte waktu pengirim (ms, big-endian)][isi JSON]
  AAD = label domain + id pengirim + id penerima, sehingga paket tidak bisa dibelokkan
  arahnya (pantulan A->B menjadi B->A) dan identitas pengirim terautentikasi secara kripto.
  Waktu di dalam plaintext membatasi replay: paket di luar +/-REPLAY_WINDOW detik ditolak,
  dan nonce hanya perlu diingat selama jendela itu (tidak bergantung ukuran cache).

Format aliran file (FILE_PORT), protokol v3:
    [16 byte salt acak]  lalu deretan frame  [4 byte panjang][ciphertext + 16 byte tag]
  Kunci aliran = HKDF(kunci file pasangan, salt, info = label + pengirim + penerima), jadi
  tiap aliran dan tiap ARAH memakai kunci sendiri. Nonce = seq (12 byte, counter) sehingga
  tabrakan nonce tidak mungkin terjadi. seq=0 untuk header JSON, 1..N untuk potongan data.
  seq juga masuk AAD dan TIDAK dikirim (penerima menghitung sendiri), jadi frame yang
  diulang/dibuang/diacak gagal verifikasi tag.

Penerima mengenali pengirim dari IP asal koneksi (IP -> peer di PeerRegistry), lalu mencoba
kunci kandidat. Hanya kunci pasangan yang benar yang bisa membuka paket.

Modul ini TIDAK mengimpor shared/services lain (hindari impor melingkar).
"""
import base64
import collections
import hashlib
import os
import threading
import time

from config import reader as configreader
from data import userdata as userdata

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey, X25519PublicKey)
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    AVAILABLE = True
except ImportError:          # the 'cryptography' package is not installed
    AVAILABLE = False

LABEL_CHAT = b"ginkgo-chat-v1"
LABEL_FILE = b"ginkgo-file-v1"                  # kunci file PASANGAN (dasar semua aliran)
LABEL_FILE_STREAM = b"ginkgo-file-stream-v2"    # subkey per aliran file
LABEL_X25519_IDENTITY = b"ginkgo-x25519-identity-v1"
LABEL_FS_CHAT = b"ginkgo-fs-chat-v4"
LABEL_FS_FILE = b"ginkgo-fs-file-v4"

FS_MAGIC = b"\x04FS\x01"
EPK_ID_LEN = 8
FS_ROTATE_INTERVAL = 3600.0
FS_GRACE_SECONDS = 120.0

KEY_LEN = 32
NONCE_LEN = 12
TAG_LEN = 16
STREAM_SALT_LEN = 16
PREFIX_LEN = STREAM_SALT_LEN                  # nama lama (file_transfer): kini panjang salt aliran
SEQ_LEN = 8
TS_LEN = 8                                    # waktu pengirim (ms) di awal plaintext pesan
MIN_SEALED_LEN = NONCE_LEN + TAG_LEN + TS_LEN + 1   # nonce + tag + waktu + minimal 1 byte isi
FS_MSG_HEADER_LEN = 4 + EPK_ID_LEN + EPK_ID_LEN
MIN_FS_SEALED_LEN = FS_MSG_HEADER_LEN + NONCE_LEN + TAG_LEN + TS_LEN + 1
FS_FILE_PREFIX_LEN = 4 + EPK_ID_LEN + EPK_ID_LEN + STREAM_SALT_LEN

# Perlindungan replay: paket hanya sah bila waktunya dalam +/-REPLAY_WINDOW detik dari jam kita.
# Nonce yang sudah dibuka diingat REPLAY_RETENTION detik (paket paling lama sah 2x jendela kalau
# jam pengirim maju), jadi cache dibatasi WAKTU, bukan jumlah; REPLAY_CACHE_MAX hanya pengaman memori.
REPLAY_WINDOW = 120.0
REPLAY_RETENTION = 2 * REPLAY_WINDOW + 5.0
REPLAY_CACHE_MAX = 65536


class SecureChannelError(RuntimeError):
    """Enkripsi/dekripsi tidak bisa dilakukan atau paket tidak lolos verifikasi."""


class NoMatchingKeyError(SecureChannelError):
    """Tidak ada kunci kandidat yang cocok untuk membuka paket."""


class UnknownEpkError(SecureChannelError):
    """Ephemeral key (epk_id) pengirim atau penerima tidak dikenal / kedaluwarsa (perlu tukar epk)."""

    def __init__(self, message: str, *, sender_unknown: bool = False):
        super().__init__(message)
        self.sender_unknown = bool(sender_unknown)


class ForwardSecrecyRequiredError(SecureChannelError):
    """Mode Forward Secrecy ketat aktif, tetapi peer belum/tidak memakai Forward Secrecy."""


class StaleMessageError(SecureChannelError):
    """Paket sah secara kripto tetapi waktunya di luar jendela (jam tidak sinkron, atau paket lama
    yang diputar ulang). `skew` = detik (positif: jam pengirim tertinggal dari jam kita)."""

    def __init__(self, peer_id: str, skew: float):
        super().__init__(f"packet time from {peer_id!r} deviates {skew:+.0f} seconds from our clock "
                         f"(limit {REPLAY_WINDOW:.0f} seconds): clocks are out of sync or the packet was replayed")
        self.peer_id = peer_id
        self.skew = skew


def decode_key32(value):
    """Raw 32 byte kalau `value` base64 kanonik dari kunci 32 byte; selain itu None."""
    if not isinstance(value, str) or len(value) != 44:
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError:
        return None
    if len(raw) != KEY_LEN or base64.b64encode(raw).decode("ascii") != value:
        return None
    return raw


def _hkdf(secret: bytes, salt, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_LEN, salt=salt, info=info).derive(secret)


# ----------------------------------------------------------------------
# Identitas X25519 milik kita (independen, plus fallback turunan seed Ed25519 untuk transisi v3)
_identity_lock = threading.Lock()
_identity = None     # (X25519PrivateKey | None, public raw 32 byte | None, public base64)
_legacy_identity = None


def _load_legacy_identity():
    """Previous Ed25519-derived X25519 identity for v3 decryption fallback during upgrades."""
    global _legacy_identity
    with _identity_lock:
        if _legacy_identity is not None:
            return _legacy_identity
        _legacy_identity = (None, None, "")
        if not AVAILABLE:
            return _legacy_identity
        stored = (getattr(configreader, "ed25519_private_key", "") or "").strip()
        try:
            seed = base64.b64decode(stored, validate=True)
            if len(seed) != KEY_LEN:
                return _legacy_identity
            private = X25519PrivateKey.from_private_bytes(_hkdf(seed, None, LABEL_X25519_IDENTITY))
            public_raw = private.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            _legacy_identity = (private, public_raw, base64.b64encode(public_raw).decode("ascii"))
        except Exception as _exc:
            userdata.log_ignored("_load_legacy_identity", _exc)
        return _legacy_identity


def _load_identity():
    global _identity
    with _identity_lock:
        if _identity is not None:
            return _identity
        _identity = (None, None, "")
        if not AVAILABLE:
            return _identity
        stored_x = (getattr(configreader, "x25519_private_key", "") or "").strip()
        try:
            if stored_x:
                raw_x = base64.b64decode(stored_x, validate=True)
                if len(raw_x) != KEY_LEN:
                    return _identity
                private = X25519PrivateKey.from_private_bytes(raw_x)
            else:
                stored = (getattr(configreader, "ed25519_private_key", "") or "").strip()
                seed = base64.b64decode(stored, validate=True)
                if len(seed) != KEY_LEN:
                    return _identity
                private = X25519PrivateKey.from_private_bytes(_hkdf(seed, None, LABEL_X25519_IDENTITY))
            public_raw = private.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            _identity = (private, public_raw, base64.b64encode(public_raw).decode("ascii"))
        except Exception as _exc:
            userdata.log_ignored("_load_identity", _exc)
        return _identity


def identity_available() -> bool:
    return _load_identity()[0] is not None


def my_x25519_public_b64() -> str:
    return _load_identity()[2]


# ----------------------------------------------------------------------
# Kunci pasangan
class PairKeys:
    """Kunci chat + kunci file untuk SATU pasang peer. Kunci file TIDAK dipakai langsung
    mengenkripsi: tiap aliran file menurunkan subkey sendiri (lihat _stream_aead)."""
    __slots__ = ("chat", "file_key")

    def __init__(self, chat_key: bytes, file_key: bytes):
        self.chat = ChaCha20Poly1305(chat_key)
        self.file_key = file_key


def epk_id_of(epk_raw: bytes) -> bytes:
    """8-byte short identifier for an ephemeral X25519 public key."""
    return hashlib.sha256(epk_raw).digest()[:EPK_ID_LEN]


class EphemeralKeyRing:
    """Thread-safe RAM-only ephemeral X25519 key ring with periodic rotation and grace period."""

    def __init__(self):
        self._lock = threading.Lock()
        self._current = None     # (priv, pub_raw, pub_b64, epk_id, created_at)
        self._previous = None    # (priv, pub_raw, pub_b64, epk_id, expires_at)
        if AVAILABLE:
            self._current = self._generate()

    @staticmethod
    def _generate():
        priv = X25519PrivateKey.generate()
        pub_raw = priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        pub_b64 = base64.b64encode(pub_raw).decode("ascii")
        return (priv, pub_raw, pub_b64, epk_id_of(pub_raw), time.monotonic())

    def _prune_locked(self, now: float):
        if self._previous is not None and now >= self._previous[4]:
            self._previous = None

    def current_entry(self):
        with self._lock:
            if self._current is None and AVAILABLE:
                self._current = self._generate()
            return self._current

    def current_public_b64(self) -> str:
        entry = self.current_entry()
        return entry[2] if entry is not None else ""

    def rotate(self, grace_seconds: float = FS_GRACE_SECONDS) -> str:
        if not AVAILABLE:
            return ""
        now = time.monotonic()
        with self._lock:
            if self._current is not None:
                priv, pub_raw, pub_b64, eid, _created = self._current
                self._previous = (priv, pub_raw, pub_b64, eid, now + grace_seconds)
            self._current = self._generate()
            return self._current[2]

    def maybe_rotate(self, interval: float = FS_ROTATE_INTERVAL, grace_seconds: float = FS_GRACE_SECONDS) -> bool:
        if not AVAILABLE:
            return False
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            if self._current is None:
                self._current = self._generate()
                return True
            if now - self._current[4] < interval:
                return False
            priv, pub_raw, pub_b64, eid, _created = self._current
            self._previous = (priv, pub_raw, pub_b64, eid, now + grace_seconds)
            self._current = self._generate()
            return True

    def get_by_id(self, epk_id: bytes):
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            if self._current is not None and self._current[3] == epk_id:
                return self._current
            if self._previous is not None and self._previous[3] == epk_id:
                return self._previous
            return None


def _derive_fs_key(
    my_eph_priv,
    peer_epk_raw: bytes,
    peer_xpk_raw: bytes,
    sender_id: str,
    receiver_id: str,
    sender_epk_raw: bytes,
    receiver_epk_raw: bytes,
    label: bytes,
) -> bytes:
    """Contextual directional HKDF key from DH(eph_A, eph_B) || DH(static_A, static_B)."""
    static_priv, static_raw, _b64 = _load_identity()
    if static_priv is None:
        raise SecureChannelError("X25519 identity is not available")
    try:
        dh_eph = my_eph_priv.exchange(X25519PublicKey.from_public_bytes(peer_epk_raw))
        dh_static = static_priv.exchange(X25519PublicKey.from_public_bytes(peer_xpk_raw))
    except ValueError as e:
        raise SecureChannelError(f"peer X25519 key is invalid: {e}") from e
    ikm = dh_eph + dh_static
    salt = (
        b"".join(sorted((sender_epk_raw, receiver_epk_raw)))
        + b"".join(sorted((static_raw, peer_xpk_raw)))
    )
    s, r = sender_id.encode("utf-8"), receiver_id.encode("utf-8")
    info = label + len(s).to_bytes(2, "big") + s + len(r).to_bytes(2, "big") + r + sender_epk_raw + receiver_epk_raw
    return _hkdf(ikm, salt, info)


def new_stream_salt() -> bytes:
    """Salt acak 16 byte untuk SATU aliran file (peluang tabrakan diabaikan: 128 bit)."""
    return os.urandom(STREAM_SALT_LEN)


def _derive_pair_keys(peer_xpk_raw: bytes) -> PairKeys:
    private, my_raw, _b64 = _load_identity()
    if private is None:
        raise SecureChannelError("X25519 identity is not available (the 'cryptography' package or the identity key is missing)")
    try:
        secret = private.exchange(X25519PublicKey.from_public_bytes(peer_xpk_raw))
    except ValueError as e:
        raise SecureChannelError(f"the peer's X25519 public key is invalid: {e}") from e
    salt = b"".join(sorted((my_raw, peer_xpk_raw)))
    return PairKeys(_hkdf(secret, salt, LABEL_CHAT), _hkdf(secret, salt, LABEL_FILE))


def _derive_legacy_pair_keys(peer_xpk_raw: bytes):
    """Derive v3 PairKeys using the legacy Ed25519-derived X25519 key if different from current."""
    cur_priv, cur_raw, _cur_b64 = _load_identity()
    legacy_priv, legacy_raw, _leg_b64 = _load_legacy_identity()
    if legacy_priv is None or legacy_raw is None or legacy_raw == cur_raw:
        return None
    try:
        secret = legacy_priv.exchange(X25519PublicKey.from_public_bytes(peer_xpk_raw))
    except ValueError:
        return None
    salt = b"".join(sorted((legacy_raw, peer_xpk_raw)))
    return PairKeys(_hkdf(secret, salt, LABEL_CHAT), _hkdf(secret, salt, LABEL_FILE))


def _aad(label: bytes, sender_id: str, receiver_id: str, seq=None) -> bytes:
    s, r = sender_id.encode("utf-8"), receiver_id.encode("utf-8")
    out = label + len(s).to_bytes(2, "big") + s + len(r).to_bytes(2, "big") + r
    if seq is not None:
        out += seq.to_bytes(SEQ_LEN, "big")
    return out


# ----------------------------------------------------------------------
# Aliran file
def _stream_key(file_key: bytes, salt: bytes, sender_id: str, receiver_id: str) -> bytes:
    """Kunci 32 byte khusus SATU aliran dan SATU arah: diturunkan dari kunci file pasangan, salt
    aliran, serta id pengirim dan penerima. Dua aliran tidak pernah berbagi kunci, jadi nonce
    berbasis counter aman dari tabrakan."""
    s, r = sender_id.encode("utf-8"), receiver_id.encode("utf-8")
    info = LABEL_FILE_STREAM + len(s).to_bytes(2, "big") + s + len(r).to_bytes(2, "big") + r
    return _hkdf(file_key, salt, info)


def _stream_aead(file_key: bytes, salt: bytes, sender_id: str, receiver_id: str):
    return ChaCha20Poly1305(_stream_key(file_key, salt, sender_id, receiver_id))


def _stream_nonce(seq: int) -> bytes:
    return b"\x00" * (NONCE_LEN - SEQ_LEN) + seq.to_bytes(SEQ_LEN, "big")


class FileSealer:
    """Sisi pengirim: kirim `prefix` (salt aliran atau header FS+salt) apa adanya, lalu `seal()` tiap frame berurutan."""

    def __init__(self, file_key: bytes, salt: bytes, sender_id: str, receiver_id: str, prefix_override: bytes = None):
        self._stream_key = _stream_key(file_key, salt, sender_id, receiver_id)
        self._aead = ChaCha20Poly1305(self._stream_key)
        self._aad_prefix = _aad(LABEL_FILE, sender_id, receiver_id)
        self.prefix = prefix_override if prefix_override is not None else salt
        self._sender, self._receiver = sender_id, receiver_id
        self._seq = 0

    def native_stream_params(self):
        """(key_32b, aad_prefix, current_seq) untuk akselerasi C++ _net_native."""
        return (self._stream_key, self._aad_prefix, self._seq)

    def advance_seq(self, new_seq: int):
        if new_seq < self._seq:
            raise ValueError("sequence number cannot move backwards")
        self._seq = int(new_seq)

    def seal(self, plaintext: bytes) -> bytes:
        """Return [4 byte panjang][ciphertext + tag], siap dikirim."""
        seq = self._seq
        ct = self._aead.encrypt(_stream_nonce(seq), plaintext,
                                _aad(LABEL_FILE, self._sender, self._receiver, seq))
        self._seq += 1
        return len(ct).to_bytes(4, "big") + ct


class FileOpener:
    """Sisi penerima: `open()` frame berurutan (seq dihitung sendiri, tidak dikirim)."""

    def __init__(self, file_key: bytes, salt: bytes, sender_id: str, receiver_id: str):
        self._stream_key = _stream_key(file_key, salt, sender_id, receiver_id)
        self._aead = ChaCha20Poly1305(self._stream_key)
        self._aad_prefix = _aad(LABEL_FILE, sender_id, receiver_id)
        self._sender, self._receiver = sender_id, receiver_id
        self._seq = 0

    def native_stream_params(self):
        """(key_32b, aad_prefix, current_seq) untuk akselerasi C++ _net_native."""
        return (self._stream_key, self._aad_prefix, self._seq)

    def advance_seq(self, new_seq: int):
        if new_seq < self._seq:
            raise ValueError("sequence number cannot move backwards")
        self._seq = int(new_seq)

    def open(self, ciphertext: bytes) -> bytes:
        """Raise SecureChannelError kalau tag tidak cocok (kunci salah / data diubah /
        frame diulang, dibuang, atau diacak). seq hanya maju kalau sukses."""
        seq = self._seq
        try:
            plain = self._aead.decrypt(_stream_nonce(seq), ciphertext,
                                       _aad(LABEL_FILE, self._sender, self._receiver, seq))
        except InvalidTag:
            raise SecureChannelError("file frame failed authentication (wrong key, altered data, or wrong order)") from None
        self._seq += 1
        return plain


class _FallbackFileOpener:
    """Tries primary FileOpener on frame 0; falls back to legacy Ed25519-derived key if needed."""

    def __init__(self, primary: FileOpener, legacy: FileOpener):
        self._primary = primary
        self._legacy = legacy
        self._chosen = None

    def native_stream_params(self):
        if self._chosen is None:
            return None
        return self._chosen.native_stream_params()

    def advance_seq(self, new_seq: int):
        if self._chosen is not None:
            self._chosen.advance_seq(new_seq)

    def open(self, ciphertext: bytes) -> bytes:
        if self._chosen is not None:
            return self._chosen.open(ciphertext)
        try:
            plain = self._primary.open(ciphertext)
            self._chosen = self._primary
            return plain
        except SecureChannelError:
            plain = self._legacy.open(ciphertext)
            self._chosen = self._legacy
            return plain


# ----------------------------------------------------------------------
class SecureChannel:
    """Jembatan antara PeerRegistry (siapa punya public key apa di IP mana) dan primitif di atas."""

    def __init__(self, my_id: str, registry, strict_fs_fn=None):
        self._my_id = my_id
        self._registry = registry
        self._strict_fs_fn = strict_fs_fn or (lambda: False)
        self.ephemeral = EphemeralKeyRing()
        self._cache = {}                              # (peer_id, xpk_b64) -> PairKeys
        self._legacy_cache = {}                       # (peer_id, xpk_b64) -> PairKeys | None
        self._cache_lock = threading.Lock()
        self._seen = collections.OrderedDict()        # (peer_id, nonce) -> waktu monotonic dibuka
        self._seen_lock = threading.Lock()

    def _peer_fs_state(self, peer_id: str):
        getter = getattr(self._registry, "get_fs_info", None)
        if getter is None:
            return (None, None, False, False)
        return getter(peer_id)

    def _requires_fs(self, peer_id: str) -> bool:
        _epk, _prev_epk, fs_bypass, _trusted = self._peer_fs_state(peer_id)
        return bool(self._strict_fs_fn()) and not bool(fs_bypass)

    @staticmethod
    def available() -> bool:
        return AVAILABLE and identity_available()

    def _keys_for(self, peer_id: str, xpk_b64: str) -> PairKeys:
        key = (peer_id, xpk_b64)
        with self._cache_lock:
            keys = self._cache.get(key)
        if keys is not None:
            return keys
        raw = decode_key32(xpk_b64)
        if raw is None:
            raise SecureChannelError(f"the X25519 public key of peer {peer_id!r} is invalid")
        keys = _derive_pair_keys(raw)
        with self._cache_lock:
            # buang kunci lama peer yang sama (peer mengganti kunci)
            for old in [k for k in self._cache if k[0] == peer_id and k != key]:
                del self._cache[old]
            return self._cache.setdefault(key, keys)

    def _legacy_keys_for(self, peer_id: str, xpk_b64: str):
        key = (peer_id, xpk_b64)
        with self._cache_lock:
            if key in self._legacy_cache:
                return self._legacy_cache[key]
        raw = decode_key32(xpk_b64)
        keys = _derive_legacy_pair_keys(raw) if raw is not None else None
        with self._cache_lock:
            for old in [k for k in self._legacy_cache if k[0] == peer_id and k != key]:
                del self._legacy_cache[old]
            return self._legacy_cache.setdefault(key, keys)

    def _candidates(self, ip: str) -> list:
        """[(peer_id, xpk_b64)] untuk IP ini; yang online/terbaru lebih dulu."""
        if not AVAILABLE:
            raise SecureChannelError("the 'cryptography' package is not installed")
        candidates = self._registry.keyed_peers_by_ip(ip)
        if not candidates:
            raise NoMatchingKeyError(f"no peer with a verified key at {ip} "
                                     "(not seen through discovery yet, or an old-version peer)")
        return candidates

    # ---- pesan / kontrol --------------------------------------------------
    @staticmethod
    def _envelope(plaintext: bytes) -> bytes:
        """[8 byte waktu ms][isi]. Waktu ikut terenkripsi dan terautentikasi."""
        return int(time.time() * 1000).to_bytes(TS_LEN, "big") + plaintext

    def _seal_for_candidate(self, peer_id: str, xpk_b64: str, plaintext: bytes) -> bytes:
        epk_b64, _prev_epk, fs_bypass, _trusted = self._peer_fs_state(peer_id)
        if epk_b64 and not fs_bypass:
            peer_epk_raw = decode_key32(epk_b64)
            peer_xpk_raw = decode_key32(xpk_b64)
            local = self.ephemeral.current_entry()
            if peer_epk_raw is not None and peer_xpk_raw is not None and local is not None:
                my_priv, my_epk_raw, _b64, my_epk_id, _ts = local
                peer_epk_id = epk_id_of(peer_epk_raw)
                fs_key = _derive_fs_key(
                    my_priv, peer_epk_raw, peer_xpk_raw,
                    self._my_id, peer_id, my_epk_raw, peer_epk_raw, LABEL_FS_CHAT,
                )
                nonce = os.urandom(NONCE_LEN)
                aad = _aad(LABEL_FS_CHAT, self._my_id, peer_id) + my_epk_id + peer_epk_id
                ct = ChaCha20Poly1305(fs_key).encrypt(nonce, self._envelope(plaintext), aad)
                return FS_MAGIC + my_epk_id + peer_epk_id + nonce + ct
        if self._requires_fs(peer_id):
            raise ForwardSecrecyRequiredError(f"peer {peer_id!r} has no Forward Secrecy ephemeral key")
        keys = self._keys_for(peer_id, xpk_b64)
        nonce = os.urandom(NONCE_LEN)
        return nonce + keys.chat.encrypt(nonce, self._envelope(plaintext),
                                         _aad(LABEL_CHAT, self._my_id, peer_id))

    def seal_for_ip(self, ip: str, plaintext: bytes) -> bytes:
        """Return encrypted packet for peer at `ip`."""
        peer_id, xpk = self._candidates(ip)[0]
        return self._seal_for_candidate(peer_id, xpk, plaintext)

    def _candidate_for_peer(self, peer_id: str, ip: str):
        """(peer_id, xpk_b64) untuk peer yang DIMAKSUD, hanya kalau ia masih sah di `ip`
        (tidak diblokir, punya xpk, IP-nya belum 'expired' karena dipakai peer lain)."""
        for pid, xpk in self._candidates(ip):
            if pid == peer_id:
                return pid, xpk
        raise SecureChannelError(f"peer {peer_id!r} is not (or no longer) verified at {ip}: "
                                 "its IP may now be used by another peer")

    def seal_for_peer(self, peer_id: str, ip: str, plaintext: bytes) -> bytes:
        """Seperti seal_for_ip, tetapi kuncinya HARUS milik `peer_id`; kalau tidak, SecureChannelError."""
        pid, xpk = self._candidate_for_peer(peer_id, ip)
        return self._seal_for_candidate(pid, xpk, plaintext)

    def _remember_nonce(self, key) -> bool:
        """Catat nonce yang baru dibuka. False kalau sudah pernah (replay). Entri dibuang menurut
        WAKTU (REPLAY_RETENTION), bukan menurut jumlah, jadi paket kontrol yang ramai (ping, ack,
        group_check) tidak lagi mengusir nonce pesan sebelum waktunya."""
        now = time.monotonic()
        with self._seen_lock:
            while self._seen:
                oldest_key, seen_at = next(iter(self._seen.items()))
                if now - seen_at <= REPLAY_RETENTION and len(self._seen) <= REPLAY_CACHE_MAX:
                    break
                del self._seen[oldest_key]
            if key in self._seen:
                return False
            self._seen[key] = now
            return True

    def open_from_ip(self, ip: str, blob: bytes):
        """Return (peer_id, plaintext). Raise SecureChannelError kalau tidak ada kunci yang cocok,
        paket ini ulangan paket yang pernah dibuka, atau StaleMessageError kalau waktunya di luar
        jendela."""
        if len(blob) < MIN_SEALED_LEN:
            raise SecureChannelError("encrypted packet is too short")
        return self._open_with(self._candidates(ip), blob)

    def open_from_any(self, blob: bytes):
        """Seperti open_from_ip, tetapi mencoba kunci SEMUA peer yang dikenal (dipakai saat roaming
        diizinkan dan IP pengirim berubah). Identitas pengirim tetap dibuktikan oleh kunci yang cocok."""
        if len(blob) < MIN_SEALED_LEN:
            raise SecureChannelError("encrypted packet is too short")
        if not AVAILABLE:
            raise SecureChannelError("the 'cryptography' package is not installed")
        return self._open_with(self._registry.all_keyed_peers(), blob)

    def _open_fs_with(self, candidates: list, blob: bytes):
        if len(blob) < MIN_FS_SEALED_LEN:
            raise SecureChannelError("encrypted FS packet is too short")
        sender_epk_id = blob[4:12]
        recipient_epk_id = blob[12:20]
        nonce = blob[20:32]
        ct = blob[32:]
        local = self.ephemeral.get_by_id(recipient_epk_id)
        if local is None:
            raise UnknownEpkError("recipient ephemeral key is unknown or expired")
        my_priv, my_epk_raw, _b64, _my_eid, _ts = local
        aad_suffix = sender_epk_id + recipient_epk_id

        for peer_id, xpk_b64 in candidates:
            peer_xpk_raw = decode_key32(xpk_b64)
            if peer_xpk_raw is None:
                continue
            epk_b64, prev_epk_b64, _fs_bypass, _trusted = self._peer_fs_state(peer_id)
            for cand_epk_b64 in (epk_b64, prev_epk_b64):
                if not cand_epk_b64:
                    continue
                peer_epk_raw = decode_key32(cand_epk_b64)
                if peer_epk_raw is None or epk_id_of(peer_epk_raw) != sender_epk_id:
                    continue
                try:
                    fs_key = _derive_fs_key(
                        my_priv, peer_epk_raw, peer_xpk_raw,
                        peer_id, self._my_id, peer_epk_raw, my_epk_raw, LABEL_FS_CHAT,
                    )
                    envelope = ChaCha20Poly1305(fs_key).decrypt(
                        nonce, ct, _aad(LABEL_FS_CHAT, peer_id, self._my_id) + aad_suffix)
                except (InvalidTag, SecureChannelError):
                    continue
                if len(envelope) <= TS_LEN:
                    raise SecureChannelError("packet envelope is too short")
                sent_ms = int.from_bytes(envelope[:TS_LEN], "big")
                skew = time.time() - sent_ms / 1000.0
                if abs(skew) > REPLAY_WINDOW:
                    raise StaleMessageError(peer_id, skew)
                if not self._remember_nonce((peer_id, nonce)):
                    raise SecureChannelError("the same packet was received twice (replay), dropped")
                return peer_id, envelope[TS_LEN:]

        if candidates:
            raise UnknownEpkError("sender ephemeral key is unknown or mismatched", sender_unknown=True)
        raise NoMatchingKeyError("decryption failed (not from this peer, different key, or altered data)")

    def _open_with(self, candidates: list, blob: bytes):
        if blob[:4] == FS_MAGIC:
            return self._open_fs_with(candidates, blob)
        nonce, ct = blob[:NONCE_LEN], blob[NONCE_LEN:]
        for peer_id, xpk in candidates:
            envelope = None
            try:
                envelope = self._keys_for(peer_id, xpk).chat.decrypt(
                    nonce, ct, _aad(LABEL_CHAT, peer_id, self._my_id))
            except (InvalidTag, SecureChannelError):
                legacy = None
                try:
                    legacy = self._legacy_keys_for(peer_id, xpk)
                except SecureChannelError:
                    legacy = None
                if legacy is not None:
                    try:
                        envelope = legacy.chat.decrypt(
                            nonce, ct, _aad(LABEL_CHAT, peer_id, self._my_id))
                    except InvalidTag:
                        envelope = None
                if envelope is None:
                    continue
            if self._requires_fs(peer_id):
                raise ForwardSecrecyRequiredError(f"peer {peer_id!r} sent a non-FS packet while Forward Secrecy is required")
            if len(envelope) <= TS_LEN:
                raise SecureChannelError("packet envelope is too short")
            sent_ms = int.from_bytes(envelope[:TS_LEN], "big")
            skew = time.time() - sent_ms / 1000.0
            if abs(skew) > REPLAY_WINDOW:
                raise StaleMessageError(peer_id, skew)
            if not self._remember_nonce((peer_id, nonce)):
                raise SecureChannelError("the same packet was received twice (replay), dropped")
            return peer_id, envelope[TS_LEN:]
        raise NoMatchingKeyError("decryption failed (not from this peer, different key, or altered data)")

    # ---- aliran file ------------------------------------------------------
    def _file_sealer_for_candidate(self, peer_id: str, xpk_b64: str) -> FileSealer:
        salt = new_stream_salt()
        epk_b64, _prev_epk, fs_bypass, _trusted = self._peer_fs_state(peer_id)
        if epk_b64 and not fs_bypass:
            peer_epk_raw = decode_key32(epk_b64)
            peer_xpk_raw = decode_key32(xpk_b64)
            local = self.ephemeral.current_entry()
            if peer_epk_raw is not None and peer_xpk_raw is not None and local is not None:
                my_priv, my_epk_raw, _b64, my_epk_id, _ts = local
                peer_epk_id = epk_id_of(peer_epk_raw)
                fs_file_key = _derive_fs_key(
                    my_priv, peer_epk_raw, peer_xpk_raw,
                    self._my_id, peer_id, my_epk_raw, peer_epk_raw, LABEL_FS_FILE,
                )
                prefix = FS_MAGIC + my_epk_id + peer_epk_id + salt
                return FileSealer(fs_file_key, salt, self._my_id, peer_id, prefix_override=prefix)
        if self._requires_fs(peer_id):
            raise ForwardSecrecyRequiredError(f"peer {peer_id!r} has no Forward Secrecy ephemeral key")
        keys = self._keys_for(peer_id, xpk_b64)
        return FileSealer(keys.file_key, salt, self._my_id, peer_id)

    def file_sealer_for_ip(self, ip: str) -> FileSealer:
        peer_id, xpk = self._candidates(ip)[0]
        return self._file_sealer_for_candidate(peer_id, xpk)

    def file_sealer_for_peer(self, peer_id: str, ip: str) -> FileSealer:
        pid, xpk = self._candidate_for_peer(peer_id, ip)
        return self._file_sealer_for_candidate(pid, xpk)

    def file_openers_for_ip(self, ip: str, prefix: bytes) -> list:
        """[(peer_id, FileOpener)] untuk tiap kandidat pengirim di `ip`.
        `prefix` = 16 byte salt (v3) atau 36 byte FS header+salt (v4)."""
        if len(prefix) == FS_FILE_PREFIX_LEN and prefix[:4] == FS_MAGIC:
            sender_epk_id = prefix[4:12]
            recipient_epk_id = prefix[12:20]
            salt = prefix[20:36]
            local = self.ephemeral.get_by_id(recipient_epk_id)
            if local is None:
                raise UnknownEpkError("recipient file ephemeral key is unknown or expired")
            my_priv, my_epk_raw, _b64, _my_eid, _ts = local
            openers = []
            candidates = self._candidates(ip)
            for peer_id, xpk_b64 in candidates:
                peer_xpk_raw = decode_key32(xpk_b64)
                if peer_xpk_raw is None:
                    continue
                epk_b64, prev_epk_b64, _fs_bypass, _trusted = self._peer_fs_state(peer_id)
                for cand_epk_b64 in (epk_b64, prev_epk_b64):
                    if not cand_epk_b64:
                        continue
                    peer_epk_raw = decode_key32(cand_epk_b64)
                    if peer_epk_raw is None or epk_id_of(peer_epk_raw) != sender_epk_id:
                        continue
                    try:
                        fs_file_key = _derive_fs_key(
                            my_priv, peer_epk_raw, peer_xpk_raw,
                            peer_id, self._my_id, peer_epk_raw, my_epk_raw, LABEL_FS_FILE,
                        )
                    except SecureChannelError:
                        continue
                    openers.append((peer_id, FileOpener(fs_file_key, salt, peer_id, self._my_id)))
                    break
            if not openers and candidates:
                raise UnknownEpkError("sender file ephemeral key is unknown or mismatched", sender_unknown=True)
            return openers
        if len(prefix) != STREAM_SALT_LEN:
            raise SecureChannelError("file stream salt is invalid")
        candidates = self._candidates(ip)
        openers = []
        blocked_fs = False
        for peer_id, xpk in candidates:
            if self._requires_fs(peer_id):
                blocked_fs = True
                continue
            try:
                primary = FileOpener(self._keys_for(peer_id, xpk).file_key, prefix, peer_id, self._my_id)
            except SecureChannelError:
                continue
            try:
                legacy = self._legacy_keys_for(peer_id, xpk)
            except SecureChannelError:
                legacy = None
            if legacy is not None:
                opener = _FallbackFileOpener(primary, FileOpener(legacy.file_key, prefix, peer_id, self._my_id))
            else:
                opener = primary
            openers.append((peer_id, opener))
        if not openers and blocked_fs:
            raise ForwardSecrecyRequiredError("non-FS file transfer rejected while Forward Secrecy is required")
        return openers
