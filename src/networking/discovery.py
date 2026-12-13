"""DiscoveryService: pengumuman UDP (hello / ack / bye), bukan siaran berkala.

Jenis paket (field `kind`, ikut ditandatangani Ed25519):
  hello  "aku online". Dikirim lewat announce() pada detik 0, 1, dan 3. Penerima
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
import ipaddress
import json
import random
import socket
import threading
import time

from .sanitize import MAX_ID_LEN, MAX_NAME_LEN, clean_str
from .shared import (ACK_MAX_DELAY, ANNOUNCE_DELAYS, DISCOVERY_MAX_SKEW, DISCOVERY_PORT,
                     DISCOVERY_PROTO_VERSION, SWEEP_MAX_HOSTS, decode_public_key,
                     get_broadcast_addr, get_local_ip, get_netmask, identity_available,
                     is_usable_ip, my_public_key_b64, my_pp_version, my_x25519_public_b64,
                     prepare_listen_socket, require_signed_discovery, run_async, sign_discovery,
                     udp_broadcast_enabled, verify_discovery, allow_ip_roaming)
from data import userdata as userdata

KINDS = ("hello", "ack", "bye")

# Jeda minimal antar baris log "paket ditolak" yang sama, supaya paket sampah /
# replay yang datang berulang tidak membanjiri konsol.
DROP_LOG_COOLDOWN = 30.0


class DiscoveryService:
    def __init__(self, ctx, peers, on_pp_stale=None):
        """on_pp_stale(peer_id): dipanggil kalau peer menyiarkan versi foto profil
        yang berbeda dari yang kita punya (mis. dia baru ganti foto saat kita offline)."""
        self.ctx = ctx
        self.peers = peers
        self._on_pp_stale = on_pp_stale
        self._drop_log_last = {}   # (alasan, kunci) -> waktu monotonic log terakhir
        self._tx = None            # socket UDP khusus kirim
        self._rx = None            # socket UDP listener
        self._rx_gen = 0           # generasi listener: yang lama berhenti kalau generasinya sudah lewat
        self._sock_lock = threading.Lock()
        self._tx_errors = 0        # kegagalan kirim beruntun; banyak = socket kirim mungkin basi
        self._listen_warned = False

        # announce(): pemanggilan baru membatalkan sisa pengulangan yang lama
        self._announce_lock = threading.Lock()
        self._announce_gen = 0

        # Antrean ack berjeda: satu thread pengirim, bukan satu thread per hello.
        self._ack_cv = threading.Condition()
        self._ack_heap = []        # (waktu_kirim_monotonic, ip)
        self._ack_pending = set()  # ip yang sudah antre (tidak diantrekan dobel)

    def start(self):
        self._open_tx()
        self._start_listener()
        self.ctx.spawn(self._ack_loop)
        self.announce()

    def _close_socket(self, sock):
        if sock is None:
            return
        for action in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
            try:
                action()
            except OSError:
                pass
        try:
            self.ctx.sockets.remove(sock)
        except ValueError:
            pass

    def _open_tx(self):
        with self._sock_lock:
            self._close_socket(self._tx)
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self._tx = tx
            self.ctx.register_socket(tx)   # ditutup oleh ctx.shutdown()

    def _start_listener(self):
        with self._sock_lock:
            self._rx_gen += 1
            gen = self._rx_gen
            self._close_socket(self._rx)   # membangunkan thread listener lama; ia berhenti sendiri
            self._rx = None
        self.ctx.spawn(self._listen, gen)

    def restart_sockets(self):
        """Buat ulang socket UDP (kirim + dengar). Dipakai tombol Refresh / IP berubah:
        di Windows socket yang dibuat sebelum kabel/adapter putus-sambung bisa berhenti
        menerima paket, dan hanya restart app yang memperbaikinya."""
        if not self.ctx.running:
            return
        self._open_tx()
        self._start_listener()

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
            fields["ts"] = int(time.time())
            fields["sig"] = sign_discovery(fields)   # menandatangani semua field di atas (termasuk kind)
        # Tanpa identitas (paket 'cryptography' tidak ada): paket tanpa sig dan tanpa xpk, jadi
        # tidak ada yang bisa berkomunikasi dengan kita. Facade.start() sudah memperingatkan user.
        return json.dumps(fields).encode("utf-8")

    def _sendto(self, payload: bytes, target_ip: str):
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

    def hello_to(self, target_ip: str):
        """Kirim hello UNICAST ke satu IP (invite token / koneksi langsung, mis. lewat VPN) pada detik
        0, 1, dan 3 supaya tahan paket UDP yang hilang. Tidak memblokir pemanggil."""
        if self.ctx.running:
            run_async(self._hello_to_run, target_ip)

    def _hello_to_run(self, target_ip: str):
        if not identity_available():
            return
        previous = 0.0
        for at in ANNOUNCE_DELAYS:
            if self.ctx.wait(at - previous):
                return
            self._sendto(self._payload("hello", ip=self._source_ip_for(target_ip), invited=True), target_ip)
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

    def _broadcast(self, kind: str):
        if not udp_broadcast_enabled():
            return
        if not self._network_ok():
            return
        if self._tx_errors >= 3:
            self._open_tx()   # kirim gagal beruntun: socket lama mungkin basi sesudah kabel putus-sambung
            self._tx_errors = 0
        payload = self._payload(kind)
        # Alamat broadcast subnet + broadcast umum (jaga-jaga netmask salah terdeteksi).
        for target in {self.ctx.broadcast_addr, "255.255.255.255"}:
            self._sendto(payload, target)

    def announce(self):
        """Umumkan 'aku online' (hello) pada detik 0, 1, dan 3. Aman dipanggil berulang
        (ganti nama, ganti foto, jaringan berubah): pemanggilan baru menggantikan
        pengulangan yang masih berjalan. Tidak memblokir pemanggil."""
        if not self.ctx.running:
            return
        with self._announce_lock:
            self._announce_gen += 1
            gen = self._announce_gen
        run_async(self._announce_run, gen)

    def _unicast_vpn_hello(self):
        """Kirim hello unicast satu per satu ke peer VPN (broadcast UDP tidak melewati tunnel VPN)."""
        if not self._network_ok():
            return
        for info in self.peers.view().values():
            ip = info.get("ip")
            if (info.get("is_vpn") and ip and not info.get("blocked")
                    and info.get("status") != "offline"):
                self._sendto(
                    self._payload("hello", ip=self._source_ip_for(ip),
                                  invited=bool(info.get("invite_ip"))),
                    ip,
                )

    def _announce_run(self, gen: int):
        previous = 0.0
        for at in ANNOUNCE_DELAYS:
            if self.ctx.wait(at - previous):
                return   # aplikasi dihentikan
            if gen != self._announce_gen:
                return   # digantikan announce() yang lebih baru
            self._broadcast("hello")
            self._unicast_vpn_hello()
            previous = at

    def say_goodbye(self):
        """Umumkan 'aku keluar' (bye). Panggil SEBELUM ctx.shutdown(). Selain broadcast,
        dikirim unicast ke peer yang sedang Online supaya tetap sampai di jaringan yang
        meredam broadcast. Peer yang menerima dua kali tidak masalah (idempoten)."""
        if identity_available() and self._network_ok():
            # bye tanpa tanda tangan akan diabaikan penerima, jadi tidak ada gunanya dikirim.
            self._broadcast("bye")
            payload = self._payload("bye")
            for info in self.peers.snapshot().values():
                if info.get("status") == "online" and info.get("ip") and not info.get("blocked"):
                    self._sendto(payload, info["ip"])
        with self._announce_lock:
            self._announce_gen += 1   # batalkan hello yang masih menunggu

    # ------------------------------------------------------------------
    # Sapuan unicast
    def _sweep_targets(self) -> list:
        """Semua host di subnet kita (selain kita sendiri). Subnet lebih besar dari
        SWEEP_MAX_HOSTS dipotong menjadi blok /22 yang memuat IP kita."""
        ip = self.ctx.local_ip
        try:
            net = ipaddress.ip_interface(f"{ip}/{get_netmask(ip)}").network
            if net.num_addresses - 2 > SWEEP_MAX_HOSTS:
                net = ipaddress.ip_interface(f"{ip}/22").network
            return [str(h) for h in net.hosts() if str(h) != ip]
        except ValueError:
            return []

    def sweep(self):
        """Kirim hello UNICAST ke setiap host di subnet. Cadangan untuk jaringan/adapter yang
        broadcast-nya tidak sampai (mis. sesudah kabel putus-sambung): unicast tetap sampai.
        Peer yang hidup membalas ack seperti biasa. Tidak memblokir pemanggil."""
        if self.ctx.running:
            run_async(self._sweep_run)

    def _sweep_run(self):
        if not self._network_ok():
            return
        payload = self._payload("hello")   # satu paket bertanda tangan untuk semua tujuan
        for i, target in enumerate(self._sweep_targets()):
            if i % 64 == 63 and self.ctx.wait(0.01):   # jeda kecil supaya tidak sekali semprot
                return
            self._sendto(payload, target)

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
            if gen != self._rx_gen:      # sudah digantikan listener yang lebih baru
                sock.close()
                return None
            self._rx = sock
        self.ctx.register_socket(sock)
        self._listen_warned = False
        return sock

    def _listen(self, gen: int):
        """Dengarkan paket discovery. TIDAK berhenti kalau socket error (mis. kabel putus):
        socket dibuat ulang, lalu kita umumkan hello supaya peer lain tahu kita sudah kembali.
        Berhenti hanya kalau app dihentikan atau generasinya digantikan restart_sockets()."""
        sock = None
        recovered = False   # True = bind ini adalah pemulihan sesudah socket mati
        while self.ctx.running and gen == self._rx_gen:
            if sock is None:
                sock = self._bind_listener(gen)
                if sock is None:
                    if gen != self._rx_gen or self.ctx.wait(2.0):
                        return
                    continue
                if recovered:
                    userdata.log("[INFO] Discovery listener recovered, announcing again.")
                    self._open_tx()
                    self.announce()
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
                recovered = True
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
                or packet.get("v") != DISCOVERY_PROTO_VERSION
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

        # Blokir -> TOFU -> urutan waktu -> mark_seen, satu operasi atomik di registry.
        invited = (kind == "hello" and packet.get("invited") is True and pk is not None)
        result = self.peers.admit(peer_id, username, sender_ip, pp_ver=pp_ver, pk=pk, ts=ts,
                                  require_signed=require_signed_discovery(), xpk=xpk,
                                  roaming=allow_ip_roaming(), ip_mismatch=ip_mismatch,
                                  invited=invited)
        verdict = result.verdict
        if verdict == "blocked":
            return   # sengaja diam: jangan spam konsol/UI untuk peer yang sudah diblokir user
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

        info, is_new, was_offline, changed = result.info, result.is_new, result.was_offline, result.changed

        # Simpan ke disk hanya kalau ada yang berubah (bukan tiap paket).
        if changed:
            # Kontak pertama = kunci baru dipin (TOFU): tulis langsung. Selebihnya debounce.
            self.peers.save(immediate=is_new)

        callbacks = self.ctx.callbacks
        if is_new:
            if callbacks.on_peer_found:
                callbacks.on_peer_found(peer_id, info)
        elif was_offline:
            if callbacks.on_peer_status_changed:
                callbacks.on_peer_status_changed(peer_id, "online")
        elif changed and callbacks.on_peer_status_changed:
            # Peer yang sudah dikenal berganti nama/IP/foto: beri tahu UI supaya daftar peer dan
            # header chat yang sedang terbuka ikut diperbarui tanpa menunggu chat dibuka ulang.
            callbacks.on_peer_status_changed(peer_id, "online")

        # hello dibalas ack (berjeda acak); ack TIDAK dibalas.
        if kind == "hello":
            self._schedule_ack(sender_ip)

        # Foto profil peer berubah (atau belum pernah kita terima)? Minta ulang.
        if pp_ver and self._on_pp_stale and pp_ver != info.get("pp_ver_have"):
            self._on_pp_stale(peer_id)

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
