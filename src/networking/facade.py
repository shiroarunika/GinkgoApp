"""LANMessenger: satu pintu masuk untuk semua layanan jaringan.

Class ini TIDAK berisi logika protokol. Tugasnya hanya:
  - membuat state bersama (context, callbacks, registry peer) dan semua service
  - menyambungkan penanganan tipe paket antar service
  - meneruskan API publik ke service yang tepat

API publik sama dengan networking.py versi lama, termasuk atribut callback
(`messenger.on_group_invite = fn`, dst.) yang bisa dipasang SETELAH objek dibuat.
"""
import threading
import time

from .calls import CallService
from .context import CALLBACK_NAMES, Callbacks, NodeContext
from .discovery import DiscoveryService
from .file_transfer import FileTransferService
from .groups import GroupService
from .messaging import MessageService
from .peers import PeerRegistry
from .polls import PollService
from .reactions import ReactionService
from .presence import PresenceService
from .cipher import SecureChannel
from .shared import (INVITE_FP_SOURCE, NET_WATCH_INTERVAL, PEERS_FILE, set_channel,
                     check_ports_available, exchange_epk_tcp, forward_secrecy_strict,
                     get_broadcast_addr, get_local_ip, get_netmask,
                     fingerprint_hex, identity_available, identity_error, is_any_local_lan_ip,
                     is_usable_ip, make_invite_token,
                     my_public_key_b64, parse_fingerprint, parse_invite_token, run_async)

from config import reader as configreader
from data import userdata as userdata


class LANMessenger:
    def __init__(self, username: str, on_peer_found=None, on_peer_left=None,
                 on_message=None, on_file_received=None, **other_callbacks):
        self.callbacks = Callbacks(
            on_peer_found=on_peer_found, on_peer_left=on_peer_left,
            on_message=on_message, on_file_received=on_file_received,
            **other_callbacks,
        )

        local_ip = get_local_ip()
        self.ctx = NodeContext(
            username=username,
            my_id=configreader.my_uuid,
            local_ip=local_ip,
            broadcast_addr=get_broadcast_addr(local_ip, get_netmask(local_ip)),
            callbacks=self.callbacks,
        )

        userdata.ensure_dirs()

        # State bersama + service (masing-masing dibuat SEKALI)
        self._lan_mask = None             # (local_ip, netmask) terakhir; netmask dihitung sekali per IP
        self.registry = PeerRegistry(PEERS_FILE)
        self.registry.lan_provider = self._lan_info     # dasar penentuan peer VPN (peers.py: view)
        self.registry._presence.all_lan_provider = is_any_local_lan_ip
        # Enkripsi per pasangan peer (X25519 + HKDF + ChaCha20-Poly1305), dipakai semua service
        self.channel = SecureChannel(self.ctx.my_id, self.registry, strict_fs_fn=forward_secrecy_strict)
        set_channel(self.channel)
        self.files = FileTransferService(self.ctx, self.registry)
        self.discovery = DiscoveryService(self.ctx, self.registry, on_pp_stale=self.files.request_pp_if_stale)
        self.messaging = MessageService(self.ctx, self.registry)
        self.presence = PresenceService(self.ctx, self.registry)  # mode darurat: online = IP membalas
        self.ctx.on_peer_activity = self.presence.note_activity
        self.groups = GroupService(self.ctx, self.registry, self.messaging)
        self.polls = PollService(self.ctx, self.messaging)
        self.reactions = ReactionService(self.ctx, self.messaging)
        self.calls = CallService(self.ctx, self.registry)         # telepon suara (networking/calls.py)
        self._net_state = None            # IP terakhir yang teramati; None = jaringan mati
        self._net_lock = threading.Lock()
        self._net_changed_at = 0.0        # waktu (epoch) jaringan KITA terakhir putus / kembali / ganti

        # Listener pesan adalah pintu masuk semua paket kontrol; service lain
        # mendaftarkan tipe paket miliknya ke sana.
        for msg_type, handler in self.files.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.presence.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.groups.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.reactions.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.polls.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)
        for msg_type, handler in self.calls.message_handlers().items():
            self.messaging.register_handler(msg_type, handler)



    # ------------------------------------------------------------------
    # Atribut kompatibilitas dengan versi lama
    @property
    def username(self) -> str:
        return self.ctx.username

    @username.setter
    def username(self, value: str):
        self.ctx.username = value

    @property
    def my_id(self):
        return self.ctx.my_id

    @property
    def local_ip(self) -> str:
        """IP lokal kita; \"\" kalau belum ada IP yang layak dipakai."""
        return self.ctx.local_ip if is_usable_ip(self.ctx.local_ip) else ""

    @property
    def broadcast_addr(self) -> str:
        return self.ctx.broadcast_addr

    @property
    def peers(self) -> dict:
        """Dict peer asli (pakai bersama `peers_lock` kalau mengiterasinya)."""
        return self.registry.peers

    @property
    def peers_lock(self):
        return self.registry.lock

    @property
    def group_lookup(self):
        """Fungsi (group_id -> info grup atau None) yang dipasang UI; dipakai untuk
        memeriksa keanggotaan sebelum menerima tawaran file grup."""
        return self.ctx.group_lookup

    @group_lookup.setter
    def group_lookup(self, fn):
        self.ctx.group_lookup = fn

    @property
    def group_snapshot(self):
        """Fungsi (() -> {group_id: [peer_id, ...]}) yang dipasang UI; dipakai pemeriksaan
        keanggotaan grup berkala."""
        return self.ctx.group_snapshot

    @group_snapshot.setter
    def group_snapshot(self, fn):
        self.ctx.group_snapshot = fn

    # ------------------------------------------------------------------
    # Siklus hidup
    def start(self) -> list:
        """Jalankan semua layanan. Return daftar error port (kosong = aman)."""
        if self.ctx.running:
            return []
        self.ctx.begin()
        errors = check_ports_available()
        if not identity_available() or not self.channel.available():
            # Jangan diam-diam: tanpa identitas tidak ada tanda tangan discovery dan tidak ada kunci
            # enkripsi, jadi tidak ada peer yang bisa bertukar pesan dengan kita.
            errors.append("The Ed25519/X25519 identity is inactive; messages and files CANNOT be "
                          f"encrypted, so nothing will be sent or received: {identity_error()}")
        self._net_state = self._current_ip()
        self.discovery.start()
        self.messaging.start()
        self.files.start()
        self.presence.start()
        self.groups.start()
        self.ctx.spawn(self._net_watch)
        return errors

    def stop(self):
        try:
            self.calls.stop()               # panggilan yang berjalan diakhiri dan lawan diberi tahu, sebelum jaringan mati
        except Exception as e:
            userdata.log_exception("ending the call failed", e, "WARN")
        try:
            self.discovery.say_goodbye()   # HARUS sebelum ctx.shutdown(): socket kirim masih hidup
        except Exception as e:
            userdata.log_exception("say_goodbye failed", e, "WARN")
        self.ctx.shutdown()
        self.messaging.stop()
        self.groups.stop()
        self.files.stop()
        self.registry.flush()    # tulis perubahan yang masih menunggu debounce

    # ------------------------------------------------------------------
    # Telepon suara (lihat networking/calls.py)
    def start_call(self, peer_id):
        """-> (call_id, "") atau (None, alasan)."""
        return self.calls.start_call(peer_id)

    def accept_call(self, call_id):
        return self.calls.accept_call(call_id)

    def reject_call(self, call_id):
        self.calls.reject_call(call_id)

    def hang_up_call(self, call_id=None):
        self.calls.hang_up(call_id)

    def start_screen_share(self, codec: int, width: int, height: int, fps: int,
                           has_audio: bool = False, audio_rate: int = 48000, audio_channels: int = 2):
        return self.calls.start_screen_share(codec, width, height, fps, has_audio, audio_rate, audio_channels)

    def stop_screen_share(self, notify: bool = True):
        self.calls.stop_screen_share(notify=notify)

    def stop_incoming_screen(self):
        self.calls.stop_incoming_screen()

    def announce(self):
        """Umumkan hello (detik 0 dan 2). Dipakai sesudah ganti nama/foto atau IP berubah."""
        self.discovery.announce()

    # ------------------------------------------------------------------
    # Jaringan berubah (kabel putus-sambung, ganti Wi-Fi, DHCP baru)
    def _current_ip(self):
        """IP LAN sekarang, atau None kalau jaringan mati (loopback / tidak ada)."""
        ip = get_local_ip()
        return ip if is_usable_ip(ip) else None

    def _check_network_change(self) -> bool:
        """Bandingkan IP sekarang dengan yang terakhir teramati. Kalau jaringan baru KEMBALI
        (termasuk dengan IP yang sama) atau IP/broadcast berubah: perbarui IP, buat ulang socket
        UDP, lalu umumkan hello. True kalau itu terjadi.
        Tanpa ini PC yang kabelnya baru disambung tetap memakai IP/socket lama: paketnya ditolak
        peer atau tidak pernah diterima, dan hanya restart app yang memperbaiki."""
        with self._net_lock:
            ip = self._current_ip()
            previous, self._net_state = self._net_state, ip
            if ip != previous:
                self._net_changed_at = time.time()   # sebelum callback: UI langsung melihat nilai baru
            if previous is not None and ip != previous:
                # Jaringan putus atau berpindah: grup tidak boleh bertahan (anggota lain sudah
                # menganggap kita keluar). Dipanggil di bawah lock hanya untuk menjaga urutan;
                # callback-nya sendiri hanya melempar sinyal ke UI.
                callback = self.callbacks.on_network_lost
                if callback:
                    try:
                        callback()
                    except Exception as e:
                        userdata.log_exception("Callback on_network_lost error", e, "ERROR")
            if ip is None:
                return False   # jaringan mati: tunggu sampai kembali
            broadcast = get_broadcast_addr(ip, get_netmask(ip))
            if (ip == previous and ip == self.ctx.local_ip
                    and broadcast == self.ctx.broadcast_addr):
                return False
            self.ctx.update_network(ip, broadcast)
        self.channel.ephemeral.rotate()
        if self.discovery.restart_sockets():
            self.discovery.announce()
        return True

    def _net_watch(self):
        """Thread latar: cek perubahan jaringan tiap NET_WATCH_INTERVAL detik (murah: UDP connect
        tidak mengirim paket) dan rotasi berkala Forward Secrecy tiap 1 jam (tanpa broadcast UDP berkala)."""
        while not self.ctx.wait(NET_WATCH_INTERVAL):
            try:
                self._check_network_change()
                if self.channel.ephemeral.maybe_rotate():
                    userdata.log("[INFO] Forward Secrecy ephemeral key rotated (1h interval).")
            except Exception as e:
                userdata.log_exception("Network monitor failed", e, "WARN")

    def refresh_network(self) -> bool:
        """Segarkan jaringan (dipakai saat jendela fokus). True kalau ada perubahan dan sudah diumumkan."""
        return self._check_network_change()

    def refresh_discovery(self):
        run_async(self._refresh_discovery)

    def _refresh_discovery(self):
        try:
            net_changed = False
            with self._net_lock:
                self._lan_mask = None
                ip = self._current_ip()
                previous, self._net_state = self._net_state, ip
                if ip != previous:
                    self._net_changed_at = time.time()
                    net_changed = True
                if previous is not None and ip != previous:
                    callback = self.callbacks.on_network_lost
                    if callback:
                        try:
                            callback()
                        except Exception as e:
                            userdata.log_exception("Callback on_network_lost error", e, "ERROR")
                if ip is not None:
                    self.ctx.update_network(ip, get_broadcast_addr(ip, get_netmask(ip)))
            if net_changed and ip is not None:
                self.channel.ephemeral.rotate()
            if self.discovery.restart_sockets():
                self.discovery.announce()
        except Exception as e:
            userdata.log_exception("Discovery refresh failed", e, "WARN")

    def on_app_focused(self):
        """Jendela kembali aktif: segarkan jaringan, lalu cek ulang peer aktif.
        Di thread latar supaya UI tidak tertahan."""
        run_async(self._on_app_focused)

    def announce_on_restore(self) -> bool:
        """Kirim UDP broadcast hello 1x saat dibuka dari minimize/tray (jeda 10 detik)."""
        return self.discovery.announce_on_restore()

    def _on_app_focused(self):
        try:
            self.refresh_network()
            self.presence.recheck_active()
        except Exception as e:
            userdata.log_exception("on_app_focused failed", e, "WARN")

    def trust_new_key(self, peer_id: str, fingerprint: str) -> bool:
        """Percayai kunci baru (pending) milik peer.
        Dipanggil UI setelah user menyetujui dialog security_event -> key_changed.
        `fingerprint` = sidik jari kunci pending yang TADI DITAMPILKAN ke user
        (dari get_key_info()["pending_fingerprint"]); kalau pending sudah berubah
        atau hilang, tidak ada yang dipercaya dan return False."""
        if not self.registry.promote_pending(peer_id, fingerprint):
            return False
        self.registry.save(immediate=True)   # keputusan user: jangan menunggu debounce
        return True

    def verify_peer_key(self, peer_id: str, text: str) -> str:
        """Verifikasi kunci peer lewat sidik jari dari jalur lain (lihat PeerRegistry.verify_key).
        `text` boleh sidik jari berformat apa pun, public key, atau invite token; "invalid" kalau
        tidak terbaca. Keputusan langsung disimpan."""
        fp_hex = parse_fingerprint(text)
        if not fp_hex:
            return "invalid"
        verdict = self.registry.verify_key(peer_id, fp_hex)
        if verdict in ("trusted_new_key", "unblocked", "verified", "matches_old_key"):
            self.registry.save(immediate=True)
        return verdict

    def make_invite_token(self, ip: str) -> str:
        """Token undangan untuk kita: ginkgo://<ip>|<id kita>|<sidik jari kunci kita>. `ip` = alamat
        yang dipakai rekan untuk menjangkau kita (mis. IP VPN). "" kalau identitas belum aktif atau
        `ip` tidak valid."""
        if not identity_available():
            return ""
        token = make_invite_token((ip or "").strip(), self.ctx.my_id, fingerprint_hex(my_public_key_b64()))
        return token if parse_invite_token(token) is not None else ""

    def connect_with_token(self, text: str):
        """Sambungkan lewat invite token rekan: catat sidik jari kunci yang DIHARAPKAN lebih dulu
        (expect_fingerprints), baru kirim hello unicast ke IP-nya. Kunci lain yang mengaku id itu
        (mis. MITM di jalur VPN) ditolak sejak paket pertama. Return (status, detail):
        "invalid" | "self" | "no_identity" | "blocked" | "fingerprint_conflict" | "sent"."""
        token = parse_invite_token(text)
        if token is None:
            return "invalid", ""
        if token["id"] == self.ctx.my_id:
            return "self", ""
        if not identity_available():
            return "no_identity", ""
        known = self.registry.get(token["id"]) or {}
        name = known.get("username") or token["id"][:8]
        if known.get("blocked"):
            return "blocked", name
        mismatches = self.registry.expect_fingerprints(INVITE_FP_SOURCE, {token["id"]: token["fp"]})
        if mismatches:
            return "fingerprint_conflict", name     # kunci yang sudah kita percayai beda dari token
        if self.registry.mark_invited(token["id"], token["ip"]):
            callback = self.callbacks.on_peer_status_changed       # badge VPN peer yang sudah dikenal berubah
            if callback:
                try:
                    callback(token["id"], known.get("status") or "unknown")
                except Exception as e:
                    userdata.log_exception("Callback on_peer_status_changed error", e, "ERROR")
        self.discovery.hello_to(token["ip"])
        return "sent", token["ip"]

    def trust_new_ip(self, peer_id: str, ip: str) -> bool:
        """Terima IP baru (pending) milik peer saat roaming IP OFF. Dipanggil UI setelah user
        menyetujui dialog security_event -> ip_changed. `ip` = IP pending yang TADI DITAMPILKAN;
        kalau sudah berubah atau hilang, tidak ada yang diterima dan return False."""
        if not self.registry.promote_pending_ip(peer_id, ip):
            return False
        self.registry.save(immediate=True)
        callback = self.callbacks.on_peer_status_changed
        if callback:
            try:
                callback(peer_id, (self.registry.get(peer_id) or {}).get("status") or "unknown")
            except Exception as e:
                userdata.log_exception("Callback on_peer_status_changed error", e, "ERROR")
        return True

    def block_peer(self, peer_id: str) -> bool:
        """Blokir peer: paketnya dibuang, dan ia langsung tampil offline."""
        found, was_online = self.registry.block(peer_id)
        if not found:
            return False
        self.registry.save(immediate=True)
        callback = self.callbacks.on_peer_left
        if was_online and callback:
            try:
                callback(peer_id)   # UI menyegarkan daftar peer + header chat
            except Exception as e:
                userdata.log_exception("Callback on_peer_left error", e, "ERROR")
        return True

    def unblock_peer(self, peer_id: str) -> bool:
        """Buka blokir. Peer baru tampil online lagi setelah discovery-nya lolos."""
        if not self.registry.unblock(peer_id):
            return False
        self.registry.save(immediate=True)
        return True

    def remove_peer(self, peer_id: str) -> bool:
        """Hapus peer dari daftar (peers.json) beserta foto profilnya. Riwayat chat TIDAK
        disentuh di sini (itu urusan HistoryManager.delete). Kalau peer itu masih menyala,
        ia muncul lagi sebagai peer baru begitu discovery-nya diterima; kunci yang pernah
        dipin dan status blokirnya ikut hilang."""
        removed = self.registry.remove(peer_id)
        self.files.forget_peer(peer_id)
        return removed

    # ------------------------------------------------------------------
    # Peer baru tanpa interaksi: dihapus otomatis saat offline
    def is_idle_new(self, peer_id: str) -> bool:
        return self.registry.is_idle_new(peer_id)

    def mark_engaged(self, peer_ids):
        self.registry.mark_engaged(peer_ids)

    def remove_idle_peer(self, peer_id: str) -> bool:
        """Hapus peer baru tanpa interaksi yang sudah offline. Tidak melakukan apa pun kalau jaringan
        KITA sedang putus/berubah, atau peer belum terlihat lagi sejak jaringan kita berubah (jadi
        status offline-nya bisa saja karena kita). Riwayat chat tidak disentuh."""
        ip = self._current_ip()
        if ip is None or ip != self.ctx.local_ip:
            return False
        if not self.registry.remove_idle(peer_id, seen_since=self._net_changed_at):
            return False
        self.files.forget_peer(peer_id)
        return True

    def purge_idle_new_peers(self, has_history) -> list:
        """Panggil SEBELUM start(): buang peer baru tanpa interaksi yang tersisa dari sesi sebelumnya
        (kalau masih menyala, ia muncul lagi sebagai peer baru). `has_history(peer_id)` True = sudah
        ada riwayat chat, jadi peer dipertahankan. Return daftar id yang dihapus."""
        removed = []
        for peer_id in self.registry.idle_new_ids():
            if has_history(peer_id):
                self.registry.mark_engaged([peer_id])
            elif self.registry.remove_idle(peer_id, require_offline=False):
                self.files.forget_peer(peer_id)
                removed.append(peer_id)
        if configreader.get_remove_stale_peers_30d():
            for peer_id in self.registry.purge_stale(30):
                self.files.forget_peer(peer_id)
                removed.append(peer_id)
        return removed

    def _engage_ips(self, ips):
        """Interaksi keluar ke tujuan yang diberikan sebagai IP (broadcast)."""
        self.registry.mark_engaged([self.registry.peer_for_ip(ip) for ip in ips])

    def is_checking(self, peer_id) -> bool:
        """True selama peer itu sedang di-ping (untuk label "Memeriksa…")."""
        return self.presence.is_checking(peer_id)

    def check_peers(self, peer_ids) -> dict:
        """Ping semua peer_ids secara paralel (mekanisme presence yang sama dengan chat
        privat), lalu kembalikan {peer_id: online?}. BLOKIR: panggil dari thread latar."""
        ids = [p for p in dict.fromkeys(peer_ids) if p != self.ctx.my_id]
        if ids:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(16, len(ids))) as pool:
                list(pool.map(self.presence.check_peer, ids))
        snap = self.registry.snapshot()
        return {pid: (snap.get(pid) or {}).get("status") == "online" for pid in ids}

    def set_active_peer(self, peer_id):
        """Peer privat yang chat-nya terbuka (None = tidak ada). Langsung dicek."""
        return self.presence.set_active_peer(peer_id)

    def get_key_info(self, peer_id: str):
        """Status kunci peer untuk UI: dict (username, state, blocked, fingerprint,
        pending_fingerprint, online, ip, pending_ip) atau None kalau peer tidak dikenal."""
        return self.registry.get_key_info(peer_id)

    def get_identity_peers(self) -> list:
        """Peer untuk panel Security: list dict (id, name, ip, category 'trusted'|'pending'|'blocked',
        online, fingerprint, pending_fingerprint, pending_ip)."""
        return self.registry.list_identity_peers()

    def get_peer_security_status(self, peer_id: str) -> dict:
        """Return verification status badges and FS state for `peer_id`."""
        info = self.registry.get_key_info(peer_id)
        if not info:
            return {
                "ed25519": False,
                "forward_secrecy": False,
                "e2e_ip_id": False,
                "fs_bypass": False,
                "fs_unverified": False,
                "fs_verify_failed": False,
            }
        ed_ok = info["state"] == "trusted"
        has_fs = bool(info.get("has_fs"))
        fs_bypass = bool(info.get("fs_bypass"))
        fs_verify_failed = bool(info.get("fs_verify_failed"))
        e2e_ok = bool(ed_ok and info.get("has_xpk") and info.get("ip_valid"))
        strict = forward_secrecy_strict()
        fs_unverified = bool(strict and not fs_bypass and (not ed_ok or not has_fs))
        return {
            "ed25519": ed_ok,
            "forward_secrecy": bool(ed_ok and has_fs and not fs_bypass),
            "e2e_ip_id": e2e_ok,
            "fs_bypass": fs_bypass,
            "fs_unverified": fs_unverified,
            "fs_verify_failed": fs_verify_failed,
        }

    def verify_peer_secrecy(self, peer_id: str) -> bool:
        """Retry Ed25519 + Forward Secrecy key exchange from scratch (clears fs_bypass)."""
        self.registry.set_fs_bypass(peer_id, False)
        ip = self.registry.reachable_ip(peer_id)
        if ip:
            try:
                self.discovery.hello_to(ip, invited=False)
            except Exception:
                pass
            if exchange_epk_tcp(ip, peer_id=peer_id, timeout=3.0):
                _epk, _prev, _bypass, trusted = self.registry.get_fs_info(peer_id)
                if trusted and _epk:
                    self.registry.set_fs_verify_failed(peer_id, False)
                    return True
        self.registry.set_fs_verify_failed(peer_id, True)
        return False

    def allow_chat_without_fs(self, peer_id: str) -> bool:
        """Disable Forward Secrecy requirement for this single peer."""
        return self.registry.set_fs_bypass(peer_id, True)

    def allow_fs_downgrade(self, peer_id: str) -> bool:
        """Accept a peer whose epk disappeared while Forward Secrecy is required."""
        return self.registry.allow_fs_downgrade(peer_id)

    def set_presence_paused(self, paused: bool):
        """True saat jendela di-minimize/tray: jeda aktivitas keluar periodik. False: lanjut + cek ulang."""
        self.presence.set_paused(paused)
        self.groups.set_paused(paused)

    def set_group_check_paused(self, paused: bool):
        """Hentikan pengecekan grup keluar saat aplikasi tidak fokus; lanjut lagi saat fokus kembali."""
        self.groups.set_paused(paused)

    # ------------------------------------------------------------------
    # Peers
    def get_peers(self) -> dict:
        """Salinan peer untuk UI, tiap peer dengan `is_vpn` (lihat PeerRegistry.view)."""
        return self.registry.view()

    def _lan_info(self):
        """(IP LAN kita, netmask-nya) untuk menentukan peer yang lewat VPN. Netmask hanya dipercaya kalau
        bisa dibaca dari adapter (butuh psutil); kalau tidak, \"\" supaya tidak menebak /24 dan keliru
        menandai peer LAN di jaringan yang lebih besar sebagai VPN."""
        ip = self.ctx.local_ip
        if not is_usable_ip(ip):
            return "", ""
        cached = self._lan_mask
        if cached is None or cached[0] != ip:
            cached = (ip, get_netmask(ip, default=""))
            self._lan_mask = cached
        return cached

    # ------------------------------------------------------------------
    # Pesan -> MessageService
    def prepare_message_id(self, peer_id):
        return self.messaging.prepare_message_id(peer_id)

    def send_message(self, peer_id, text, msg_id=None, reply_to=None, urgent: bool = False):
        self.mark_engaged([peer_id])
        return self.messaging.send_message(peer_id, text, msg_id, reply_to, urgent=urgent)

    def send_typing(self, peer_id, active):
        return self.messaging.send_typing(peer_id, active)

    def send_group_invite(self, group_id, group_name, members_ids, target_ids=None, **kwargs):
        self.mark_engaged(members_ids if target_ids is None else target_ids)
        return self.messaging.send_group_invite(group_id, group_name, members_ids, target_ids, **kwargs)

    def send_group_update(self, group_id, members_ids, target_ids, **kwargs):
        """Beri tahu anggota yang sudah ada bahwa daftar anggota bertambah."""
        return self.groups.send_update(group_id, members_ids, target_ids, **kwargs)

    def send_reaction(self, target_ids, data):
        return self.reactions.send(target_ids, data)

    def send_group_poll(self, group_id, target_ids, action, data):
        return self.polls.send(group_id, target_ids, action, data)

    def send_group_kick(self, group_id, target_id, kicked_id):
        return self.messaging.send_group_kick(group_id, target_id, kicked_id)

    def send_group_invite_request(self, group_id, admin_id, new_member_ids):
        return self.messaging.send_group_invite_request(group_id, admin_id, new_member_ids)

    def sign_group_heartbeat(self, group_id, ts=None):
        return self.groups.sign_heartbeat(group_id, ts)

    def check_groups_now(self, group_id=None):
        """Jalankan pemeriksaan keanggotaan grup sekarang (satu grup, atau semua)."""
        return self.groups.check_now(group_id)

    def set_active_group(self, group_id):
        """Grup yang chat-nya sedang dibuka di UI (None jika bukan grup)."""
        return self.groups.set_active_group(group_id)

    def note_group_activity(self, group_id: str):
        """Catat aktivitas terbaru di grup agar interval cek masuk mode aktif (20–30s)."""
        return self.groups.note_group_activity(group_id)

    def send_group_message(self, group_id, members_ids, text, msg_id=None, reply_to=None):
        self.mark_engaged(members_ids)
        self.groups.note_group_activity(group_id)
        return self.messaging.send_group_message(group_id, members_ids, text, msg_id, reply_to)

    def get_group_delivery(self, msg_id):
        """Rincian penerimaan satu pesan grup/broadcast per anggota (untuk klik-kanan "siapa yang
        menerima"), atau None kalau tidak dikenal/sudah terlalu lama. Bentuk:
        {"msg_id","group_id","delivered","total","pending",
         "members":[{"id","username","status","reason","ts"}]}
        status: "pending" | "delivered" | "failed". Rincian hanya disimpan di memori (500 pesan terakhir);
        UI yang ingin menyimpannya permanen cukup menyimpan event `on_group_delivery`."""
        return self.messaging.get_group_delivery(msg_id)

    def send_leave_group(self, group_id, members_ids):
        return self.messaging.send_leave_group(group_id, members_ids)

    def send_broadcast_message(self, target_ips, text, msg_id=None, reply_to=None):
        self._engage_ips(target_ips)
        return self.messaging.send_broadcast_message(target_ips, text, msg_id, reply_to)

    # ------------------------------------------------------------------
    # File -> FileTransferService
    def request_pp(self, peer_id):
        return self.files.request_pp(peer_id)

    def retry_missing_pp_once(self, peer_id) -> bool:
        return self.files.retry_missing_pp_once(peer_id)

    def accept_file_offer(self, peer_id, transfer_id, save_path, claim_unique: bool = False):
        return self.files.accept_file_offer(peer_id, transfer_id, save_path, claim_unique=claim_unique)

    def reject_file_offer(self, peer_id, transfer_id):
        return self.files.reject_file_offer(peer_id, transfer_id)

    def request_file(self, peer_id, transfer_id):
        self.mark_engaged([peer_id])
        return self.files.request_file(peer_id, transfer_id)

    def send_file(self, peer_id, filepath, is_pp=False, transfer_id=None, is_voicenote=False,
                  image_preview="", reply_to=None):
        if not is_pp:
            self.mark_engaged([peer_id])
        return self.files.send_file(peer_id, filepath, is_pp, transfer_id,
                                    is_voicenote=is_voicenote, image_preview=image_preview,
                                    reply_to=reply_to)

    def send_group_file(self, group_id, members_ids, filepath, transfer_id=None, is_voicenote=False,
                        image_preview=""):
        self.mark_engaged(members_ids)
        return self.files.send_group_file(group_id, members_ids, filepath, transfer_id,
                                          is_voicenote=is_voicenote, image_preview=image_preview)

    def send_broadcast_file(self, target_ips, filepath, transfer_id=None, is_voicenote=False,
                            image_preview=""):
        self._engage_ips(target_ips)
        return self.files.send_broadcast_file(target_ips, filepath, transfer_id,
                                             is_voicenote=is_voicenote, image_preview=image_preview)

    def send_folder(self, peer_id, folder, transfer_id=None):
        self.mark_engaged([peer_id])
        return self.files.send_folder(peer_id, folder, transfer_id)

    def send_group_folder(self, group_id, members_ids, folder, transfer_id=None):
        self.mark_engaged(members_ids)
        return self.files.send_group_folder(group_id, members_ids, folder, transfer_id)

    def send_broadcast_folder(self, target_ips, folder, transfer_id=None):
        self._engage_ips(target_ips)
        return self.files.send_broadcast_folder(target_ips, folder, transfer_id)

    def broadcast_pp_update(self):
        """Dorong foto profil baru ke semua peer yang dikenal."""
        return self.files.broadcast_pp_update()

def _callback_property(name: str) -> property:
    def getter(self):
        return getattr(self.callbacks, name)

    def setter(self, value):
        setattr(self.callbacks, name, value)

    return property(getter, setter, doc=f"Callback UI `{name}` (stored in self.callbacks).")


# messenger.on_xxx = fn  ->  diteruskan ke objek Callbacks yang dibaca semua service
for _name in CALLBACK_NAMES:
    setattr(LANMessenger, _name, _callback_property(_name))
del _name
