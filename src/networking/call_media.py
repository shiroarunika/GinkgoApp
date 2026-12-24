"""Media telepon suara: enkripsi per paket UDP, anti-replay, pengukur kualitas jaringan, jitter buffer.

Modul ini murni logika (tanpa soket dan tanpa Qt) supaya mudah diuji. Soket dan alur panggilan ada di
calls.py.

Kunci
  Tiap panggilan memakai pasangan kunci X25519 SEMENTARA (dibuat saat panggilan dimulai, dibuang saat
  selesai), jadi rekaman lalu lintas lama tidak bisa dibuka walau kunci identitas bocor belakangan
  (forward secrecy). Kunci sementara dipertukarkan lewat saluran pesan yang sudah terautentikasi
  (ChaCha20-Poly1305 dengan kunci pasangan), jadi tidak perlu tanda tangan tambahan.
  Dari shared secret diturunkan DUA kunci terpisah lewat HKDF-SHA256, satu per arah:
      info = "ginkgo-call-v1" | arah | id penelepon | id penerima,  salt = call_id
  Paket yang dipantulkan ke pengirimnya (arah salah) tidak bisa dibuka.

Format datagram UDP
  [1 byte jenis][4 byte call tag][8 byte nomor urut]   <- 13 byte header, tidak dienkripsi tapi menjadi AAD
  [ciphertext + 16 byte tag ChaCha20-Poly1305]
  Nonce (12 byte) = [3 byte nol][1 byte arah][8 byte nomor urut]. Nomor urut naik satu per paket dan
  tidak pernah dipakai dua kali pada kunci yang sama, jadi nonce tidak pernah berulang.
  Berbeda dari aliran file, nomor urut ikut dikirim karena UDP bisa hilang atau tertukar urutan.
"""
import os
import struct
import threading

from .sanitize import VOICE_SAMPLE_RATE

try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import serialization
    AVAILABLE = True
except ImportError:                       # paket 'cryptography' tidak terpasang
    AVAILABLE = False

from . import _net_native

NATIVE_AVAILABLE = True

LABEL_CALL = b"ginkgo-call-v1"
LABEL_CALL_SCREEN = b"ginkgo-call-screen-v1"

# --- Screen Share ---
SCREEN_KIND_H264 = 1
SCREEN_KIND_JPEG = 2
SCREEN_KIND_AUDIO = 3
SCREEN_FLAG_KEYFRAME = 1
SCREEN_FLAG_AUDIO_MONO_24K = 2
SCREEN_HEADER_LEN = 18       # >BBHH4sQ: kind, flags, width, height, call_tag, seq
SCREEN_MAX_FRAME = 2 * 1024 * 1024

# --- Audio ---
FRAME_MS = 20
FRAME_BYTES = VOICE_SAMPLE_RATE * 2 * FRAME_MS // 1000     # 16 kHz, 16 bit, mono -> 640 byte per 20 ms
SILENCE = bytes(FRAME_BYTES)

# --- Paket ---
KIND_PROBE = 1
KIND_AUDIO = 2
HEADER_LEN = 13
TAG_LEN = 16
MAX_PAYLOAD = 1200                          # jauh di bawah MTU Ethernet: tidak pernah terpecah
CALL_TAG_LEN = 4
REPLAY_WINDOW = 128

# --- Tes jaringan sebelum panggilan tersambung ---
PROBE_COUNT = 50                            # 50 paket x 20 ms = 1 detik
PROBE_INTERVAL = FRAME_MS / 1000.0
MAX_LOSS = 0.05                             # lebih dari 5% paket hilang: gagal
MAX_JITTER_MS = 30.0                        # rata-rata penyimpangan jarak antar paket lebih dari ini: gagal


class CallPacketError(Exception):
    """Datagram tidak boleh diproses."""


class MalformedPacket(CallPacketError):
    pass


class ForeignCall(CallPacketError):
    """Call tag bukan milik panggilan ini (paket nyasar atau sisa panggilan lama)."""


class AuthFailed(CallPacketError):
    """Call tag cocok tetapi tag autentikasi salah: paket dipalsukan, rusak, atau kuncinya berbeda."""


class ReplayedPacket(CallPacketError):
    pass


def ephemeral_keypair():
    """(kunci privat, kunci publik 32 byte) X25519 baru untuk satu panggilan."""
    private = X25519PrivateKey.generate()
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return private, public


def _hkdf(secret: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(secret)


class ReplayWindow:
    """Jendela geser nomor urut terbaru: menolak duplikat dan paket yang terlalu lama."""

    def __init__(self, size: int = REPLAY_WINDOW):
        self._size = size
        self._highest = -1
        self._seen = 0                       # bit i = nomor (highest - i) sudah diterima

    def accept(self, seq: int) -> bool:
        """True kalau `seq` baru (dan mencatatnya); False kalau duplikat atau di luar jendela."""
        if seq > self._highest:
            shift = seq - self._highest
            if self._highest < 0 or shift >= self._size:
                self._seen = 1
            else:
                self._seen = ((self._seen << shift) | 1) & ((1 << self._size) - 1)
            self._highest = seq
            return True
        offset = self._highest - seq
        if offset >= self._size:
            return False
        bit = 1 << offset
        if self._seen & bit:
            return False
        self._seen |= bit
        return True


class CallCipher:
    """Enkripsi dan dekripsi paket satu panggilan (C++17 _net_native)."""

    def __init__(self, send_key: bytes, recv_key: bytes, send_dir: int, recv_dir: int, call_tag: bytes):
        self.call_tag = call_tag
        self._native = _net_native.call_cipher_new(send_key, recv_key, int(send_dir), int(recv_dir), call_tag)

    def seal(self, kind: int, payload: bytes) -> bytes:
        return _net_native.call_cipher_seal(self._native, kind, payload)

    def open(self, datagram: bytes):
        """-> (jenis, nomor urut, payload). Raise CallPacketError (subkelas) kalau paket ditolak."""
        status, kind, seq, payload = _net_native.call_cipher_open(self._native, datagram)
        if status == _net_native.STATUS_OK:
            return kind, seq, payload
        if status == _net_native.STATUS_FOREIGN:
            raise ForeignCall("call tag does not match")
        if status == _net_native.STATUS_AUTH_FAILED:
            raise AuthFailed("authentication failed")
        if status == _net_native.STATUS_REPLAYED:
            raise ReplayedPacket("duplicate or too old")
        raise MalformedPacket("datagram is malformed")


def call_tag_of(call_id: str) -> bytes:
    return bytes.fromhex(call_id)[:CALL_TAG_LEN]


def exchange_secret(private, peer_public: bytes) -> bytes:
    """Shared secret X25519 mentah. ValueError kalau kunci publik lawan tidak sah."""
    try:
        return private.exchange(X25519PublicKey.from_public_bytes(peer_public))
    except Exception as e:                      # noqa: BLE001 - panjang/titik tidak sah
        raise ValueError(f"the peer's call key is invalid: {e}") from e


def derive_cipher(private, peer_public: bytes, call_id: str, caller_id: str, callee_id: str,
                  i_am_caller: bool) -> CallCipher:
    """Kunci per arah dari shared secret X25519. ValueError kalau kunci publik lawan tidak sah."""
    secret = exchange_secret(private, peer_public)
    salt = bytes.fromhex(call_id)
    ids = b"|" + caller_id.encode("utf-8") + b"|" + callee_id.encode("utf-8")
    to_callee = _hkdf(secret, salt, LABEL_CALL + b"|caller->callee" + ids)
    to_caller = _hkdf(secret, salt, LABEL_CALL + b"|callee->caller" + ids)
    if i_am_caller:
        return CallCipher(to_callee, to_caller, 0, 1, call_tag_of(call_id))
    return CallCipher(to_caller, to_callee, 1, 0, call_tag_of(call_id))


class ScreenCipher:
    """Enkripsi/dekripsi satu stream screen-share TCP (C++17 _net_native)."""

    def __init__(self, key: bytes, direction: int, call_tag: bytes):
        self.call_tag = call_tag
        self._native = _net_native.screen_cipher_new(key, int(direction), call_tag)

    def seal_frame(self, kind: int, flags: int, width: int, height: int, payload: bytes) -> bytes:
        """-> [4 byte total_len][18 byte header AAD][ciphertext + 16 byte tag]."""
        return _net_native.screen_cipher_seal_frame(
            self._native, kind, flags & 0xFF, int(width), int(height), payload,
        )

    def open_frame(self, body: bytes):
        """-> (kind, flags, width, height, seq, payload). Raise CallPacketError jika tidak sah."""
        status, kind, flags, width, height, seq, payload = _net_native.screen_cipher_open_frame(
            self._native, body,
        )
        if status == _net_native.STATUS_OK:
            return kind, flags, width, height, seq, payload
        if status == _net_native.STATUS_FOREIGN:
            raise ForeignCall("screen call tag does not match")
        if status == _net_native.STATUS_REPLAYED:
            raise ReplayedPacket("out-of-order or replayed screen frame")
        if status == _net_native.STATUS_AUTH_FAILED:
            raise AuthFailed("screen authentication failed")
        raise MalformedPacket("screen frame is malformed")


def derive_screen_cipher(secret: bytes, call_id: str, stream_id: str, caller_id: str,
                         callee_id: str, sender_is_caller: bool) -> ScreenCipher:
    """Kunci ChaCha20-Poly1305 unik per sesi stream screen share (domain & stream_id terpisah)."""
    salt = bytes.fromhex(call_id) + bytes.fromhex(stream_id)
    ids = b"|" + caller_id.encode("utf-8") + b"|" + callee_id.encode("utf-8")
    direction_label = b"|caller->callee" if sender_is_caller else b"|callee->caller"
    direction_byte = 2 if sender_is_caller else 3
    key = _hkdf(secret, salt, LABEL_CALL_SCREEN + direction_label + ids)
    return ScreenCipher(key, direction_byte, call_tag_of(call_id))


def new_stream_id() -> str:
    return os.urandom(16).hex()


def new_call_id() -> str:
    return os.urandom(16).hex()


# ----------------------------------------------------------------------
# Tes jaringan
def probe_payload(send_time_us: int) -> bytes:
    """Waktu kirim (mikrodetik, jam pengirim) + isi sampai seukuran satu frame suara, supaya ukuran
    paket uji sama dengan paket suara sungguhan."""
    return struct.pack(">Q", send_time_us) + bytes(FRAME_BYTES - 8)


def probe_time_us(payload: bytes):
    if len(payload) < 8:
        return None
    return struct.unpack(">Q", payload[:8])[0]


class ProbeStats:
    """Menghitung kehilangan paket dan jitter dari paket uji yang diterima.

    Jitter = rata-rata |selisih jarak tiba - selisih jarak kirim| antara dua paket berurutan yang
    diterima (urut menurut nomor urut). Selisih jarak kirim memakai waktu kirim di dalam paket, jadi
    perbedaan jam kedua PC tidak berpengaruh, begitu pula kasarnya jadwal kirim di sisi pengirim."""

    def __init__(self, expected: int = PROBE_COUNT):
        self.expected = expected
        self._samples = {}                     # seq -> (waktu kirim detik, waktu tiba detik)
        self.tampered = 0
        self._lock = threading.Lock()

    @property
    def received(self) -> int:
        with self._lock:
            return len(self._samples)

    def record(self, seq: int, send_us: int, arrival_s: float):
        if seq >= self.expected:
            return
        with self._lock:
            self._samples.setdefault(seq, (send_us / 1e6, arrival_s))

    def note_tampered(self):
        with self._lock:
            self.tampered += 1

    def result(self) -> dict:
        with self._lock:
            samples = [self._samples[s] for s in sorted(self._samples)]
            tampered = self.tampered
        received = len(samples)
        deviations = [abs((b[1] - a[1]) - (b[0] - a[0])) for a, b in zip(samples, samples[1:])]
        jitter_ms = (sum(deviations) / len(deviations) * 1000.0) if deviations else 0.0
        return {"received": received, "expected": self.expected,
                "loss": max(0.0, 1.0 - received / self.expected) if self.expected else 1.0,
                "jitter_ms": round(jitter_ms, 1), "tampered": tampered}


def evaluate(result: dict):
    """(ok, kode, penjelasan) dari hasil ProbeStats. Kode: ok / tampered / no_data / loss / jitter."""
    if result.get("tampered", 0) > 0:
        return False, "tampered", "the audio channel could not be verified"
    if result.get("received", 0) == 0:
        return False, "no_data", "no data arrived (a firewall may be blocking UDP)"
    loss, jitter = float(result.get("loss", 1.0)), float(result.get("jitter_ms", 0.0))
    if loss > MAX_LOSS:
        return False, "loss", f"packet loss {loss * 100:.0f}%"
    if jitter > MAX_JITTER_MS:
        return False, "jitter", f"jitter {jitter:.0f} ms"
    return True, "ok", ""


# ----------------------------------------------------------------------
class _NativeFramesView:
    """View ringan agar `len(buf._frames)` tetap konsisten saat backed by C++."""

    __slots__ = ("_cap",)

    def __init__(self, cap):
        self._cap = cap

    def __len__(self) -> int:
        return _net_native.jitter_len(self._cap)


class JitterBuffer:
    """Jitter buffer suara thread-safe (C++17 _net_native)."""

    def __init__(self, target: int = 3, max_frames: int = 12):
        self._native = _net_native.jitter_new(target, max_frames, FRAME_BYTES)
        self._frames = _NativeFramesView(self._native)

    @property
    def lost(self) -> int:
        return _net_native.jitter_stats(self._native)[0]

    @property
    def late(self) -> int:
        return _net_native.jitter_stats(self._native)[1]

    @property
    def underruns(self) -> int:
        return _net_native.jitter_stats(self._native)[2]

    def push(self, seq: int, pcm: bytes):
        _net_native.jitter_push(self._native, seq, pcm)

    def pop(self) -> bytes:
        """Frame berikutnya untuk diputar (hening kalau belum siap atau hilang)."""
        return _net_native.jitter_pop(self._native)

    def clear(self):
        _net_native.jitter_clear(self._native)
