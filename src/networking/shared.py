"""Konstanta dan fungsi bantu jaringan yang dipakai lintas service.

Aturan: modul ini TIDAK boleh mengimpor service lain (discovery, messaging,
dst.) supaya tidak terjadi impor melingkar.
"""
import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import struct
import threading

from config import reader as configreader
from data import userdata as userdata

from . import cipher
from .cipher import SecureChannelError, my_x25519_public_b64   # noqa: F401  (diekspor untuk service lain)

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey, Ed25519PublicKey)
except ImportError:
    serialization = Ed25519PrivateKey = Ed25519PublicKey = None

# ----------------------------------------------------------------------
# Port & pewaktuan
DISCOVERY_PORT = int(configreader.discovery_portu1)
MESSAGE_PORT = int(configreader.message_portu1)
FILE_PORT = int(configreader.file_portu1)
DISCOVERY_INTERVAL = 5

# Discovery bertanda tangan Ed25519 + TOFU (lihat bagian "Identitas" di bawah)
DISCOVERY_PROTO_VERSION = 3                # v3: amplop pesan bertanda waktu (anti-replay), aliran file bersubkey, ACK file/grup
                                           # v2: paket memuat `xpk` (X25519) dan semua TCP terenkripsi per-pasangan
DISCOVERY_SIG_DOMAIN = b"fwpt-disc-v1\n"   # awalan yang ikut ditandatangani (pemisah domain)
DISCOVERY_MAX_SKEW = 60                    # detik; selisih jam maksimum paket discovery
KEY_CONFLICT_RENOTIFY = 600.0              # detik; jeda minimum sebelum dialog kunci-berubah diulang

# Mode darurat "online = IP membalas" (lihat presence.py)
PRESENCE_INTERVAL = 5            # detik antar putaran pengecekan
# Discovery hello/ack/bye
ANNOUNCE_DELAYS = (0.0, 1.0, 3.0)   # detik sejak announce(): hello dikirim 3x
ACK_MAX_DELAY = 0.3                 # detik; jeda acak 0..ini sebelum membalas hello dengan ack
PRESENCE_CONNECT_TIMEOUT = 1.5   # detik menunggu IP membalas
PRESENCE_FAIL_THRESHOLD = 2      # gagal beruntun sebelum peer ditandai offline
PRESENCE_ACTIVE_INTERVAL = 10    # detik antar pengecekan peer aktif (mode normal)
PING_TIMEOUT = 2.5               # detik menunggu SATU ping dijawab pong
PRESENCE_RETRY_DELAY = 1.0       # detik jeda sebelum mengulang ping yang gagal

# Pemantau jaringan (facade) + sapuan unicast (discovery)
NET_WATCH_INTERVAL = 3.0         # detik antar pengecekan IP/kabel
SWEEP_MAX_HOSTS = 1022           # batas host yang dikirimi hello unicast (setara /22)

# ----------------------------------------------------------------------
# Batas ukuran (data dari jaringan tidak boleh dipercaya begitu saja)
# Frame di port pesan dibaca SEBELUM pengirimnya terautentikasi, jadi batasnya sengaja kecil.
# Teks maksimum 32 KB (sanitize.MAX_TEXT_LEN), daftar anggota grup 256 id; file lewat FILE_PORT.
MAX_MESSAGE_SIZE = 1024 * 1024
MESSAGE_FRAME_DEADLINE = 15.0            # detik: batas TOTAL membaca satu frame (anti kiriman byte pelan-pelan)
MAX_CONNECTIONS_PER_IP = 8               # koneksi pesan bersamaan dari satu IP
# Peer baru (id yang belum pernah terlihat) dibatasi supaya satu host LAN tidak bisa membanjiri
# daftar peer dan memicu tulis peers.json terus-menerus.
MAX_PEERS = 1000
NEW_PEERS_PER_IP = 3                     # id baru yang boleh muncul dari satu IP ...
NEW_PEERS_PER_IP_WINDOW = 60.0           # ... dalam jendela ini (detik)
NEW_PEERS_GLOBAL = 300                   # id baru total dalam jendela yang sama
MAX_FILE_HEADER_SIZE = 64 * 1024         # header file transfer: 64 KB
MAX_PP_BYTES = 1024 * 1024               # foto profil rekan: 1 MB


# ----------------------------------------------------------------------
# Lokasi file lokal: semua di folder data pengguna (%APPDATA%\GinkgoApp), lihat userdata.py
DOWNLOAD_DIR = userdata.DOWNLOAD_DIR
PEER_PHOTO_DIR = userdata.PEER_PHOTO_DIR
PROFILE_DIR = PEER_PHOTO_DIR             # nama lama, dipertahankan untuk kompatibilitas
PEERS_FILE = userdata.PEERS_FILE


# ----------------------------------------------------------------------
# Kanal aman (enkripsi per pasangan peer). Dibuat SEKALI oleh LANMessenger (facade) dan
# dipakai semua service lewat fungsi di bawah; lihat networking/cipher.py.
_channel = None


def set_channel(channel):
    global _channel
    _channel = channel


def get_channel():
    """SecureChannel aktif. Raise SecureChannelError kalau belum dipasang."""
    if _channel is None:
        raise SecureChannelError("the secure channel is not initialized yet")
    return _channel


def is_usable_ip(ip) -> bool:
    """False untuk jaringan mati: kosong, 0.0.0.0, atau loopback (127.x). Paket yang memuat
    IP seperti itu pasti ditolak peer (IP di paket != IP sumber)."""
    return bool(ip) and ip != "0.0.0.0" and not ip.startswith("127.")


def get_local_ip() -> str:
    """IP LAN milik PC ini. UDP connect() tidak mengirim paket; ia hanya memilih adapter
    yang akan dipakai. Dicoba beberapa target karena '<broadcast>' gagal di sebagian
    jaringan/VM (lalu jatuh ke 127.0.0.1, yang membuat paket discovery ditolak peer)."""
    for target in (("<broadcast>", 0), ("10.255.255.255", 1),
                   ("192.168.255.255", 1), ("8.8.8.8", 80)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.connect(target)
            ip = s.getsockname()[0]
            if is_usable_ip(ip):
                return ip
        except OSError:
            pass
        finally:
            s.close()
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if is_usable_ip(ip):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def get_netmask(local_ip: str, default: str = "255.255.255.0") -> str:
    """Netmask adapter milik local_ip. Pakai psutil kalau terpasang (opsional);
    kalau tidak, kembali ke `default`."""
    try:
        import psutil
        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family == socket.AF_INET and a.address == local_ip and a.netmask:
                    return a.netmask
    except ImportError:
        pass   # psutil is optional; fall back to the default netmask
    except Exception as _exc:
        userdata.log_ignored("get_netmask", _exc)
    return default


def get_broadcast_addr(local_ip: str, netmask: str = "255.255.255.0") -> str:
    try:
        ip_int = struct.unpack("!I", socket.inet_aton(local_ip))[0]
        mask_int = struct.unpack("!I", socket.inet_aton(netmask))[0]
        broadcast_int = ip_int | (~mask_int & 0xFFFFFFFF)
        return socket.inet_ntoa(struct.pack("!I", broadcast_int))
    except OSError:
        return "255.255.255.255"


# ----------------------------------------------------------------------
# Deteksi peer yang terhubung lewat VPN (fungsi murni: tanpa socket, tanpa state)
VPN_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")   # CGNAT: dipakai Tailscale dan VPN mesh lain


def _ipv4(ip):
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return None
    return addr if addr.version == 4 else None


def _lan_network(local_ip, netmask):
    """Subnet LAN lokal, atau None kalau tidak diketahui / tidak valid (mis. netmask kosong)."""
    try:
        net = ipaddress.ip_network(f"{str(local_ip).strip()}/{str(netmask).strip()}", strict=False)
    except ValueError:
        return None
    return net if net.version == 4 else None


def is_lan_ip(peer_ip, local_ip, netmask) -> bool:
    """True kalau `peer_ip` PASTI ada di subnet LAN lokal. Subnet tidak diketahui -> False."""
    addr, lan = _ipv4(peer_ip), _lan_network(local_ip, netmask)
    return addr is not None and lan is not None and addr in lan and addr not in VPN_CGNAT_NET


def is_vpn_ip(peer_ip: str, local_ip: str, netmask: str) -> bool:
    """True kalau `peer_ip` berada di 100.64.0.0/10 (CGNAT) atau di luar subnet LAN lokal
    (`local_ip` + `netmask`). Subnet lokal tidak diketahui (netmask kosong/rusak) -> hanya aturan
    100.64.0.0/10 yang berlaku, supaya peer LAN tidak dituduh VPN karena netmask salah tebak.
    IP kosong/rusak, IPv6, loopback, dan link-local bukan VPN."""
    addr = _ipv4(peer_ip)
    if addr is None:
        return False
    if addr in VPN_CGNAT_NET:
        return True
    if addr.is_loopback or addr.is_unspecified or addr.is_link_local:
        return False
    lan = _lan_network(local_ip, netmask)
    return lan is not None and addr not in lan


def _send_framed_tcp(target_ip: str, port: int, payload: dict, timeout: float = 5.0, peer_id=None) -> bool:
    """
    Kirim satu payload JSON lewat TCP dengan framing (4 byte panjang +
    data). Isi SELALU dienkripsi dengan kunci chat pasangan (X25519 + HKDF +
    ChaCha20-Poly1305) milik peer di `target_ip`: [nonce 12][ciphertext + tag 16].
    Membuka koneksi baru, kirim, tutup - cocok untuk pesan sesekali (bukan
    streaming). Return True kalau seluruh data berhasil diserahkan ke OS tanpa
    exception (TCP sudah menjamin data itu diterima buffer OS lawan).
    Tidak pernah mengirim plaintext: kalau kunci peer belum ada, return False.

    `peer_id` (bila diberikan) = penerima yang DIMAKSUD. Kuncinya dipilih dari peer itu, bukan dari
    "siapa yang sekarang ada di IP ini", jadi kalau IP-nya sudah dipakai peer lain (DHCP) pesan
    tidak terkirim ke orang yang salah: pengiriman gagal.
    """
    data = json.dumps(payload).encode("utf-8")
    try:
        if peer_id is not None:
            data = get_channel().seal_for_peer(peer_id, target_ip, data)
        else:
            data = get_channel().seal_for_ip(target_ip, data)
    except Exception as e:
        userdata.log(f"[WARN] Packet encryption failed, not sent to {target_ip}: {type(e).__name__}: {e}")
        return False
    length_prefix = len(data).to_bytes(4, "big")

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect((target_ip, port))
        sock.sendall(length_prefix)
        sock.sendall(data)
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """
    Baca PERSIS n bytes dari socket TCP, atau lempar ConnectionError kalau
    koneksi putus sebelum selesai. TCP recv() tidak menjamin mendapat
    semua bytes yang diminta sekaligus, jadi ini perlu loop manual.
    """
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(min(remaining, 65536))
        if not chunk:
            raise ConnectionError("Connection closed before all data was received.")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def run_async(target, *args, **kwargs) -> threading.Thread:
    """Jalankan target di thread daemon terpisah (untuk kerja singkat/sekali jalan).
    Argumen kata kunci ikut diteruskan: pengiriman file/folder ke grup dan broadcast memakainya
    (peer_id, is_group, group_id, ...)."""
    thread = threading.Thread(target=target, args=args, kwargs=kwargs, daemon=True)
    thread.start()
    return thread


def prepare_listen_socket(sock: socket.socket):
    """Opsi socket untuk listener/pengecekan port.

    Windows: JANGAN pakai SO_REUSEADDR. Di Windows opsi itu membolehkan socket lain ikut bind ke port
    yang SUDAH dipakai (bukan hanya TIME_WAIT seperti di Linux), sehingga pengecekan port selalu
    "lolos", dua instance bisa berjalan bersamaan, dan proses lain bisa membajak port. Tanpa
    opsi itu bind() gagal dengan benar kalau port sudah dipakai.
    Selain Windows: SO_REUSEADDR agar start ulang tidak tertahan TIME_WAIT."""
    if os.name != "nt":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def check_ports_available() -> list:
    """
    Cek cepat apakah port Discovery (UDP), Message (TCP), dan File (TCP)
    bisa dipakai, SEBELUM listener thread dijalankan.
    Return daftar pesan error (kosong kalau semua aman).
    """
    errors = []
    checks = [
        ("Discovery", DISCOVERY_PORT, socket.SOCK_DGRAM),
        ("Message", MESSAGE_PORT, socket.SOCK_STREAM),
        ("File Transfer", FILE_PORT, socket.SOCK_STREAM),
    ]
    for label, port, sock_type in checks:
        test_sock = socket.socket(socket.AF_INET, sock_type)
        prepare_listen_socket(test_sock)
        try:
            test_sock.bind(("", port))
        except OSError as e:
            errors.append(f"The {label} port ({port}) cannot be used: {e}")
        finally:
            test_sock.close()
    return errors


def ip_reply_presence_enabled() -> bool:
    """Mode darurat: status online ditentukan dari balasan IP (TCP), bukan dari
    paket Discovery. Dibaca SETIAP dipakai, jadi saklar di Settings langsung berlaku
    tanpa restart. Sumber: atribut configreader.ip_reply_presence (diset Settings saat
    runtime) atau, kalau belum ada, bagian [network] ip_reply_presence di file config."""
    value = getattr(configreader, "ip_reply_presence", None)
    if value is None:
        try:
            value = configreader.config.getboolean("network", "ip_reply_presence", fallback=False)
        except Exception:
            value = False
    return bool(value)


def my_pp_version() -> str:
    """Versi singkat foto profil sendiri (ukuran + waktu ubah). "" kalau file tidak ada.
    Disiarkan lewat Discovery supaya peer tahu kapan perlu mengambil foto yang baru."""
    try:
        st = os.stat(configreader.my_pp_path)
        return f"{st.st_size:x}-{int(st.st_mtime):x}"
    except (OSError, TypeError, ValueError):
        return ""


# ----------------------------------------------------------------------
# Identitas Ed25519 (autentikasi discovery + TOFU; kunci X25519 untuk enkripsi diturunkan darinya, lihat cipher.py)
#
# Private key (seed 32 byte, base64) dibuat SEKALI oleh configreader dan disimpan
# di secrets.dat (terenkripsi vault). Public key tidak disimpan: selalu diturunkan dari private key.
_identity_lock = threading.Lock()
_identity = None          # (objek private key | None, public key base64)
_identity_error = ""


def _load_identity():
    global _identity, _identity_error
    with _identity_lock:
        if _identity is not None:
            return _identity
        _identity = (None, "")
        if Ed25519PrivateKey is None:
            _identity_error = "the 'cryptography' package is not installed."
            return _identity
        stored = (getattr(configreader, "ed25519_private_key", "") or "").strip()
        if not stored:
            _identity_error = "the identity key is missing from secrets.dat."
            return _identity
        try:
            raw = base64.b64decode(stored, validate=True)
            if len(raw) != 32:
                raise ValueError(f"panjang {len(raw)} byte, seharusnya 32")
            private = Ed25519PrivateKey.from_private_bytes(raw)
            public_raw = private.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            _identity = (private, base64.b64encode(public_raw).decode("ascii"))
        except Exception as e:
            _identity_error = f"the identity key in secrets.dat is invalid: {e}"
        return _identity


def identity_available() -> bool:
    """True kalau kita punya key Ed25519 yang bisa dipakai menandatangani."""
    return _load_identity()[0] is not None


def identity_error() -> str:
    """Alasan identitas tidak aktif ("" kalau aktif)."""
    _load_identity()
    return _identity_error


def my_public_key_b64() -> str:
    return _load_identity()[1]


def require_signed_discovery() -> bool:
    """False = paket discovery tanpa tanda tangan (peer versi lama) masih diterima sebagai 'belum
    terverifikasi'. True (default) = ditolak. Sumber: [security] require_signed_discovery di
    config.conf (dibaca tiap dipakai). Galat membaca config GAGAL TERTUTUP (True): kebijakan tidak
    boleh melonggar hanya karena config bermasalah."""
    try:
        return configreader.config.getboolean("security", "require_signed_discovery", fallback=True)
    except Exception:
        return True


def allow_ip_roaming() -> bool:
    """True = paket yang tanda tangan (discovery) atau enkripsinya (pesan) sah juga diterima dari IP
    yang berbeda, dan IP peer diperbarui. Sumber: [security] allow_ip_roaming (dibaca tiap dipakai)."""
    return configreader.get_allow_ip_roaming()


def udp_broadcast_enabled() -> bool:
    """True = kirim pengumuman UDP broadcast; False = hanya unicast / invite token."""
    return configreader.get_udp_broadcast_enabled()


def canonical_discovery(fields: dict) -> bytes:
    """Bentuk kanonik yang ditandatangani: urutan kunci tetap, tanpa spasi, ASCII murni."""
    body = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return DISCOVERY_SIG_DOMAIN + body.encode("ascii")


def sign_discovery(fields: dict) -> str:
    """Tanda tangan (base64) atas `fields` (TANPA field 'sig')."""
    private = _load_identity()[0]
    if private is None:
        raise RuntimeError("Ed25519 identity is not available")
    return base64.b64encode(private.sign(canonical_discovery(fields))).decode("ascii")


def decode_public_key(pk_b64):
    """Raw 32 byte kalau `pk_b64` adalah base64 kanonik dari public key; selain itu None.
    Wajib kanonik supaya satu kunci tidak punya dua rupa string (perbandingan TOFU)."""
    if not isinstance(pk_b64, str) or len(pk_b64) != 44:
        return None
    try:
        raw = base64.b64decode(pk_b64, validate=True)
    except ValueError:
        return None
    if len(raw) != 32 or base64.b64encode(raw).decode("ascii") != pk_b64:
        return None
    return raw


def verify_discovery(fields: dict, sig_b64, pk_b64) -> bool:
    """Verifikasi tanda tangan atas `fields` (TANPA 'sig') dengan public key `pk_b64`."""
    if Ed25519PublicKey is None:
        return False
    raw = decode_public_key(pk_b64)
    if raw is None or not isinstance(sig_b64, str):
        return False
    try:
        sig = base64.b64decode(sig_b64, validate=True)
        if len(sig) != 64:
            return False
        Ed25519PublicKey.from_public_bytes(raw).verify(sig, canonical_discovery(fields))
        return True
    except Exception:
        return False


def key_fingerprint(pk_b64) -> str:
    """Sidik jari untuk ditampilkan ke user: 128 bit pertama SHA-256, dikelompokkan 4 hex."""
    raw = decode_public_key(pk_b64)
    if raw is None:
        return "?"
    digest = hashlib.sha256(raw).hexdigest().upper()[:32]
    return " ".join(digest[i:i + 4] for i in range(0, 32, 4))


INVITE_SCHEME = "ginkgo://"
INVITE_FP_SOURCE = "invite-token"     # "penjamin" sidik jari untuk expect_fingerprints() dari invite token
_FP32_RE = re.compile(r"[0-9a-fA-F]{32}")


def make_invite_token(ip: str, peer_id: str, fp_hex: str) -> str:
    """Token undangan ringkas: ginkgo://<ip>|<id>|<sidik jari 32 hex>. Tanpa rahasia: isinya hanya
    alamat, id, dan sidik jari PUBLIK kita, jadi aman dikirim lewat chat apa pun."""
    return f"{INVITE_SCHEME}{ip}|{peer_id}|{fp_hex}"


def parse_invite_token(text):
    """Urai token undangan. Return {"ip", "id", "fp"} (fp: 32 hex huruf kecil) atau None kalau
    bentuknya salah. IP harus IPv4 yang bisa dituju (bukan 0.0.0.0, loopback, multicast, broadcast)."""
    if not isinstance(text, str):
        return None
    t = text.strip()
    if len(t) > 256 or not t.lower().startswith(INVITE_SCHEME):
        return None
    parts = [p.strip() for p in t[len(INVITE_SCHEME):].split("|")]
    if len(parts) != 3:
        return None
    ip, peer_id, fp = parts
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if (addr.version != 4 or addr.is_unspecified or addr.is_loopback or addr.is_multicast
            or ip == "255.255.255.255"):
        return None
    if not peer_id or len(peer_id) > 64 or not peer_id.isprintable() or any(c.isspace() for c in peer_id):
        return None
    if not _FP32_RE.fullmatch(fp):
        return None
    return {"ip": str(addr), "id": peer_id, "fp": fp.lower()}


def parse_fingerprint(text) -> str:
    """Ubah apa pun yang ditempel user menjadi sidik jari 32 hex huruf kecil ("" kalau tidak bisa):
    sidik jari berspasi/bertitik dua/bergaris (format tampilan 'ABCD 1234 ...'), public key base64
    (44 karakter), atau seluruh invite token."""
    if not isinstance(text, str):
        return ""
    t = text.strip()
    if not t or len(t) > 256:
        return ""
    token = parse_invite_token(t)
    if token is not None:
        return token["fp"]
    if len(t) == 44 and decode_public_key(t) is not None:
        return fingerprint_hex(t)
    compact = re.sub(r"[\s:\-]", "", t)
    return compact.lower() if _FP32_RE.fullmatch(compact) else ""


def fingerprint_hex(pk_b64) -> str:
    """Sidik jari ringkas untuk kawat (32 hex huruf kecil, 128 bit pertama SHA-256 dari public key
    Ed25519), atau "" kalau kunci tidak valid. Dipakai undangan grup untuk memperkenalkan anggota."""
    raw = decode_public_key(pk_b64)
    if raw is None:
        return ""
    return hashlib.sha256(raw).hexdigest()[:32]
