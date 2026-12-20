"""DiscoveryService: pengumuman UDP (hello / ack / bye), bukan siaran berkala.

Jenis paket (field `kind`, ikut ditandatangani Ed25519):
  hello  "aku online". Dikirim lewat announce() pada detik 0 dan 2. Penerima
         menandai pengirim Online lalu membalas `ack` ke IP pengirim dengan jeda
         acak 0..ACK_MAX_DELAY detik (supaya jaringan besar tidak membalas serentak).
  ack    balasan atas hello. Penerima menandai Online, TIDAK membalas lagi
         (jadi tidak ada loop).
  bye    "aku keluar". Penerima menandai pengirim Offline. Hanya dipercaya kalau
         bertanda tangan dan kuncinya sama dengan kunci tersimpan.
Paket tanpa `kind` (peer versi lama) dianggap hello.

Tidak ada lagi loop siaran berkala dan loop cleanup: status Offline hanya datang
dari `bye` (atau, nanti, dari pengecekan presence). Peer versi lama yang mati tanpa
`bye` akan tetap tampil Online sampai ada pengecekan presence.

Paket ditandatangani Ed25519 (autentikasi identitas, BUKAN enkripsi) dan peer baru
diperlakukan dengan TOFU. Keputusan yang menyentuh state peer (blokir, perbandingan
kunci, mark_seen) diambil atomik oleh PeerRegistry.admit / PeerRegistry.depart.
"""
import heapq
import json
import random
import socket
import threading
import time

from .sanitize import MAX_ID_LEN, MAX_NAME_LEN, clean_str
from .shared import (ACK_MAX_DELAY, ANNOUNCE_DELAYS, DISCOVERY_MAX_SKEW, DISCOVERY_PORT,
                     DISCOVERY_PROTO_VERSION, decode_public_key,
                     exchange_epk_tcp, forward_secrecy_strict,
                     get_broadcast_addr, get_channel, get_local_ip, get_local_ipv4_networks,
                     get_netmask, identity_available,
                     is_usable_ip, my_public_key_b64, my_pp_version, my_x25519_public_b64,
                     prepare_listen_socket, require_signed_discovery, run_async, sign_discovery,
                     udp_broadcast_enabled, verify_discovery, allow_ip_roaming,
                     allow_broadcast_discovery, ignore_key_change)
from data import userdata as userdata

KINDS = ("hello", "ack", "bye")

# Jeda minimal antar baris log "paket ditolak" yang sama, supaya paket sampah /
# replay yang datang berulang tidak membanjiri konsol.
DROP_LOG_COOLDOWN = 30.0

# Jeda minimal antar broadcast hello 1x saat aplikasi dibuka kembali dari minimize/tray.
RESTORE_ANNOUNCE_COOLDOWN = 10.0


class DiscoveryService:
    def __init__(self, ctx, peers, on_pp_stale=None):
        """on_pp_stale(peer_id): dipanggil kalau peer menyiarkan versi foto profil
        yang berbeda dari yang kita punya (mis. dia baru ganti foto saat kita offline)."""
        self.ctx = ctx
        self.peers = peers
        self.peers.on_peer_admitted = self._notify_peer_admitted
        self._on_pp_stale = on_pp_stale
        self._drop_log_last = {}   # (alasan, kunci) -> waktu monotonic log terakhir
        self._drop_log_lock = threading.Lock()
        self._tx = None            # socket UDP khusus kirim
        self._rx = None            # socket UDP listener
        self._rx_gen = 0           # generasi listener: yang lama berhenti kalau generasinya sudah lewat
        self._sock_lock = threading.Lock()
        self._tx_errors = 0        # kegagalan kirim beruntun; banyak = socket kirim mungkin basi
        self._listen_warned = False

        # announce(): pemanggilan baru membatalkan sisa pengulangan yang lama
        self._announce_lock = threading.Lock()
        self._announce_gen = 0
        self._last_announce_at = None

        # Antrean ack berjeda: satu thread pengirim, bukan satu thread per hello.
        self._ack_cv = threading.Condition()
        self._ack_heap = []        # (waktu_kirim_monotonic, ip)
        self._ack_pending = set()  # ip yang sudah antre (tidak diantrekan dobel)
        # IP yang KITA undang sendiri lewat hello_to() (ip -> waktu kadaluarsa monotonic)
        self._invited_ips = {}
        self._invited_lock = threading.Lock()

    def start(self):
        self._open_tx()
        listening = self._start_listener()
        self.ctx.spawn(self._ack_loop)
        if listening:
            self.announce()

    def _close_socket(self, sock):
        if sock is None:
            return
        for action in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
            try:
                action()
            except OSError:
                pass
        self.ctx.unregister_socket(sock)

    def _open_tx(self):
        with self._sock_lock:
            self._close_socket(self._tx)
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self._tx = tx
            self._tx_errors = 0
            self.ctx.register_socket(tx)   # ditutup oleh ctx.shutdown()

    def _maybe_reopen_tx(self):
        with self._sock_lock:
            if self._tx_errors < 3:
                return
            self._close_socket(self._tx)
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self._tx = tx
            self._tx_errors = 0
            self.ctx.register_socket(tx)

    def _start_listener(self) -> bool:
        with self._sock_lock:
            self._rx_gen += 1
            gen = self._rx_gen
            self._close_socket(self._rx)   # membangunkan thread listener lama; ia berhenti sendiri
            self._rx = None
        initial_sock = self._bind_listener(gen)
        self.ctx.spawn(self._listen, gen, initial_sock)
        return initial_sock is not None

    def restart_sockets(self) -> bool:
        """Buat ulang socket UDP (kirim + dengar). Dipakai tombol Refresh / IP berubah:
        di Windows socket yang dibuat sebelum kabel/adapter putus-sambung bisa berhenti
        menerima paket. Return True kalau listener langsung berhasil bind."""
        if not self.ctx.running:
            return False
        self._open_tx()
        return self._start_listener()

    # ------------------------------------------------------------------
    # Mengirim
    def _payload(self, kind: str, ip=None, invited: bool = False) -> bytes:
        # Dibuat ULANG tiap dipakai (bukan disimpan) supaya kalau username
        # berubah saat runtime, paket berikutnya otomatis bawa nama baru, dan
        # timestamp + tanda tangannya selalu segar.
        fields = {
            "v": DISCOVERY_PROTO_VERSION,
            "type": "discovery",
            "kind": kind,
            "id": self.ctx.my_id,
            "username": self.ctx.username,
            "ip": ip or self.ctx.local_ip,
            "pp_ver": my_pp_version(),
        }
        if invited:
            # Tandai bahwa hello ini berasal dari invite link (unicast/VPN) agar penerima
            # ikut menandai pengirim dengan badge VPN. Ikut ditandatangani di bawah.
            fields["invited"] = True
        if identity_available():
            fields["pk"] = my_public_key_b64()
            xpk = my_x25519_public_b64()
            if xpk:
                fields["xpk"] = xpk   # kunci X25519 untuk enkripsi per-pasangan; ikut ditandatangani
            try:
                epk = get_channel().ephemeral.current_public_b64()
                if epk:
                    fields["epk"] = epk
            except Exception:
                pass
            fields["ts"] = int(time.time())
            fields["sig"] = sign_discovery(fields)   # menandatangani semua field di atas (termasuk kind)
        # Tanpa identitas (paket 'cryptography' tidak ada): paket tanpa sig dan tanpa xpk, jadi
        # tidak ada yang bisa berkomunikasi dengan kita. Facade.start() sudah memperingatkan user.
        return json.dumps(fields).encode("utf-8")

    def _sendto(self, payload: bytes, target_ip: str):
        with self._sock_lock:
            tx = self._tx
            if tx is None:
                return
            try:
                tx.sendto(payload, (target_ip, DISCOVERY_PORT))
                self._tx_errors = 0
            except OSError:
                self._tx_errors += 1

    def _source_ip_for(self, target_ip: str) -> str:
        """IP yang BENAR-BENAR jadi sumber paket kita ke `target_ip` (adapter yang dipilih OS: untuk
        tujuan di VPN itu IP VPN kita, bukan IP LAN). Peer membandingkan IP di paket dengan IP
        sumber, jadi yang kita tulis di paket harus yang ini. UDP connect() tidak mengirim apa pun."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((target_ip, DISCOVERY_PORT))
            ip = s.getsockname()[0]
        except OSError:
            return self.ctx.local_ip
        finally:
            s.close()
        return ip if is_usable_ip(ip) else self.ctx.local_ip

    def _remember_invited_ip(self, target_ip: str, ttl: float = 600.0):
        now = time.monotonic()
        with self._invited_lock:
            self._invited_ips[target_ip] = now + ttl
            if len(self._invited_ips) > 256:
                self._invited_ips = {ip: exp for ip, exp in self._invited_ips.items() if exp > now}

    def _is_locally_invited(self, sender_ip: str, peer_id: str) -> bool:
        now = time.monotonic()
        with self._invited_lock:
            exp = self._invited_ips.get(sender_ip)
            if exp is not None:
                if exp >= now:
                    return True
                self._invited_ips.pop(sender_ip, None)
        check_fn = getattr(self.peers, "is_expected_peer", None)
        return bool(check_fn and check_fn(peer_id))

    def hello_to(self, target_ip: str, invited: bool = True):
        """Kirim hello UNICAST ke satu IP (invite token / koneksi langsung, mis. lewat VPN) pada detik
        0 dan 2 supaya tahan paket UDP yang hilang. Tidak memblokir pemanggil."""
        if invited and target_ip:
            self._remember_invited_ip(target_ip)
        if self.ctx.running:
            run_async(self._hello_to_run, target_ip, invited)

    def _hello_to_run(self, target_ip: str, invited: bool = True):
        if not identity_available():
            return
        previous = 0.0
        for at in ANNOUNCE_DELAYS:
            if self.ctx.wait(at - previous):
                return
            self._sendto(self._payload("hello", ip=self._source_ip_for(target_ip), invited=invited), target_ip)
            previous = at

    def _network_ok(self) -> bool:
        """False kalau IP kita masih loopback (127.x): paket yang memuat IP itu PASTI ditolak
        peer (IP di paket != IP sumber), jadi tidak ada gunanya dikirim. Sekalian mencoba
        memperbaiki IP, karena IP dihitung sekali di awal dan bisa salah kalau jaringan
        belum siap saat app dinyalakan."""
        if is_usable_ip(self.ctx.local_ip):
            return True
        ip = get_local_ip()
        if not is_usable_ip(ip):
            return False
        self.ctx.update_network(ip, get_broadcast_addr(ip, get_netmask(ip)))
        return True

    def _broadcast_on_iface(self, payload: bytes, iface_ip: str, iface_bcast: str):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((iface_ip, 0))
            for target in {iface_bcast, "255.255.255.255"}:
                try:
                    s.sendto(payload, (target, DISCOVERY_PORT))
                except OSError:
                    pass
        except OSError:
            pass
        finally:
            s.close()

    def _broadcast(self, kind: str):
        if not udp_broadcast_enabled():
            return
        if not self._network_ok():
            return
        self._maybe_reopen_tx()   # kirim gagal beruntun: socket lama mungkin basi sesudah kabel putus-sambung
        nets = get_local_ipv4_networks()
        if nets:
            # Multi-NIC Windows: kirim terikat (bound) pada setiap adapter LAN agar tidak nyangkut di adapter virtual/VPN.
            for iface_ip, _mask, iface_bcast in nets:
                self._broadcast_on_iface(self._payload(kind, ip=iface_ip), iface_ip, iface_bcast)
        else:
            payload = self._payload(kind)
            for target in {self.ctx.broadcast_addr, "255.255.255.255"}:
                self._sendto(payload, target)

    def announce(self, *, repeat: bool = True):
        """Umumkan hello pada detik 0 dan 2, atau sekali saat listener pulih.
        Pemanggilan baru menggantikan pengulangan yang masih berjalan."""
        if not self.ctx.running:
            return
        with self._announce_lock:
            self._announce_gen += 1
            gen = self._announce_gen
            self._last_announce_at = time.monotonic()
        delays = ANNOUNCE_DELAYS if repeat else (0.0,)
        run_async(self._announce_run, gen, delays)

    def announce_on_restore(self, cooldown: float = RESTORE_ANNOUNCE_COOLDOWN) -> bool:
        """Umumkan hello UDP 1x saat jendela dibuka kembali dari minimize/tray.
        Dibatasi jeda minimal `cooldown` detik agar buka-tutup aplikasi tidak membanjiri jaringan."""
        if not self.ctx.running:
            return False
        now = time.monotonic()
        with self._announce_lock:
            if self._last_announce_at is not None and (now - self._last_announce_at) < cooldown:
                return False
            self._last_announce_at = now
            self._announce_gen += 1
            gen = self._announce_gen
        run_async(self._announce_run, gen, (0.0,))
        return True

    def _unicast_known_peers_hello(self):
        """Kirim hello unicast ke peer VPN yang sedang aktif (broadcast UDP tidak melewati tunnel VPN)."""
        if not self._network_ok():
            return
        for info in self.peers.snapshot().values():
            ip = info.get("ip")
            if (info.get("is_vpn") and ip and not info.get("blocked")
                    and info.get("status") != "offline"):
                self._sendto(
                    self._payload("hello", ip=self._source_ip_for(ip),
                                  invited=bool(info.get("invite_ip"))),
                    ip,
                )

    def _announce_run(self, gen: int, delays: tuple[float, ...]):
        previous = 0.0
        for at in delays:
            if self.ctx.wait(at - previous):
                return   # aplikasi dihentikan
            if gen != self._announce_gen:
                return   # digantikan announce() yang lebih baru
            self._broadcast("hello")
            self._unicast_known_peers_hello()
            previous = at

    def say_goodbye(self):
        """Umumkan 'aku keluar' (bye). Panggil SEBELUM ctx.shutdown(). Selain broadcast,
        dikirim unicast ke peer yang sedang Online supaya tetap sampai di jaringan yang
        meredam broadcast. Peer yang menerima dua kali tidak masalah (idempoten)."""
        with self._announce_lock:
            self._announce_gen += 1   # batalkan hello yang masih menunggu
        if not identity_available() or not self._network_ok():
            return
        self._broadcast("bye")
        for info in self.peers.snapshot().values():
            ip = info.get("ip")
            if info.get("status") == "online" and ip and not info.get("blocked"):
                self._sendto(self._payload("bye", ip=self._source_ip_for(ip)), ip)

    # ------------------------------------------------------------------
    # Ack berjeda
    def _schedule_ack(self, ip: str):
        due = time.monotonic() + random.uniform(0.0, ACK_MAX_DELAY)
        with self._ack_cv:
            if ip in self._ack_pending:
                return   # sudah ada ack yang menunggu giliran untuk IP ini
            self._ack_pending.add(ip)
            heapq.heappush(self._ack_heap, (due, ip))
            self._ack_cv.notify()

    def _ack_loop(self):
        while self.ctx.running:
            with self._ack_cv:
                if not self._ack_heap:
                    self._ack_cv.wait(1.0)   # bangun berkala supaya bisa cek ctx.running
                    continue
                due, ip = self._ack_heap[0]
                delay = due - time.monotonic()
                if delay > 0:
                    self._ack_cv.wait(min(delay, 1.0))
                    continue
                heapq.heappop(self._ack_heap)
                self._ack_pending.discard(ip)
            if self._network_ok():
                self._sendto(self._payload("ack", ip=self._source_ip_for(ip)), ip)

    # ------------------------------------------------------------------
    # Menerima
    def _bind_listener(self, gen: int):
        """Buat + bind socket listener. None kalau gagal bind atau sudah digantikan generasi baru."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            prepare_listen_socket(sock)
            sock.bind(("", DISCOVERY_PORT))
            sock.settimeout(1.0)  # supaya loop bisa cek ctx.running secara berkala
        except OSError as e:
            sock.close()
            if not self._listen_warned:   # sekali saja, bukan tiap percobaan ulang
                self._listen_warned = True
                userdata.log(f"[FATAL] Failed to bind discovery port {DISCOVERY_PORT}: {e}. The port may be in use by another "
                      "process, or another instance of the app is still running.")
            return None
        with self._sock_lock:
            if not self.ctx.running or gen != self._rx_gen:
                sock.close()
                return None
            self._rx = sock
            self.ctx.register_socket(sock)
            self._listen_warned = False
        return sock

    def _listen(self, gen: int, initial_sock=None):
        """Dengarkan paket discovery. TIDAK berhenti kalau socket error (mis. kabel putus):
        socket dibuat ulang, lalu kita umumkan hello supaya peer lain tahu kita sudah kembali.
        Berhenti hanya kalau app dihentikan atau generasinya digantikan restart_sockets()."""
        sock = initial_sock
        while self.ctx.running and gen == self._rx_gen:
            if sock is None:
                sock = self._bind_listener(gen)
                if sock is None:
                    if gen != self._rx_gen or self.ctx.wait(2.0):
                        return
                    continue
                if not self.ctx.running or gen != self._rx_gen:
                    return
                userdata.log("[INFO] Discovery listener recovered, announcing again.")
                self._open_tx()
                self.announce(repeat=False)
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except ConnectionResetError:
                # Windows: sendto() ke peer yang sudah mati memicu ICMP
                # "port unreachable" dan recvfrom berikutnya melempar ini.
                # Itu BUKAN alasan untuk mematikan listener.
                continue
            except OSError as e:
                if not self.ctx.running or gen != self._rx_gen:
                    return   # ditutup dengan sengaja (restart_sockets / shutdown)
                userdata.log(f"[WARN] Discovery listener error ({type(e).__name__}: {e}); the socket is being recreated.")
                self._close_socket(sock)
                sock = None
                if self.ctx.wait(1.0):
                    return
                continue
            try:
                self._handle_packet(data, addr)
            except Exception as e:
                userdata.log_exception(f"Discovery packet from {addr[0]} could not be processed", e, "WARN")

    # ------------------------------------------------------------------
    def _log_drop(self, reason: str, key: str, message: str):
        """Cetak alasan paket dibuang, maksimal sekali per DROP_LOG_COOLDOWN per (alasan, key)."""
        now = time.monotonic()
        slot = (reason, key)
        with self._drop_log_lock:
            last = self._drop_log_last.get(slot)
            if last is not None and now - last < DROP_LOG_COOLDOWN:
                return
            self._drop_log_last[slot] = now
            if len(self._drop_log_last) > 256:
                self._drop_log_last = {k: t for k, t in self._drop_log_last.items()
                                       if now - t < DROP_LOG_COOLDOWN}
        userdata.log(message)

    def _verified_key(self, packet: dict, peer_id: str, sender_ip: str):
        """Cek paket BERTANDA TANGAN: bentuk, umur, tanda tangan, lalu IP.
        Return (public key base64, ip_mismatch) kalau tanda tangan sah, atau None (paket
        harus dibuang). `ip_mismatch` True = IP di paket != IP asal DAN roaming dimatikan:
        paket tetap diteruskan ke registry.admit() HANYA supaya perubahan kunci identitas
        (TOFU) bisa terdeteksi dan diperingatkan; admit() lalu menolaknya tanpa mengubah
        state peer sedikit pun (IP tidak berpindah, tidak ada mark_seen)."""
        sig = packet["sig"]
        pk = packet.get("pk")

        # 1. Bentuk. (Kunci harus base64 kanonik 32 byte, supaya satu kunci hanya punya satu rupa string.)
        ts = packet.get("ts")
        if (not isinstance(sig, str) or decode_public_key(pk) is None
                or packet.get("v") not in (DISCOVERY_PROTO_VERSION, 4)
                or not isinstance(ts, int) or isinstance(ts, bool)):
            self._log_drop("malformed", sender_ip,
                           f"[SECURITY] Discovery packet from {sender_ip} is signed but malformed, dropped.")
            return None

        # 2. IP di paket (ikut ditandatangani) harus sama dengan IP asal. Ini yang membuat
        #    paket valid yang ditangkap lalu diputar ulang dari IP lain tidak berguna.
        #    Kecuali roaming diizinkan: IP asal yang dipakai, dan registry hanya memindahkan IP
        #    untuk paket yang lebih baru daripada paket terakhir peer itu (lihat PeerRegistry.admit).
        #    Kalau roaming OFF dan IP-nya beda, paket TIDAK langsung dibuang di sini: tanda tangannya
        #    dicek dulu (langkah 3-4), lalu admit() memutuskan. Kalau tidak, kunci baru yang mengaku
        #    id peer yang sudah dikenal tidak pernah sampai ke pengecekan TOFU dan user tidak diperingatkan.
        ip_mismatch = packet.get("ip") != sender_ip and not allow_ip_roaming()

        # 3. Umur paket (dua arah; murah, jadi sebelum verifikasi tanda tangan).
        skew = time.time() - ts
        if abs(skew) > DISCOVERY_MAX_SKEW:
            self._log_drop("skew", peer_id,
                           f"[SECURITY] Discovery packet from {sender_ip} (id {peer_id!r}) has a time difference of {skew:+.0f} seconds "
                           f"(limit {DISCOVERY_MAX_SKEW}), dropped. A replay, or the clocks of the two PCs are out of sync.")
            return None

        # 4. Tanda tangan, atas field MENTAH yang diterima (sebelum clean_str mengubah apa pun).
        fields = {k: v for k, v in packet.items() if k != "sig"}
        if not verify_discovery(fields, sig, pk):
            self._log_drop("sig", peer_id,
                           f"[SECURITY] Discovery signature from {sender_ip} (id {peer_id!r}) is invalid, dropped.")
            return None
        return pk, ip_mismatch

    def _handle_packet(self, data, addr):
        try:
            packet = json.loads(data.decode("utf-8"))
        except ValueError:
            return
        if not isinstance(packet, dict) or packet.get("type") != "discovery":
            return

        peer_id = packet.get("id")
        if not isinstance(peer_id, str) or not peer_id or len(peer_id) > MAX_ID_LEN:
            return
        if peer_id == self.ctx.my_id:
            return

        kind = packet.get("kind", "hello")   # tanpa kind = peer versi lama = hello
        if kind not in KINDS:
            return

        sender_ip = addr[0]

        # Tanpa field "sig" = peer versi lama (nasibnya diputuskan registry.admit:
        # diterima sebagai 'unverified' selama masa transisi, selain itu dibuang).
        # Ada "sig" tapi tidak lolos verifikasi = dibuang, tidak ada yang masuk registry.
        # `kind` ikut tanda tangan, jadi tidak bisa dibelokkan (hello -> bye) di jalan.
        pk = None
        ts = None
        xpk = None
        epk = None
        ip_mismatch = False
        if "sig" in packet:
            verified = self._verified_key(packet, peer_id, sender_ip)
            if verified is None:
                return
            pk, ip_mismatch = verified
            ts = packet["ts"]
            # xpk ikut tanda tangan, jadi sah kalau lolos di atas. Bentuk salah / tidak ada = peer
            # tetap dicatat tapi tidak bisa dipakai bertukar pesan (belum ada kunci enkripsi).
            xpk = packet.get("xpk")
            if decode_public_key(xpk) is None:
                xpk = None
            cand_epk = packet.get("epk")
            if decode_public_key(cand_epk) is not None:
                epk = cand_epk

        if kind == "bye":
            if ip_mismatch:
                # bye dari IP yang tidak cocok dengan isi paket (replay dari PC lain): tidak dipercaya.
                self._log_drop("ip", peer_id,
                               f"[SECURITY] 'bye' from {sender_ip} claims IP {packet.get('ip')!r} "
                               f"(id {peer_id!r}), ignored.")
                return
            self._handle_bye(peer_id, sender_ip, pk, ts)
            return

        username = clean_str(packet.get("username"), MAX_NAME_LEN) or "Unknown"
        pp_ver = packet.get("pp_ver")
        pp_ver = clean_str(pp_ver, 40) if isinstance(pp_ver, str) else None

        # Jika 'Allow search my peer from broadcast' OFF, JANGAN percaya flag "invited": true dari
        # pengirim tak dikenal: hanya terima peer yang sudah dikenal atau benar-benar kita undang.
        locally_invited = self._is_locally_invited(sender_ip, peer_id)
        already_known = self.peers.get(peer_id) is not None
        if not allow_broadcast_discovery() and not (already_known or locally_invited):
            self._log_drop("broadcast_hidden", sender_ip,
                           f"[INFO] Discovery from unknown peer {peer_id!r} ({sender_ip}) ignored: "
                           "allow_broadcast_discovery is off.")
            return

        # Blokir -> TOFU -> urutan waktu -> mark_seen, satu operasi atomik di registry.
        invited = (kind == "hello" and packet.get("invited") is True and pk is not None)
        result = self.peers.admit(peer_id, username, sender_ip, pp_ver=pp_ver, pk=pk, ts=ts,
                                  require_signed=require_signed_discovery(), xpk=xpk,
                                  roaming=allow_ip_roaming(), ip_mismatch=ip_mismatch,
                                  invited=invited, epk=epk, fs_strict=forward_secrecy_strict(),
                                  ignore_key_change=ignore_key_change())
        verdict = result.verdict
        if verdict == "blocked":
            return   # sengaja diam: jangan spam konsol/UI untuk peer yang sudah diblokir user
        if verdict == "fs_downgrade":
            self._log_drop("fs_downgrade", peer_id,
                           f"[SECURITY] Peer {peer_id!r} at {sender_ip} previously used Forward Secrecy "
                           "but sent discovery without epk while Forward Secrecy is required.")
            if result.notify:
                self.ctx.emit_security("fs_downgrade", peer_id, username)
            return
        if verdict == "conflict":
            if result.notify:
                self.ctx.emit_security("key_changed", peer_id, username)
            return
        if verdict == "ip_changed":
            # Roaming OFF: peer dikenal (kunci sama) muncul dari IP lain. IP tersimpan tidak
            # dipindah; user diminta menerima / memblokir lewat dialog Security Warning.
            self._log_drop("ip_changed", peer_id,
                           f"[SECURITY] Peer {peer_id!r} appeared from a new IP {sender_ip} while IP roaming is off; "
                           "waiting for the user's decision.")
            if result.notify:
                self.ctx.emit_security("ip_changed", peer_id, username)
            return
        if verdict == "ip_mismatch":
            # Kunci sama dengan yang tersimpan (atau peer belum dikenal), tapi IP di paket != IP asal
            # dan roaming OFF: dibuang seperti sebelumnya. Perubahan KUNCI sudah ditangani di atas.
            self._log_drop("ip", peer_id,
                           f"[SECURITY] Discovery packet from {sender_ip} claims IP {packet.get('ip')!r} "
                           f"(id {peer_id!r}), dropped. If a legitimate peer keeps being rejected, check for a VPN/virtual adapter on its PC.")
            return
        if verdict == "group_key_mismatch":
            self._log_drop("group_key_mismatch", peer_id,
                           f"[SECURITY] The key for id {peer_id!r} from {sender_ip} does not match the fingerprint "
                           "vouched for at invitation time (trusted group member or invite token); packet dropped.")
            if result.notify:
                self.ctx.emit_security("group_key_mismatch", peer_id, username)
            return
        if verdict == "downgrade":
            self._log_drop("downgrade", peer_id,
                           f"[SECURITY] Unsigned packet from {sender_ip} uses id {peer_id!r}, which already "
                           "has a stored key, dropped.")
            return
        if verdict == "unsigned_rejected":
            self._log_drop("unsigned", sender_ip,
                           f"[INFO] Unsigned discovery packet from {sender_ip} rejected "
                           "(require_signed_discovery is on). That peer needs to update the app.")
            return
        if verdict == "limited":
            self._log_drop("limited", sender_ip,
                           f"[SECURITY] New peer from {sender_ip} (id {peer_id!r}) rejected: too many new ids "
                           "in a short time from this IP / in total, or the peer list is full.")
            return
        if verdict == "stale":
            self._log_drop("stale", peer_id,
                           f"[SECURITY] Discovery packet from {sender_ip} (id {peer_id!r}) is older than the last packet "
                           "from that peer, dropped. A replay, or the peer's PC clock went backwards.")
            return

        if result.was_offline and epk is None and self.peers.can_probe_epk(peer_id):
            run_async(self._probe_epk_once, peer_id, sender_ip)

        self.peers.publish_admission(peer_id, result)
        self.ctx.note_peer_activity(peer_id, mark_online=False)

        # hello dibalas ack (berjeda acak); ack TIDAK dibalas.
        # Jika 'Allow search my peer from broadcast' OFF, hanya balas peer dikenal / yang kita undang.
        if kind == "hello" and (allow_broadcast_discovery() or already_known or locally_invited):
            self._schedule_ack(sender_ip)

        # Foto profil peer berubah (atau belum pernah kita terima)? Minta ulang.
        if pp_ver and self._on_pp_stale and pp_ver != result.info.get("pp_ver_have"):
            self._on_pp_stale(peer_id)

    def _notify_peer_admitted(self, peer_id: str, result):
        callbacks = self.ctx.callbacks
        try:
            if result.is_new:
                if callbacks.on_peer_found:
                    callbacks.on_peer_found(peer_id, result.info)
            elif callbacks.on_peer_status_changed:
                callbacks.on_peer_status_changed(peer_id, "online")
        except Exception as e:
            userdata.log_exception(f"Peer discovery callback failed for {peer_id!r}", e, "ERROR")

    def _probe_epk_once(self, peer_id: str, ip: str):
        """Single negative-cached TCP epk probe when an epk-capable peer transitions Offline -> Online."""
        if not self.peers.can_probe_epk(peer_id):
            return
        if not exchange_epk_tcp(ip, peer_id=peer_id, timeout=2.5):
            self.peers.mark_epk_probe_failed(peer_id)

    def _handle_bye(self, peer_id: str, sender_ip: str, pk, ts):
        if pk is None:
            # bye tanpa tanda tangan bisa dipalsukan siapa saja di LAN: diabaikan.
            self._log_drop("unsigned_bye", sender_ip,
                           f"[SECURITY] Unsigned 'bye' from {sender_ip} (id {peer_id!r}) ignored.")
            return
        if not self.peers.depart(peer_id, pk, ts):
            return   # tidak dikenal / diblokir / kunci beda / lebih lama dari paket terakhir / sudah offline
        self.peers.save()
        callback = self.ctx.callbacks.on_peer_left
        if callback:
            try:
                callback(peer_id)
            except Exception as e:
                userdata.log_exception("Callback on_peer_left error", e, "ERROR")
