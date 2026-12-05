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

KEY_LEN = 32
NONCE_LEN = 12
TAG_LEN = 16
STREAM_SALT_LEN = 16
PREFIX_LEN = STREAM_SALT_LEN                  # nama lama (file_transfer): kini panjang salt aliran
SEQ_LEN = 8
TS_LEN = 8                                    # waktu pengirim (ms) di awal plaintext pesan
MIN_SEALED_LEN = NONCE_LEN + TAG_LEN + TS_LEN + 1   # nonce + tag + waktu + minimal 1 byte isi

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
# Identitas X25519 milik kita (turunan seed Ed25519)
_identity_lock = threading.Lock()
_identity = None     # (X25519PrivateKey | None, public raw 32 byte | None, public base64)


def _load_identity():
    global _identity
    with _identity_lock:
        if _identity is not None:
            return _identity
        _identity = (None, None, "")
        if not AVAILABLE:
            return _identity
        stored = (getattr(configreader, "ed25519_private_key", "") or "").strip()
        try:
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


def _aad(label: bytes, sender_id: str, receiver_id: str, seq=None) -> bytes:
    s, r = sender_id.encode("utf-8"), receiver_id.encode("utf-8")
    out = label + len(s).to_bytes(2, "big") + s + len(r).to_bytes(2, "big") + r
    if seq is not None:
        out += seq.to_bytes(SEQ_LEN, "big")
    return out


# ----------------------------------------------------------------------
# Aliran file
def _stream_aead(file_key: bytes, salt: bytes, sender_id: str, receiver_id: str):
    """AEAD khusus SATU aliran dan SATU arah: kunci diturunkan dari kunci file pasangan, salt
    aliran, serta id pengirim dan penerima. Dua aliran tidak pernah berbagi kunci, jadi nonce
    berbasis counter aman dari tabrakan."""
    s, r = sender_id.encode("utf-8"), receiver_id.encode("utf-8")
    info = LABEL_FILE_STREAM + len(s).to_bytes(2, "big") + s + len(r).to_bytes(2, "big") + r
    return ChaCha20Poly1305(_hkdf(file_key, salt, info))


def _stream_nonce(seq: int) -> bytes:
    return b"\x00" * (NONCE_LEN - SEQ_LEN) + seq.to_bytes(SEQ_LEN, "big")


class FileSealer:
    """Sisi pengirim: kirim `prefix` (salt aliran) apa adanya, lalu `seal()` tiap frame berurutan."""

    def __init__(self, file_key: bytes, salt: bytes, sender_id: str, receiver_id: str):
        self._aead = _stream_aead(file_key, salt, sender_id, receiver_id)
        self.prefix = salt
        self._sender, self._receiver = sender_id, receiver_id
        self._seq = 0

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
        self._aead = _stream_aead(file_key, salt, sender_id, receiver_id)
        self._sender, self._receiver = sender_id, receiver_id
        self._seq = 0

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


# ----------------------------------------------------------------------
class SecureChannel:
    """Jembatan antara PeerRegistry (siapa punya public key apa di IP mana) dan primitif di atas."""

    def __init__(self, my_id: str, registry):
        self._my_id = my_id
        self._registry = registry
        self._cache = {}                              # (peer_id, xpk_b64) -> PairKeys
        self._cache_lock = threading.Lock()
        self._seen = collections.OrderedDict()        # (peer_id, nonce) -> waktu monotonic dibuka
        self._seen_lock = threading.Lock()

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

    def seal_for_ip(self, ip: str, plaintext: bytes) -> bytes:
        """Return nonce || ciphertext || tag untuk peer di `ip`. Memilih kandidat pertama di IP itu;
        untuk tujuan yang sudah diketahui identitasnya pakai seal_for_peer."""
        peer_id, xpk = self._candidates(ip)[0]
        keys = self._keys_for(peer_id, xpk)
        nonce = os.urandom(NONCE_LEN)
        return nonce + keys.chat.encrypt(nonce, self._envelope(plaintext),
                                         _aad(LABEL_CHAT, self._my_id, peer_id))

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
        keys = self._keys_for(pid, xpk)
        nonce = os.urandom(NONCE_LEN)
        return nonce + keys.chat.encrypt(nonce, self._envelope(plaintext),
                                         _aad(LABEL_CHAT, self._my_id, pid))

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

    def _open_with(self, candidates: list, blob: bytes):
        nonce, ct = blob[:NONCE_LEN], blob[NONCE_LEN:]
        for peer_id, xpk in candidates:
            try:
                envelope = self._keys_for(peer_id, xpk).chat.decrypt(
                    nonce, ct, _aad(LABEL_CHAT, peer_id, self._my_id))
            except InvalidTag:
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
        raise NoMatchingKeyError("decryption failed (not from this peer, different key, or altered data)")

    # ---- aliran file ------------------------------------------------------
    def file_sealer_for_ip(self, ip: str) -> FileSealer:
        peer_id, xpk = self._candidates(ip)[0]
        keys = self._keys_for(peer_id, xpk)
        return FileSealer(keys.file_key, new_stream_salt(), self._my_id, peer_id)

    def file_sealer_for_peer(self, peer_id: str, ip: str) -> FileSealer:
        pid, xpk = self._candidate_for_peer(peer_id, ip)
        keys = self._keys_for(pid, xpk)
        return FileSealer(keys.file_key, new_stream_salt(), self._my_id, pid)

    def file_openers_for_ip(self, ip: str, salt: bytes) -> list:
        """[(peer_id, FileOpener)] untuk tiap kandidat pengirim di `ip`. `salt` = 16 byte pertama aliran."""
        if len(salt) != STREAM_SALT_LEN:
            raise SecureChannelError("file stream salt is invalid")
        return [(peer_id, FileOpener(self._keys_for(peer_id, xpk).file_key, salt, peer_id, self._my_id))
                for peer_id, xpk in self._candidates(ip)]
