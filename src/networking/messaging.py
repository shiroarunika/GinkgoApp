"""MessageService: listener TCP + dispatcher paket + kirim private/group/broadcast.

Listener pesan adalah SATU pintu masuk untuk semua jenis paket kontrol
(pesan, grup, file_offer, ...). Service lain mendaftarkan
penanganan tipe paket miliknya lewat `register_handler`, jadi modul ini
tidak perlu tahu apa-apa soal file transfer.

Konkurensi: semua pekerjaan jaringan (kirim dan terima) berjalan di thread
pool berukuran tetap, bukan satu thread baru per pesan/per penerima.

Pengiriman (protokol v3):
  * Semua pengiriman terikat IDENTITAS peer (kunci milik peer_id), bukan sekadar IP, termasuk
    grup, undangan, keluar grup, dan broadcast.
  * Tiap peer punya ANTREAN pengirim sendiri (lane): pesan berikutnya ke peer yang sama baru
    dikirim setelah pesan sebelumnya terselesaikan (delivered / failed). Penerima mengirim
    ACK sesudah pesan diserahkan ke UI, jadi urutan tiba = urutan kirim.
  * Pesan yang ACK-nya tidak datang dikirim ulang SEKALI dengan msg_id yang sama; penerima membuang
    duplikat (tetap mengirim ACK), jadi ACK yang hilang tidak menghasilkan pesan ganda.
  * Pesan grup/broadcast dilacak PER ANGGOTA (get_group_delivery + callback on_group_delivery).
"""
import json
import socket
import threading
import time
import uuid
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor

from data import userdata as userdata

from .cipher import NoMatchingKeyError, StaleMessageError
from .peers import STATUS_ONLINE
from .sanitize import (MAX_GROUP_MEMBERS, MAX_ID_LEN, MAX_NAME_LEN, MAX_TEXT_LEN,
                       attach_reply_fields, clean_group_id, clean_id_list, clean_str,
                       clean_text, sanitize_reply_to)
from .shared import (MAX_CONNECTIONS_PER_IP, MAX_MESSAGE_SIZE, MESSAGE_FRAME_DEADLINE,
                     MESSAGE_PORT, _send_framed_tcp, get_channel, prepare_listen_socket,
                     require_signed_discovery, allow_ip_roaming)

# Ukuran pool. Thread dibuat lazily sampai batas ini lalu dipakai ulang.
# Pool kirim private dipisah dari pool fan-out grup/broadcast supaya pesan
# private tidak antre di belakang pengiriman ke puluhan anggota grup.
PRIVATE_SEND_WORKERS = 8
FANOUT_SEND_WORKERS = 32
RECV_WORKERS = 32

# Backlog listen: 40 peer bisa menyambung hampir serentak saat grup ramai.
LISTEN_BACKLOG = 128

# Listener yang gagal (bind/accept) dibangun ulang dengan jeda ini (detik, naik sampai batas).
LISTEN_RETRY_MIN = 0.5
LISTEN_RETRY_MAX = 10.0
LISTEN_MAX_ACCEPT_ERRORS = 5     # galat accept() beruntun sebelum socket dibangun ulang

# Setelah satu IP gagal dikirimi (mis. timeout 5 detik), pengiriman pesan
# grup/broadcast berikutnya ke IP itu dilewati selama jeda ini (dicatat sebagai "failed: offline"
# di rincian penerimaan), supaya anggota offline tidak terus-menerus menyita worker. 0 = nonaktifkan.
OFFLINE_BACKOFF_SECONDS = 15.0

# Tipe paket -> nama field yang memuat id pengirim. Id itu WAJIB cocok dengan kunci yang membuka
# paket dan IP asal koneksi (lihat _dispatch dan _verify_sender).
_GROUP_SENDER_FIELD = {
    "group_invite": "sender_id",
    "group_check": "id",
    "group_ack": "id",
    "group_update": "id",
    "group_message": "id",
    "leave_group": "id",
    "message": "id",
    "urgent_ping": "id",
    "file_offer": "id",
    "file_accept": "id",   # jawaban tawaran file: id + IP asal harus cocok dengan tujuan tawaran
    "file_reject": "id",
    "file_request": "id",  # penerima meminta ulang file yang dulu ditolak: id + IP harus cocok
    "file_result": "id",   # hasil akhir penerimaan file: id + IP harus cocok dengan tujuan transfer
    "req_pp": "id",
    "message_ack": "id",
    "typing": "id",  # indikator "mengetik": id harus dikenal, tidak diblokir, IP cocok
    "ping": "id",    # cek presence: id harus cocok IP asal
    "pong": "id",
}

# Paket masuk yang dihitung sebagai interaksi (peer pengirimnya tidak lagi dihapus otomatis saat
# offline). Paket otomatis (ping, ack, typing, foto profil, pemeriksaan grup) tidak dihitung.
_INTERACTION_TYPES = frozenset({"message", "urgent_ping", "group_invite", "group_message",
                                "file_offer", "file_request"})

# Berapa lama pengirim menunggu message_ack dari penerima per percobaan. ACK hanya dikirim penerima
# SETELAH pesan berhasil didekripsi dan diserahkan ke UI, jadi key berbeda / app tidak jalan = tidak
# ada ACK. Sesudah MAX_SEND_ATTEMPTS percobaan tanpa ACK pesan ditandai "failed".
ACK_TIMEOUT_SECONDS = 8.0
MAX_SEND_ATTEMPTS = 2
LATE_ACK_GRACE_SECONDS = 120.0   # ACK yang datang terlambat (sesudah "failed") masih menaikkan jadi "delivered"
ACK_REAPER_INTERVAL = 1.0
TYPING_MIN_INTERVAL = 1.0   # detik minimal antar paket "typing start" dari pengirim yang sama

# Rincian penerimaan pesan grup/broadcast disimpan di memori untuk sekian pesan terakhir.
GROUP_DELIVERY_KEEP = 500

# Penerima mengingat (pengirim, msg_id) pesan yang sudah diserahkan ke UI, untuk membuang duplikat
# (kiriman ulang karena ACK hilang). Dibatasi waktu DAN jumlah.
INCOMING_DEDUP_SECONDS = 1800.0
INCOMING_DEDUP_MAX = 8192
STALE_LOG_INTERVAL = 30.0

# Roaming: koneksi dari IP yang belum dikenal harus dibaca dulu dan dicoba dengan kunci semua peer.
# Pengirimnya belum terbukti, jadi dibatasi supaya tidak bisa dipakai membebani aplikasi.
ROAMING_MAX_FRAME = 512 * 1024      # byte
ROAMING_MAX_PARALLEL = 4            # koneksi dari IP tak dikenal yang dilayani bersamaan
ROAMING_FAIL_WINDOW = 60.0          # detik
ROAMING_FAILS_PER_IP = 5            # kegagalan per IP dalam jendela itu
ROAMING_FAILS_TOTAL = 30            # kegagalan dari semua IP dalam jendela itu


class _Outgoing:
    """Satu pesan keluar untuk SATU peer (kind: "private" | "multi" = grup/broadcast)."""
    __slots__ = ("msg_id", "payload", "kind", "attempt")

    def __init__(self, msg_id: str, payload: dict, kind: str):
        self.msg_id, self.payload, self.kind, self.attempt = msg_id, payload, kind, 0


class _PendingAck:
    __slots__ = ("ip", "sent", "item")

    def __init__(self, ip: str, sent: float, item: _Outgoing):
        self.ip, self.sent, self.item = ip, sent, item


class MessageService:
    def __init__(self, ctx, peers):
        self.ctx = ctx
        self.peers = peers
        self._handlers = {
            "message": self._on_message,
            "urgent_ping": self._on_urgent_ping,
            "group_invite": self._on_group_invite,
            "group_message": self._on_group_message,
            "leave_group": self._on_group_leave,
            "message_ack": self._on_message_ack,
            "typing": self._on_typing,
            "ping": self._on_ping,   # "pong" didaftarkan PresenceService (facade)
        }
        self._private_pool = ThreadPoolExecutor(
            max_workers=PRIVATE_SEND_WORKERS, thread_name_prefix="msg-private")
        self._fanout_pool = ThreadPoolExecutor(
            max_workers=FANOUT_SEND_WORKERS, thread_name_prefix="msg-fanout")
        self._recv_pool = ThreadPoolExecutor(
            max_workers=RECV_WORKERS, thread_name_prefix="msg-recv")
        # ip -> waktu (monotonic) sampai kapan IP itu dilewati. Operasi dict
        # tunggal aman di bawah GIL, jadi tidak perlu lock.
        self._offline_until = {}
        # (msg_id, peer_id) -> _PendingAck. Pesan yang sudah terkirim ke jaringan tapi belum
        # dikonfirmasi APP penerima. Siapa pun yang berhasil mengambil (pop) entri (ACK masuk /
        # timeout / gagal kirim) yang menyelesaikannya, jadi status tidak pernah dilaporkan dua kali.
        self._pending_acks = {}
        self._late_failed = OrderedDict()    # (msg_id, peer_id) -> (ip, waktu, item): gagal karena tanpa ACK
        self._ack_lock = threading.Lock()
        self._roaming_fails = []             # [(waktu monotonic, ip)] percobaan roaming yang gagal
        self._roaming_lock = threading.Lock()
        self._roaming_slots = threading.BoundedSemaphore(ROAMING_MAX_PARALLEL)
        # Antrean per peer: peer_id -> {"queue": deque[_Outgoing], "active": _Outgoing | None}
        self._lanes = {}
        self._lane_lock = threading.Lock()
        # Rincian penerimaan pesan grup/broadcast: msg_id -> catatan (lihat _send_multi)
        self._group_deliveries = OrderedDict()
        self._group_lock = threading.Lock()
        # Penerima: pesan yang sedang diproses / sudah diserahkan ke UI (anti duplikat)
        self._incoming_busy = set()
        self._incoming_seen = OrderedDict()   # (pengirim, msg_id) -> waktu monotonic
        self._incoming_lock = threading.Lock()
        self._typing_last = {}   # peer_id -> waktu (monotonic) paket "start" terakhir yang diterima
        self._conn_counts = {}   # ip -> jumlah koneksi pesan yang sedang diproses
        self._conn_lock = threading.Lock()
        self._unknown_logged = {}   # ip -> waktu (monotonic) log "IP tidak dikenal" terakhir
        self._stale_logged = {}     # peer_id -> waktu (monotonic) log "jam tidak sinkron" terakhir
        self._listen_error = None   # galat bind terakhir (untuk log)

    def register_handler(self, msg_type: str, handler):
        """Daftarkan penanganan untuk satu tipe paket. handler(packet, addr)."""
        if msg_type in self._handlers:
            raise ValueError(f"A handler for packet type {msg_type!r} is already registered.")
        self._handlers[msg_type] = handler

    def start(self):
        self.ctx.spawn(self._listen)
        self.ctx.spawn(self._ack_reaper)

    def stop(self):
        """Hentikan pool. Panggil dari proses shutdown aplikasi (opsional tapi disarankan)."""
        for pool in (self._private_pool, self._fanout_pool, self._recv_pool):
            pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------
    # Utilitas pool
    @staticmethod
    def _guarded(fn, *args):
        """ThreadPoolExecutor menelan exception diam-diam; catat supaya terlihat."""
        try:
            fn(*args)
        except Exception as e:
            userdata.log_exception("Error in the message worker", e, "ERROR")

    def _submit(self, pool, fn, *args) -> bool:
        try:
            pool.submit(self._guarded, fn, *args)
            return True
        except RuntimeError:
            return False  # pool sudah di-shutdown (aplikasi sedang menutup)

    # ------------------------------------------------------------------
    # PENERIMAAN
    def _open_listen_socket(self):
        """Socket listener yang sudah di-bind, atau None bila gagal (port dipakai proses lain, dsb.)."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            prepare_listen_socket(sock)
            sock.bind(("", MESSAGE_PORT))
            sock.listen(LISTEN_BACKLOG)
        except OSError as e:
            sock.close()
            self._listen_error = e
            return None
        return sock

    def _listen(self):
        """
        Listener TCP untuk semua jenis pesan. Menerima banyak koneksi
        sekaligus lewat accept() loop; tiap koneksi ditangani worker di
        pool, jadi satu pengirim lambat tidak menahan yang lain dan jumlah
        thread tetap dibatasi.

        Tahan galat sementara: gagal bind atau galat accept() beruntun membuat socket DIBANGUN ULANG
        (dengan jeda yang naik), bukan menghentikan listener selamanya. Hanya shutdown aplikasi yang
        mengakhiri loop ini.
        """
        delay = LISTEN_RETRY_MIN
        failures = 0
        while self.ctx.running:
            sock = self._open_listen_socket()
            if sock is None:
                failures += 1
                if failures == 1 or failures % 6 == 0:   # jangan banjiri log
                    userdata.log(f"[ERROR] Failed to bind message port {MESSAGE_PORT}: {self._listen_error}. "
                                 "The port may be in use by another process; retrying automatically.")
                if self.ctx.wait(delay):
                    return
                delay = min(delay * 2, LISTEN_RETRY_MAX)
                continue
            if failures:
                userdata.log(f"[INFO] Message listener (TCP) is active again on port {MESSAGE_PORT}.")
            else:
                userdata.log(f"[INFO] Message listener (TCP) is active on port {MESSAGE_PORT}.")
            failures, delay = 0, LISTEN_RETRY_MIN
            self.ctx.register_socket(sock)
            try:
                self._accept_loop(sock)
            finally:
                self.ctx.unregister_socket(sock)
                try:
                    sock.close()
                except OSError:
                    pass
            if not self.ctx.running:
                return
            userdata.log("[WARN] Message listener stopped because accept() kept failing; the socket is being rebuilt.")
            if self.ctx.wait(LISTEN_RETRY_MIN):
                return

    def _accept_loop(self, sock):
        errors = 0
        while self.ctx.running:
            try:
                conn, addr = sock.accept()
            except OSError as e:
                if not self.ctx.running:
                    return              # shutdown: socket ditutup untuk membangunkan accept()
                errors += 1
                if errors >= LISTEN_MAX_ACCEPT_ERRORS:
                    userdata.log(f"[WARN] accept() failed {errors} times in a row: {type(e).__name__}: {e}")
                    return
                if self.ctx.wait(0.2):
                    return
                continue
            errors = 0
            if not self._submit(self._recv_pool, self._handle_connection, conn, addr):
                conn.close()
                return                   # pool ditutup: aplikasi sedang berhenti

    @staticmethod
    def _recv_exact_by(conn: socket.socket, n: int, deadline: float) -> bytes:
        """Baca PERSIS n byte, dengan batas waktu TOTAL (`deadline`, waktu monotonic). Batas waktu per
        recv() saja tidak cukup: pengirim bisa meneteskan satu byte tiap beberapa detik tanpa henti."""
        chunks, remaining = [], n
        while remaining > 0:
            left = deadline - time.monotonic()
            if left <= 0:
                raise socket.timeout("timed out while reading the frame")
            conn.settimeout(min(left, 10.0))
            chunk = conn.recv(min(remaining, 65536))
            if not chunk:
                raise ConnectionError("Connection closed before all data was received.")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _enter_connection(self, ip: str) -> bool:
        with self._conn_lock:
            count = self._conn_counts.get(ip, 0)
            if count >= MAX_CONNECTIONS_PER_IP:
                return False
            self._conn_counts[ip] = count + 1
            return True

    def _leave_connection(self, ip: str):
        with self._conn_lock:
            count = self._conn_counts.get(ip, 0) - 1
            if count > 0:
                self._conn_counts[ip] = count
            else:
                self._conn_counts.pop(ip, None)

    def _log_unknown_ip(self, ip: str):
        now = time.monotonic()
        last = self._unknown_logged.get(ip)
        if last is not None and now - last < 30.0:
            return
        if len(self._unknown_logged) > 256:
            self._unknown_logged = {k: t for k, t in self._unknown_logged.items() if now - t < 30.0}
        self._unknown_logged[ip] = now
        userdata.log(f"[WARN] Message connection from {ip} closed: not a known peer (it needs a key and must not be blocked).")

    def _log_stale(self, peer_id: str, error: StaleMessageError):
        """Paket sah tetapi waktunya menyimpang: hampir selalu jam PC tidak sinkron. Dicatat ke file
        (terlihat di build windowed) dan dibatasi supaya log tidak banjir."""
        now = time.monotonic()
        last = self._stale_logged.get(peer_id)
        if last is not None and now - last < STALE_LOG_INTERVAL:
            return
        if len(self._stale_logged) > 256:
            self._stale_logged = {k: t for k, t in self._stale_logged.items() if now - t < STALE_LOG_INTERVAL}
        self._stale_logged[peer_id] = now
        userdata.log(f"[WARN] {error}. Check the Windows clock on both PCs.")

    def _handle_connection(self, conn: socket.socket, addr):
        """
        Tangani satu koneksi TCP masuk: baca frame (panjang + data),
        parse JSON, proses sesuai type. Koneksi ditutup setelah satu
        pesan selesai diproses (pola "connect - kirim - tutup" per pesan).

        Semua yang terjadi SEBELUM dekripsi dibatasi, karena pengirimnya belum terbukti: hanya IP
        peer yang dikenal yang dilayani, jumlah koneksi per IP dibatasi, ukuran frame kecil, dan
        seluruh pembacaan frame punya batas waktu total.
        """
        ip = addr[0]
        if not self._enter_connection(ip):
            conn.close()
            return
        slot = False
        try:
            unknown_ip = not self.peers.keyed_peers_by_ip(ip)
            if unknown_ip:
                # Hanya dilayani kalau roaming diizinkan (mungkin peer lama dengan IP baru).
                if allow_ip_roaming() and self._roaming_allowed(ip):
                    slot = self._roaming_slots.acquire(blocking=False)
                if not slot:
                    self._log_unknown_ip(ip)
                    return
            deadline = time.monotonic() + MESSAGE_FRAME_DEADLINE
            conn.settimeout(10.0)
            first = conn.recv(4)
            if not first:
                return  # koneksi kosong = pengecekan presence (mode darurat), bukan pesan
            if len(first) < 4:
                first += self._recv_exact_by(conn, 4 - len(first), deadline)
            length = int.from_bytes(first, "big")

            if length <= 0 or length > (ROAMING_MAX_FRAME if unknown_ip else MAX_MESSAGE_SIZE):
                userdata.log(f"[WARN] Message from {addr[0]} declares an unreasonable length ({length} bytes), rejected.")
                return

            data = self._recv_exact_by(conn, length, deadline)
            # Semua paket WAJIB terenkripsi dengan kunci pasangan. Tidak ada fallback plaintext.
            # Dekripsi yang berhasil sekaligus membuktikan siapa pengirimnya (authed_id), dan waktu di
            # dalam amplop membatasi replay (lihat cipher.SecureChannel.open_from_ip).
            try:
                authed_id, data = self._open_packet(addr[0], data)
            except StaleMessageError as e:
                self._log_stale(e.peer_id, e)
                return
            except Exception as e:
                userdata.log(f"[WARN] Packet from {addr[0]} dropped: {e}")
                return

            packet = json.loads(data.decode("utf-8"))
            self._dispatch(packet, addr, authed_id)

        except (ConnectionError, socket.timeout, OSError) as e:
            userdata.log(f"[WARN] Message connection from {addr[0]} had a problem: {e}")
        except json.JSONDecodeError:
            userdata.log(f"[WARN] Message from {addr[0]} is not valid JSON, ignored.")
        except Exception as e:
            # Satu pesan rusak tidak boleh mematikan listener secara keseluruhan.
            userdata.log_exception(f"Unexpected error while handling a message from {addr[0]}", e, "ERROR")
        finally:
            if slot:
                self._roaming_slots.release()
            self._leave_connection(ip)
            conn.close()

    def _open_packet(self, ip: str, data: bytes):
        """Return (peer_id, plaintext). Kunci peer di IP asal dicoba dulu; kalau tidak ada yang cocok
        dan roaming diizinkan, kunci peer lain dicoba (IP peer itu mungkin baru berubah)."""
        try:
            return get_channel().open_from_ip(ip, data)
        except NoMatchingKeyError:
            if len(data) > ROAMING_MAX_FRAME or not allow_ip_roaming() or not self._roaming_allowed(ip):
                raise
        try:
            return get_channel().open_from_any(data)
        except NoMatchingKeyError:
            with self._roaming_lock:
                self._roaming_fails.append((time.monotonic(), ip))
            raise

    def _roaming_allowed(self, ip: str) -> bool:
        """False kalau percobaan roaming yang gagal (dari IP ini atau total) sudah terlalu banyak."""
        now = time.monotonic()
        with self._roaming_lock:
            self._roaming_fails = [f for f in self._roaming_fails if now - f[0] < ROAMING_FAIL_WINDOW]
            return (len(self._roaming_fails) < ROAMING_FAILS_TOTAL
                    and sum(1 for _t, i in self._roaming_fails if i == ip) < ROAMING_FAILS_PER_IP)

    def _dispatch(self, packet, addr, authed_id=None):
        if not isinstance(packet, dict):
            userdata.log(f"[WARN] Packet from {addr[0]} is not a JSON object, ignored.")
            return
        msg_type = packet.get("type")
        handler = self._handlers.get(msg_type)
        if handler is None:
            userdata.log(f"[WARN] Unknown message type from {addr[0]}: {msg_type!r}")
            return

        # Semua paket: id pengirim harus dikenal dan IP-nya cocok dengan IP asal koneksi. Sesudah
        # lolos, packet["id"] (dan "sender_id" untuk invite) adalah id yang sudah diverifikasi,
        # bukan sekadar klaim isi paket.
        field = _GROUP_SENDER_FIELD.get(msg_type)
        if field is not None:
            if authed_id is not None and packet.get(field) != authed_id:
                # Isi paket mengaku id lain daripada pemilik kunci yang berhasil membukanya.
                userdata.log(f"[SECURITY] Packet {msg_type} from {addr[0]} claims id {packet.get(field)!r} but "
                      f"was encrypted by {authed_id!r}, dropped.")
                self._emit_security("sender_mismatch", authed_id)
                return
            sender_id = self._verify_sender(packet.get(field), addr, msg_type, authed_id)
            if sender_id is None:
                return
            packet["id"] = sender_id
            if field == "sender_id":
                packet["sender_id"] = sender_id
            if msg_type in _INTERACTION_TYPES and not (msg_type == "file_offer" and packet.get("is_pp")):
                self.peers.mark_engaged([sender_id])
        handler(packet, addr)

    def _verify_sender(self, claimed, addr, msg_type: str, authed_id=None):
        """Return id pengirim yang terverifikasi, atau None (paket harus dibuang)."""
        if not isinstance(claimed, str) or not claimed or len(claimed) > MAX_ID_LEN:
            userdata.log(f"[WARN] Packet {msg_type} from {addr[0]} has no valid sender id, dropped.")
            return None
        if claimed == self.ctx.my_id:
            userdata.log(f"[WARN] Packet {msg_type} from {addr[0]} uses our own id, dropped.")
            return None
        peer = self.peers.get(claimed)
        if peer is None:
            userdata.log(f"[WARN] Packet {msg_type} from {addr[0]}: the sender is not known yet (discovery has not arrived), dropped.")
            return None
        if peer.get("blocked"):
            return None   # diblokir user: dibuang diam-diam (tanpa log/event supaya tidak spam)
        if require_signed_discovery() and peer.get("key_state") != "trusted":
            userdata.log(f"[WARN] Packet {msg_type} from {addr[0]}: peer {claimed!r} is not verified "
                  "(no Ed25519 signature) and require_signed_discovery is on, dropped.")
            return None
        moved = peer.get("ip") != addr[0] or peer.get("ip_state") == "expired"
        # Roaming hanya untuk pengirim yang TERBUKTI: paketnya terbuka dengan kunci milik id itu.
        if moved and authed_id == claimed and allow_ip_roaming():
            self._apply_roaming(claimed, addr[0])
        elif peer.get("ip") != addr[0]:
            userdata.log(f"[SECURITY] Packet {msg_type} claims to be from {claimed!r} (registered IP {peer.get('ip')}) "
                  f"but came from {addr[0]}, dropped.")
            self._emit_security("sender_mismatch", claimed)
            return None
        return claimed

    def _apply_roaming(self, peer_id: str, ip: str):
        """Catat IP baru peer dan segarkan daftar kontak. Tanpa peringatan apa pun."""
        if not self.peers.roam(peer_id, ip):
            return
        callback = self.ctx.callbacks.on_peer_status_changed
        if callback:
            try:
                callback(peer_id, (self.peers.get(peer_id) or {}).get("status") or "unknown")
            except Exception as e:
                userdata.log_exception("Callback on_peer_status_changed error", e, "ERROR")

    def _emit_security(self, kind: str, peer_id: str):
        # Cooldown dan pemanggilan callback ada di NodeContext (dipakai bersama discovery).
        username = (self.peers.get(peer_id) or {}).get("username", "")
        self.ctx.emit_security(kind, peer_id, username)

    # ------------------------------------------------------------------
    # Handler paket milik MessageService
    # Catatan: sendall() yang sukses hanya berarti OS penerima menerima byte-nya,
    # BUKAN bahwa app berhasil mendekripsi/menampilkan. Karena itu penerima
    # mengirim "message_ack" setelah pesan benar-benar diserahkan ke UI.

    # Anti duplikat di penerima: kiriman ulang (ACK hilang) tidak tampil dua kali, tetapi tetap di-ACK.
    def _begin_incoming(self, sender_id: str, msg_id: str) -> str:
        """"new" = proses; "duplicate" = sudah pernah diserahkan ke UI (cukup ACK ulang);
        "busy" = salinan lain sedang diproses (abaikan, salinan itu yang akan mengirim ACK)."""
        key = (sender_id, msg_id)
        now = time.monotonic()
        with self._incoming_lock:
            while self._incoming_seen:
                oldest_key, seen_at = next(iter(self._incoming_seen.items()))
                if now - seen_at <= INCOMING_DEDUP_SECONDS and len(self._incoming_seen) <= INCOMING_DEDUP_MAX:
                    break
                del self._incoming_seen[oldest_key]
            if key in self._incoming_seen:
                return "duplicate"
            if key in self._incoming_busy:
                return "busy"
            self._incoming_busy.add(key)
            return "new"

    def _finish_incoming(self, sender_id: str, msg_id: str, delivered: bool):
        key = (sender_id, msg_id)
        with self._incoming_lock:
            self._incoming_busy.discard(key)
            if delivered:
                self._incoming_seen[key] = time.monotonic()

    def _deliver_incoming(self, sender_id: str, msg_id, ip: str, deliver):
        """Serahkan pesan ke UI (`deliver()`), lalu ACK. ACK hanya setelah `deliver` selesai tanpa
        exception, dan hanya kalau pengirim memberi msg_id. Salinan ulang dibuang tetapi di-ACK."""
        if msg_id:
            state = self._begin_incoming(sender_id, msg_id)
            if state == "duplicate":
                self._submit(self._private_pool, self._send_ack, ip, msg_id, sender_id)
                return
            if state == "busy":
                return
        try:
            deliver()
        except BaseException:
            if msg_id:
                self._finish_incoming(sender_id, msg_id, False)   # kiriman ulang boleh mencoba lagi
            raise
        if msg_id:
            self._finish_incoming(sender_id, msg_id, True)
            # Lewat pool supaya worker penerima tidak tertahan menunggu koneksi balik.
            self._submit(self._private_pool, self._send_ack, ip, msg_id, sender_id)

    def _on_message(self, packet, addr):
        sender_id = packet.get("id")
        text = clean_text(packet.get("text"), MAX_TEXT_LEN)
        if text is None:
            userdata.log(f"[WARN] Message from {addr[0]} has no valid text, dropped.")
            return
        msg_id = clean_str(packet.get("msg_id"), MAX_ID_LEN) or None
        reply_to = sanitize_reply_to(packet.get("reply_to"))

        def deliver():
            callback = self.ctx.callbacks.on_message
            if callback:
                callback(sender_id, text, msg_id=msg_id, reply_to=reply_to)

        self._deliver_incoming(sender_id, msg_id, addr[0], deliver)

    def _send_ack(self, target_ip: str, msg_id: str, peer_id: str = None):
        _send_framed_tcp(target_ip, MESSAGE_PORT,
                         {"type": "message_ack", "id": self.ctx.my_id, "msg_id": msg_id}, peer_id=peer_id)

    def _send_to_peer(self, peer_id: str, payload: dict, timeout: float = 5.0) -> bool:
        """Kirim ke SATU peer yang dimaksud. Kalau IP-nya tidak lagi miliknya (dipakai peer lain,
        diblokir, atau hilang) pengiriman gagal, bukan dialihkan ke peer yang kebetulan di IP itu."""
        ip = self.peers.reachable_ip(peer_id)
        if ip is None:
            return False
        return _send_framed_tcp(ip, MESSAGE_PORT, payload, timeout=timeout, peer_id=peer_id)

    def _on_message_ack(self, packet, addr):
        # packet["id"] sudah diverifikasi _dispatch (id dikenal & cocok dengan IP asal).
        msg_id = clean_str(packet.get("msg_id"), MAX_ID_LEN)
        if not msg_id:
            return
        peer_id = packet.get("id")
        key = (msg_id, peer_id)
        now = time.monotonic()
        entry = late = None
        with self._ack_lock:
            pending = self._pending_acks.get(key)
            if pending is not None:
                # ACK hanya sah kalau datang dari IP yang memang kita kirimi pesan itu DAN dari peer
                # yang kita tuju (kunci pendingnya memuat id). Tanpa cek ini peer lain yang kebetulan
                # memakai IP itu bisa membuat pesan tampil "delivered".
                if pending.ip != addr[0] and not allow_ip_roaming():
                    return
                del self._pending_acks[key]
                entry = pending
            else:
                late = self._late_failed.get(key)
                if (late is None or (late[0] != addr[0] and not allow_ip_roaming())
                        or now - late[1] > LATE_ACK_GRACE_SECONDS):
                    return
                del self._late_failed[key]
        if entry is not None:
            self._settle(peer_id, entry.item, "delivered")
        else:
            self._apply_late_delivery(peer_id, late[2])

    def _apply_late_delivery(self, peer_id: str, item: _Outgoing):
        """ACK datang setelah pesan ditandai failed (penerima lambat): naikkan jadi delivered. Antrean
        sudah berjalan terus, jadi tidak disentuh."""
        if item.kind == "private":
            self._report_status(item.msg_id, "delivered")
        else:
            self._group_member_result(item.msg_id, peer_id, "delivered")

    def _report_status(self, msg_id: str, status: str):
        callback = self.ctx.callbacks.on_message_status
        if callback:
            try:
                callback(msg_id, status)
            except Exception as e:
                userdata.log_exception("Callback on_message_status error", e, "ERROR")

    def _ack_reaper(self):
        """Satu thread yang menangani pesan yang ACK-nya tidak datang: kirim ulang sekali dengan
        msg_id yang sama, baru sesudah itu ditandai "failed"."""
        while self.ctx.running:
            if self.ctx.wait(ACK_REAPER_INTERVAL):
                return
            now = time.monotonic()
            expired = []
            with self._ack_lock:
                for key, pending in list(self._pending_acks.items()):
                    if now - pending.sent >= ACK_TIMEOUT_SECONDS:
                        del self._pending_acks[key]
                        expired.append((key, pending))
                while self._late_failed:
                    oldest_key, (_ip, at, _item) = next(iter(self._late_failed.items()))
                    if now - at <= LATE_ACK_GRACE_SECONDS and len(self._late_failed) <= 1024:
                        break
                    del self._late_failed[oldest_key]
            for (msg_id, peer_id), pending in expired:
                try:
                    self._on_ack_timeout(peer_id, pending, now)
                except Exception as e:
                    userdata.log_exception("ACK timeout handling failed", e, "WARN")

    def _on_ack_timeout(self, peer_id: str, pending: _PendingAck, now: float):
        item = pending.item
        if item.attempt < MAX_SEND_ATTEMPTS:
            # msg_id sama: kalau pesan ternyata sudah sampai, penerima membuang duplikat dan ACK-nya
            # (yang hilang tadi) dikirim ulang.
            self._submit(self._pool_for(item), self._attempt, peer_id, item)
            return
        with self._ack_lock:
            self._late_failed[(item.msg_id, peer_id)] = (pending.ip, now, item)
        self._settle(peer_id, item, "failed", "no_ack")

    def _on_ping(self, packet, addr):
        # packet["id"] sudah diverifikasi _dispatch (dikenal, tidak diblokir, cocok IP asal).
        nonce = clean_str(packet.get("nonce"), 64)
        if not nonce:
            return
        # Lewat pool supaya worker penerima tidak tertahan menunggu koneksi balik.
        self._submit(self._private_pool, self._send_pong, addr[0], nonce, packet.get("id"))

    def _send_pong(self, target_ip: str, nonce: str, peer_id: str = None):
        _send_framed_tcp(target_ip, MESSAGE_PORT,
                         {"type": "pong", "id": self.ctx.my_id, "nonce": nonce}, timeout=3.0, peer_id=peer_id)

    def _on_typing(self, packet, addr):
        """Peer (yang sudah diverifikasi) mulai/berhenti mengetik. Tidak ada ack, tidak ada
        tulis ke disk. Paket 'start' dibatasi 1 per detik per pengirim supaya tidak bisa
        dipakai membanjiri UI; 'stop' selalu diteruskan."""
        callback = self.ctx.callbacks.on_typing
        state = packet.get("state")
        if callback is None or state not in ("start", "stop"):
            return
        sender_id = packet["id"]
        if state == "start":
            now = time.monotonic()
            if now - self._typing_last.get(sender_id, -TYPING_MIN_INTERVAL) < TYPING_MIN_INTERVAL:
                return
            self._typing_last[sender_id] = now
        else:
            self._typing_last.pop(sender_id, None)
        callback(sender_id, state == "start")

    def send_typing(self, peer_id: str, active: bool):
        """Kirim 'start'/'stop' mengetik ke SATU peer privat yang sedang online dan tidak
        diblokir. Pembatasan frekuensi (dan kapan boleh dikirim) diatur UI."""
        peer = self.peers.get(peer_id)
        if not peer or peer.get("blocked") or peer.get("status") != STATUS_ONLINE:
            return
        payload = {"type": "typing", "id": self.ctx.my_id, "state": "start" if active else "stop"}
        self._submit(self._private_pool, self._send_to_peer, peer_id, payload)

    def _on_urgent_ping(self, packet, addr):
        sender_id = packet.get("id")
        callback = self.ctx.callbacks.on_message
        if callback:
            text = clean_text(packet.get("text"), 200) or "URGENT PING!"
            callback(sender_id, text, is_urgent=True)

    # Handler grup menerima paket yang id pengirimnya SUDAH diverifikasi _dispatch.
    # Mereka membangun paket baru dari field yang sudah dibersihkan, jadi UI tidak
    # pernah menerima field mentah dari jaringan.
    def _on_group_invite(self, packet, addr):
        sender_id = packet["id"]
        group_id = clean_group_id(packet.get("group_id"))
        members_ids = clean_id_list(packet.get("members_ids"), MAX_GROUP_MEMBERS)
        if not group_id or not members_ids:
            userdata.log(f"[WARN] Group invitation from {addr[0]} is invalid (id/members), dropped.")
            return
        if sender_id not in members_ids:
            userdata.log(f"[WARN] Group invitation from {addr[0]}: the inviter is not a group member, dropped.")
            return
        if self.ctx.my_id not in members_ids:
            return  # undangan ini bukan untuk kita
        # Pengundang (sudah dipercaya) menjamin sidik jari kunci anggota lain. Kontak pertama dengan
        # anggota yang belum kita kenal nanti harus cocok dengan jaminan ini (lihat PeerRegistry.admit).
        for peer_id in self.peers.expect_fingerprints(sender_id, packet.get("members_fp")):
            userdata.log(f"[SECURITY] Group invitation from {sender_id!r}: the key we stored for {peer_id!r} differs "
                  "from the one the inviter vouched for.")
            self._emit_security("group_key_mismatch", peer_id)
        callback = self.ctx.callbacks.on_group_invite
        if callback:
            callback({
                "group_id": group_id,
                "group_name": clean_str(packet.get("group_name"), MAX_NAME_LEN).strip() or "Group",
                "members_ids": members_ids,
                "sender_id": sender_id,
            })

    def _on_group_message(self, packet, addr):
        group_id = clean_group_id(packet.get("group_id"))
        text = clean_text(packet.get("text"), MAX_TEXT_LEN)
        if not group_id or text is None:
            userdata.log(f"[WARN] Group message from {addr[0]} is invalid (group id/text), dropped.")
            return
        sender_id = packet["id"]
        msg_id = clean_str(packet.get("msg_id"), MAX_ID_LEN) or None
        reply_to = sanitize_reply_to(packet.get("reply_to"))

        def deliver():
            callback = self.ctx.callbacks.on_group_message
            if callback:
                callback({
                    "group_id": group_id,
                    "id": sender_id,
                    "text": text,
                    "msg_id": msg_id,
                    "reply_to": reply_to,
                })

        # Pesan grup kini di-ACK per anggota (pengirim melihat siapa yang sudah menerima).
        self._deliver_incoming(sender_id, msg_id, addr[0], deliver)

    def _on_group_leave(self, packet, addr):
        # Yang keluar adalah pengirim yang sudah terverifikasi; tidak ada lagi field
        # "leaver_ip" dari jaringan yang bisa dipakai untuk mengeluarkan orang lain.
        group_id = clean_group_id(packet.get("group_id"))
        if not group_id:
            userdata.log(f"[WARN] Leave-group packet from {addr[0]} has no valid group id, dropped.")
            return
        callback = self.ctx.callbacks.on_group_leave
        if callback:
            callback({"group_id": group_id, "id": packet["id"]})

    # ------------------------------------------------------------------
    # ANTREAN PENGIRIM PER PEER (urutan terjamin; satu pesan aktif per peer)
    def _pool_for(self, item: _Outgoing):
        return self._private_pool if item.kind == "private" else self._fanout_pool

    def _enqueue(self, peer_id: str, item: _Outgoing) -> bool:
        """Antrekan `item` untuk `peer_id`. Kalau antrean peer itu sedang kosong, langsung dikirim.
        False hanya kalau pool sudah ditutup (aplikasi berhenti)."""
        first = None
        with self._lane_lock:
            lane = self._lanes.setdefault(peer_id, {"queue": deque(), "active": None})
            lane["queue"].append(item)
            if lane["active"] is None:
                first = lane["active"] = lane["queue"].popleft()
        if first is not None and not self._submit(self._pool_for(first), self._attempt, peer_id, first):
            with self._lane_lock:
                self._lanes.pop(peer_id, None)
            return False
        return True

    def _lane_done(self, peer_id: str, item: _Outgoing):
        """`item` selesai (delivered / failed): jalankan pesan berikutnya untuk peer itu."""
        nxt = None
        with self._lane_lock:
            lane = self._lanes.get(peer_id)
            if lane is None or lane["active"] is not item:
                return
            if lane["queue"]:
                nxt = lane["active"] = lane["queue"].popleft()
            else:
                del self._lanes[peer_id]
        if nxt is not None:
            self._submit(self._pool_for(nxt), self._attempt, peer_id, nxt)

    def _settle(self, peer_id: str, item: _Outgoing, status: str, reason: str = ""):
        """Hasil akhir satu pesan ke satu peer. Dipanggil TEPAT SEKALI per pesan (oleh yang berhasil
        mengambil entri ACK-nya), lalu antrean peer itu maju."""
        try:
            if item.kind == "private":
                self._report_status(item.msg_id, status)
            else:
                self._group_member_result(item.msg_id, peer_id, status, reason)
        finally:
            self._lane_done(peer_id, item)

    def _attempt(self, peer_id: str, item: _Outgoing):
        """Satu percobaan kirim (di worker pool). Hasil akhirnya datang dari ACK, reaper, atau kegagalan kirim."""
        if item.attempt == 0 and item.kind == "private":
            self._report_status(item.msg_id, "pending")
        # IP None (diblokir / 'expired' karena dipakai peer lain) -> gagal, bukan terkirim ke peer yang
        # kebetulan memakai IP itu sekarang.
        ip = self.peers.reachable_ip(peer_id)
        if ip is None:
            self._settle(peer_id, item, "failed", "unreachable")
            return
        if item.kind == "multi" and item.attempt == 0 and self._is_backed_off(ip, time.monotonic()):
            self._settle(peer_id, item, "failed", "offline")
            return
        item.attempt += 1
        key = (item.msg_id, peer_id)
        # Daftarkan SEBELUM kirim: ACK bisa tiba sebelum _send_framed_tcp sempat return.
        with self._ack_lock:
            self._pending_acks[key] = _PendingAck(ip, time.monotonic(), item)
        if _send_framed_tcp(ip, MESSAGE_PORT, item.payload, peer_id=peer_id):
            self._offline_until.pop(ip, None)   # terbukti hidup
            return                              # status akhir: ACK (delivered) atau reaper
        if item.kind == "multi" and OFFLINE_BACKOFF_SECONDS > 0:
            self._offline_until[ip] = time.monotonic() + OFFLINE_BACKOFF_SECONDS
        # Gagal kirim: kalau ACK/reaper belum keburu mengambil entri, selesaikan sebagai failed.
        with self._ack_lock:
            owned = self._pending_acks.pop(key, None) is not None
        if owned:
            self._settle(peer_id, item, "failed", "send_failed")

    # ------------------------------------------------------------------
    # RINCIAN PENERIMAAN PESAN GRUP / BROADCAST (per anggota)
    def _delivery_event_locked(self, rec: dict, msg_id: str, peer_id: str) -> dict:
        members = rec["members"]
        delivered = sum(1 for m in members.values() if m["status"] == "delivered")
        pending = sum(1 for m in members.values() if m["status"] == "pending")
        m = members[peer_id]
        return {"msg_id": msg_id, "group_id": rec["group_id"], "id": peer_id, "status": m["status"],
                "reason": m["reason"], "delivered": delivered, "total": len(members), "pending": pending}

    def _emit_delivery(self, event: dict):
        callback = self.ctx.callbacks.on_group_delivery
        if callback:
            try:
                callback(event)
            except Exception as e:
                userdata.log_exception("Callback on_group_delivery error", e, "ERROR")

    def _group_member_result(self, msg_id: str, peer_id: str, status: str, reason: str = ""):
        """Catat hasil untuk SATU anggota. "delivered" bersifat final (ACK terlambat boleh menaikkan
        failed -> delivered). Status gabungan untuk on_message_status: "delivered" bila minimal satu
        anggota menerima, "failed" bila tak seorang pun; rincian ada di get_group_delivery."""
        agg = None
        with self._group_lock:
            rec = self._group_deliveries.get(msg_id)
            if rec is None:
                return
            m = rec["members"].get(peer_id)
            if m is None or m["status"] == "delivered":
                return
            m["status"], m["reason"], m["ts"] = status, reason, time.time()
            event = self._delivery_event_locked(rec, msg_id, peer_id)
            if event["pending"] == 0:
                new_agg = "delivered" if event["delivered"] else "failed"
                if rec["agg"] != new_agg:
                    rec["agg"] = agg = new_agg
        self._emit_delivery(event)
        if agg:
            self._report_status(msg_id, agg)

    def get_group_delivery(self, msg_id: str):
        """Rincian penerimaan satu pesan grup/broadcast, atau None kalau tidak dikenal / sudah terlalu
        lama (500 pesan terakhir, hanya di memori)."""
        with self._group_lock:
            rec = self._group_deliveries.get(msg_id)
            if rec is None:
                return None
            members = [{"id": pid, "status": m["status"], "reason": m["reason"], "ts": m["ts"]}
                       for pid, m in rec["members"].items()]
            group_id = rec["group_id"]
        for m in members:
            m["username"] = (self.peers.get(m["id"]) or {}).get("username", "")
        delivered = sum(1 for m in members if m["status"] == "delivered")
        pending = sum(1 for m in members if m["status"] == "pending")
        return {"msg_id": msg_id, "group_id": group_id, "delivered": delivered, "total": len(members),
                "pending": pending, "members": members}

    def _send_multi(self, msg_id: str, label: str, member_ids, payload: dict):
        """Kirim `payload` ke tiap anggota LEWAT ANTREAN peer masing-masing dan catat hasil per anggota."""
        targets = [pid for pid in dict.fromkeys(m for m in member_ids if isinstance(m, str))
                   if pid != self.ctx.my_id]
        if not targets:
            return
        now = time.time()
        members, runnable, failed_now = {}, [], []
        for pid in targets:
            info = self.peers.get(pid)
            if info is None:
                members[pid] = {"status": "failed", "reason": "unknown", "ts": now}
            elif info.get("blocked"):
                members[pid] = {"status": "failed", "reason": "blocked", "ts": now}
            else:
                members[pid] = {"status": "pending", "reason": "", "ts": now}
                runnable.append(pid)
                continue
            failed_now.append(pid)
        events = []
        with self._group_lock:
            rec = {"group_id": label, "members": members, "agg": None, "created": now}
            self._group_deliveries[msg_id] = rec
            self._group_deliveries.move_to_end(msg_id)
            while len(self._group_deliveries) > GROUP_DELIVERY_KEEP:
                self._group_deliveries.popitem(last=False)
            for pid in failed_now:
                events.append(self._delivery_event_locked(rec, msg_id, pid))
            all_failed = not runnable
            if all_failed:
                rec["agg"] = "failed"
        # "pending" lewat pool (seperti status pesan privat, dilaporkan dari worker): UI sempat membuat
        # gelembung pesan setelah send_*() mengembalikan msg_id.
        self._submit(self._fanout_pool, self._report_status, msg_id, "pending")
        for event in events:
            self._emit_delivery(event)
        if all_failed:
            self._submit(self._fanout_pool, self._report_status, msg_id, "failed")
            return
        for pid in runnable:
            item = _Outgoing(msg_id, payload, "multi")
            if not self._enqueue(pid, item):
                self._group_member_result(msg_id, pid, "failed", "shutdown")

    # ------------------------------------------------------------------
    # Utilitas pengiriman
    def _is_backed_off(self, ip: str, now: float) -> bool:
        until = self._offline_until.get(ip)
        if until is None:
            return False
        if now >= until:
            self._offline_until.pop(ip, None)
            return False
        return True

    def prepare_message_id(self, peer_id: str):
        # Peer offline TETAP boleh dikirimi: status bisa saja basi (mis. Discovery
        # tidak jalan), dan hasil sebenarnya ditampilkan lewat status terkirim/gagal.
        if self.peers.get(peer_id) is None:
            return None
        return uuid.uuid4().hex

    def send_urgent_ping(self, peer_id: str):
        peer = self.peers.get(peer_id)
        if not peer:
            return
        payload = {"type": "urgent_ping", "id": self.ctx.my_id, "text": "URGENT PING!"}
        self._submit(self._private_pool, self._send_to_peer, peer_id, payload)

    # ------------------------------------------------------------------
    # PENGIRIMAN - private (TCP, dengan ACK dari APP penerima)
    def send_message(self, peer_id: str, text: str, msg_id: str = None, reply_to: dict = None):
        """
        Kirim pesan private lewat TCP. Pesan masuk ANTREAN peer itu (urutan kirim = urutan tiba).
        Status: "pending" saat mulai dikirim, "delivered" hanya setelah message_ack dari APP
        penerima masuk, "failed" kalau kirim gagal atau ACK tidak datang setelah MAX_SEND_ATTEMPTS
        percobaan (percobaan ulang memakai msg_id yang sama; penerima membuang duplikat).
        Return msg_id, atau None kalau peer tidak dikenal.
        """
        if self.peers.get(peer_id) is None:
            return None
        if msg_id is None:
            msg_id = uuid.uuid4().hex
        payload = {"type": "message", "id": self.ctx.my_id, "text": text}
        attach_reply_fields(payload, msg_id, reply_to)
        if not self._enqueue(peer_id, _Outgoing(msg_id, payload, "private")):
            return None
        return msg_id

    # ------------------------------------------------------------------
    # PENGIRIMAN - group & broadcast (TCP unicast satu-satu, terikat identitas peer)
    def _send_one(self, peer_id: str, ip: str, payload: dict):
        """Kirim sekali ke `peer_id` (tanpa ACK/antrean), untuk paket kontrol grup (undangan, keluar)."""
        ok = _send_framed_tcp(ip, MESSAGE_PORT, payload, peer_id=peer_id)
        if ok:
            self._offline_until.pop(ip, None)
        elif OFFLINE_BACKOFF_SECONDS > 0:
            self._offline_until[ip] = time.monotonic() + OFFLINE_BACKOFF_SECONDS

    def _send_control(self, member_ids, payload: dict):
        """Fan-out paket kontrol (selalu dicoba, tanpa melewati backoff) ke tiap anggota, terikat identitas."""
        pairs, missing = self.peers.resolve_targets(member_ids, exclude_id=self.ctx.my_id)
        if missing:
            userdata.log(f"[WARN] {len(missing)} group member(s) have no known IP, skipped.")
        for peer_id, ip in pairs:
            if ip == self.ctx.local_ip:
                continue
            self._submit(self._fanout_pool, self._send_one, peer_id, ip, payload)

    def _members_fingerprints(self, members_ids) -> dict:
        """{id anggota: sidik jari kunci yang KITA percayai}, untuk diperkenalkan ke penerima undangan."""
        out = {}
        for pid in members_ids:
            if isinstance(pid, str) and pid != self.ctx.my_id:
                fp = self.peers.fingerprint_of(pid)
                if fp:
                    out[pid] = fp
        return out

    def send_group_invite(self, group_id: str, group_name: str, members_ids: list, target_ids: list = None):
        """Undang orang ke grup. members_ids = seluruh daftar anggota; target_ids = siapa yang
        dikirimi undangan (default: semua anggota). Undangan memuat sidik jari kunci anggota yang kita
        percayai (`members_fp`) supaya penerima bisa mencocokkannya saat bertemu anggota itu."""
        members_ids = list(dict.fromkeys(members_ids))
        targets = list(dict.fromkeys(target_ids)) if target_ids is not None else members_ids
        payload = {
            "type": "group_invite",
            "group_id": group_id,
            "group_name": group_name,
            "members_ids": members_ids,
            "sender_id": self.ctx.my_id,
        }
        fingerprints = self._members_fingerprints(members_ids)
        if fingerprints:
            payload["members_fp"] = fingerprints
        self._send_control(targets, payload)   # undangan: selalu dicoba

    def send_group_message(self, group_id: str, members_ids: list, text: str,
                           msg_id: str = None, reply_to: dict = None):
        """Kirim pesan grup ke tiap anggota. Tiap anggota di-ACK dan dilacak sendiri: lihat
        get_group_delivery(msg_id) dan callback on_group_delivery. Return msg_id (dibuat bila None)."""
        msg_id = msg_id or uuid.uuid4().hex
        payload = {
            "type": "group_message",
            "group_id": group_id,
            "id": self.ctx.my_id,
            "text": text,
        }
        attach_reply_fields(payload, msg_id, reply_to)
        self._send_multi(msg_id, group_id, members_ids, payload)
        return msg_id

    def send_leave_group(self, group_id: str, members_ids: list):
        payload = {
            "type": "leave_group",
            "group_id": group_id,
            "id": self.ctx.my_id,
        }
        self._send_control(members_ids, payload)  # keluar grup: selalu dicoba

    def send_broadcast_message(self, target_ips: list, text: str,
                               msg_id: str = None, reply_to: dict = None):
        """'Broadcast' = kirim ke semua tujuan satu-satu lewat TCP (TCP tidak bisa broadcast sungguhan).
        `target_ips` diisi UI; tiap IP langsung diubah menjadi IDENTITAS peer yang sah di IP itu SAAT INI,
        jadi pesan dienkripsi untuk peer itu dan tidak salah alamat kalau IP berpindah tangan. Hasil per
        penerima tersedia lewat get_group_delivery (group_id "BROADCAST"). Return msg_id."""
        msg_id = msg_id or uuid.uuid4().hex
        payload = {"type": "message", "id": self.ctx.my_id, "text": text}
        attach_reply_fields(payload, msg_id, reply_to)
        ids = []
        for ip in dict.fromkeys(target_ips):
            if ip == self.ctx.local_ip:
                continue
            peer_id = self.peers.peer_for_ip(ip)
            if peer_id is None:
                userdata.log(f"[WARN] Broadcast to {ip} skipped: no peer with a verified key at that IP.")
                continue
            ids.append(peer_id)
        self._send_multi(msg_id, "BROADCAST", ids, payload)
        return msg_id
