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
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import serialization
    AVAILABLE = True
except ImportError:                       # paket 'cryptography' tidak terpasang
    AVAILABLE = False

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
    """Enkripsi dan dekripsi paket satu panggilan (satu kunci per arah)."""

    def __init__(self, send_key: bytes, recv_key: bytes, send_dir: int, recv_dir: int, call_tag: bytes):
        self._send = ChaCha20Poly1305(send_key)
        self._recv = ChaCha20Poly1305(recv_key)
        self._send_dir = send_dir
        self._recv_dir = recv_dir
        self.call_tag = call_tag
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._replay = ReplayWindow()
        self._replay_lock = threading.Lock()

    @staticmethod
    def _nonce(direction: int, seq: int) -> bytes:
        return b"\x00\x00\x00" + bytes([direction]) + struct.pack(">Q", seq)

    def seal(self, kind: int, payload: bytes) -> bytes:
        if len(payload) > MAX_PAYLOAD:
            raise ValueError("payload is too large")
        with self._seq_lock:
            seq = self._seq
            self._seq += 1
        header = struct.pack(">B4sQ", kind, self.call_tag, seq)
        return header + self._send.encrypt(self._nonce(self._send_dir, seq), payload, header)

    def open(self, datagram: bytes):
        """-> (jenis, nomor urut, payload). Raise CallPacketError (subkelas) kalau paket ditolak."""
        if len(datagram) < HEADER_LEN + TAG_LEN:
            raise MalformedPacket("datagram is too short")
        header = datagram[:HEADER_LEN]
        kind, tag, seq = struct.unpack(">B4sQ", header)
        if tag != self.call_tag:
            raise ForeignCall("call tag does not match")
        if kind not in (KIND_PROBE, KIND_AUDIO):
            raise MalformedPacket("unknown packet kind")
        try:
            payload = self._recv.decrypt(self._nonce(self._recv_dir, seq), datagram[HEADER_LEN:], header)
        except InvalidTag as e:
            raise AuthFailed("authentication failed") from e
        with self._replay_lock:                  # dicatat SETELAH lolos autentikasi: paket palsu tidak menggeser jendela
            if not self._replay.accept(seq):
                raise ReplayedPacket("duplicate or too old")
        return kind, seq, payload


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
    """Enkripsi/dekripsi satu stream screen-share TCP (1 kunci unik per sesi stream via HKDF).
    Nonce (12 byte) = [3 byte nol][1 byte arah (2/3)][8 byte seq monotonik ketat]."""

    def __init__(self, key: bytes, direction: int, call_tag: bytes):
        self._aead = ChaCha20Poly1305(key)
        self._dir = int(direction)
        self.call_tag = call_tag
        self._send_seq = 0
        self._recv_seq = 0
        self._lock = threading.Lock()

    @staticmethod
    def _nonce(direction: int, seq: int) -> bytes:
        return b"\x00\x00\x00" + bytes([direction]) + struct.pack(">Q", seq)

    def seal_frame(self, kind: int, flags: int, width: int, height: int, payload: bytes) -> bytes:
        """-> [4 byte total_len][18 byte header AAD][ciphertext + 16 byte tag]."""
        if kind not in (SCREEN_KIND_H264, SCREEN_KIND_JPEG, SCREEN_KIND_AUDIO):
            raise ValueError("unknown screen frame kind")
        if len(payload) > SCREEN_MAX_FRAME:
            raise ValueError("screen frame is too large")
        with self._lock:
            seq = self._send_seq
            self._send_seq += 1
        header = struct.pack(
            ">BBHH4sQ",
            kind, flags & 0xFF, max(0, min(65535, int(width))),
            max(0, min(65535, int(height))), self.call_tag, seq,
        )
        ct = self._aead.encrypt(self._nonce(self._dir, seq), payload, header)
        body = header + ct
        return struct.pack(">I", len(body)) + body

    def open_frame(self, body: bytes):
        """-> (kind, flags, width, height, seq, payload). Raise CallPacketError jika tidak sah."""
        if len(body) < SCREEN_HEADER_LEN + TAG_LEN:
            raise MalformedPacket("screen frame is too short")
        header = body[:SCREEN_HEADER_LEN]
        kind, flags, width, height, tag, seq = struct.unpack(">BBHH4sQ", header)
        if tag != self.call_tag:
            raise ForeignCall("screen call tag does not match")
        if kind not in (SCREEN_KIND_H264, SCREEN_KIND_JPEG, SCREEN_KIND_AUDIO):
            raise MalformedPacket("unknown screen frame kind")
        with self._lock:
            if seq != self._recv_seq:
                raise ReplayedPacket("out-of-order or replayed screen frame")
            try:
                payload = self._aead.decrypt(self._nonce(self._dir, seq), body[SCREEN_HEADER_LEN:], header)
            except InvalidTag as e:
                raise AuthFailed("screen authentication failed") from e
            self._recv_seq += 1
        return kind, flags, width, height, seq, payload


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
class JitterBuffer:
    """Menampung frame suara yang datang tidak teratur, lalu mengeluarkannya satu per 20 ms berurutan.

    - Pemutaran baru mulai setelah `target` frame terkumpul (menahan sedikit untuk meratakan jitter).
    - Frame yang hilang diganti hening, frame yang datang terlambat (sudah lewat giliran) dibuang.
    - Isi dibatasi `max_frames`: kalau pengirim lebih cepat, yang terlama dibuang agar jeda tidak menumpuk.
    - Habis di tengah jalan (underrun): hening, lalu menunggu `target` frame lagi dan lanjut dari frame
      terlama yang ada, tidak memutar hening sepanjang celah yang terlewat.
    Dipakai dari beberapa thread; semua method aman dipanggil bersamaan."""

    def __init__(self, target: int = 3, max_frames: int = 12):
        self._target = target
        self._max = max_frames
        self._frames = {}
        self._next = 0                           # nomor urut yang diputar berikutnya
        self._floor = 0                          # nomor di bawah ini sudah lewat: dianggap terlambat
        self._primed = False
        self._lock = threading.Lock()
        self.lost = 0
        self.late = 0
        self.underruns = 0

    def push(self, seq: int, pcm: bytes):
        with self._lock:
            if seq < self._floor:
                self.late += 1
                return
            self._frames[seq] = pcm
            while len(self._frames) > self._max:
                del self._frames[min(self._frames)]
                if self._primed:
                    self._next = self._floor = min(self._frames)
            if not self._primed and len(self._frames) >= self._target:
                self._primed = True
                self._next = self._floor = min(self._frames)

    def pop(self) -> bytes:
        """Frame berikutnya untuk diputar (hening kalau belum siap atau hilang)."""
        with self._lock:
            if not self._primed:
                return SILENCE
            if not self._frames:
                self.underruns += 1
                self._primed = False
                return SILENCE
            if self._next in self._frames:
                pcm = self._frames.pop(self._next)
            else:
                pcm = SILENCE                    # frame ini hilang; yang berikutnya sudah ada
                self.lost += 1
            self._next += 1
            self._floor = self._next
            return pcm

    def clear(self):
        with self._lock:
            self._frames.clear()
            self._next = self._floor = 0
            self._primed = False
