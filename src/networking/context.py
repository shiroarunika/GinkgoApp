"""State bersama yang dipegang SATU objek dan dibagikan ke semua service.

Kenapa ada modul ini: kalau callback / username dioper ke tiap service
sebagai nilai biasa, perubahan sesudahnya (mis. `messenger.on_group_invite = fn`
atau ganti username saat runtime) tidak akan sampai ke service. Dengan satu
objek bersama, semua service selalu membaca nilai terbaru.
"""
import socket
import threading
import time
from data import userdata as userdata

CALLBACK_NAMES = (
    # discovery
    "on_peer_found", "on_peer_left", "on_peer_status_changed",
    # pesan
    "on_message", "on_message_status", "on_typing",   # on_typing(peer_id, aktif: bool)
    "on_group_invite", "on_group_message", "on_group_leave",
    "on_group_kick", "on_group_invite_request", "on_group_poll", "on_reaction",
    # status kirim pesan grup/broadcast PER ANGGOTA (lihat MessageService.get_group_delivery):
    # on_group_delivery({"msg_id","group_id","id","status","reason","delivered","total","pending"})
    "on_group_delivery",
    # keanggotaan grup: on_group_presence({"group_id","id","present"}),
    # on_group_members({"group_id","id","members_ids","explicit"})
    "on_group_presence", "on_group_members",
    # jaringan lokal putus/berubah (IP hilang atau ganti): on_network_lost()
    "on_network_lost",
    # file
    "on_file_received", "on_file_offer", "on_pp_received", "on_group_file",
    "on_file_progress",
    # penerima meminta ulang file yang dulu ditolak: on_file_request({"id": peer_id, "transfer_id": ...})
    "on_file_request",
    # keamanan: on_security_event(kind, peer_id, username)
    "on_security_event",
    # telepon suara: on_call_event({"event": "incoming" | "state" | "ended", ...}), lihat networking/calls.py
    "on_call_event",
)


# Jeda minimal antar laporan on_security_event yang sama (jenis + peer), supaya
# paket palsu yang dikirim berulang tidak membanjiri UI.
SECURITY_EVENT_COOLDOWN = 30.0


class Callbacks:
    """Semua callback ke UI di satu tempat. Service WAJIB membaca atribut
    ini saat dipakai (bukan menyimpan salinannya)."""
    __slots__ = CALLBACK_NAMES

    def __init__(self, **initial):
        unknown = set(initial) - set(CALLBACK_NAMES)
        if unknown:
            raise TypeError(f"Unknown callback: {', '.join(sorted(unknown))}")
        for name in CALLBACK_NAMES:
            setattr(self, name, initial.get(name))


class NodeContext:
    """Identitas node ini + status berjalan + daftar socket/thread."""

    def __init__(self, username, my_id, local_ip, broadcast_addr, callbacks):
        self.username = username          # boleh diubah saat runtime
        self.my_id = my_id
        self.local_ip = local_ip
        self.broadcast_addr = broadcast_addr
        self.callbacks = callbacks
        # group_lookup(group_id) -> {"members": [peer_id, ...], ...} atau None.
        # Dipasang UI (pemilik data grup); dibaca service dari thread latar, hanya baca.
        self.group_lookup = None
        # group_snapshot() -> {group_id: [peer_id, ...]} semua grup yang kita pegang (salinan).
        self.group_snapshot = None
        # on_peer_activity(peer_id, mark_online=True) -> dipasang facade ke PresenceService.note_activity.
        self.on_peer_activity = None
        self.sockets = []
        self.threads = []
        self._res_lock = threading.Lock()
        # (jenis, peer_id) -> waktu (monotonic) laporan keamanan terakhir
        self._security_last = {}
        self._security_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._stop_event.set()            # awalnya: belum berjalan

    @property
    def running(self) -> bool:
        return not self._stop_event.is_set()

    def begin(self):
        self._stop_event.clear()

    def wait(self, seconds: float) -> bool:
        """Tidur sampai `seconds` atau sampai stop diminta. True = diminta stop."""
        return self._stop_event.wait(seconds)

    def update_network(self, local_ip: str, broadcast_addr: str) -> bool:
        """Perbarui IP + alamat broadcast. True kalau ada yang berubah."""
        if local_ip == self.local_ip and broadcast_addr == self.broadcast_addr:
            return False
        self.local_ip = local_ip
        self.broadcast_addr = broadcast_addr
        return True

    def note_peer_activity(self, peer_id: str, *, mark_online: bool = True):
        """Catat aktivitas langsung dari peer (pesan, ACK, typing, reaction, UDP, file, call)
        agar peer dianggap online dan timer presence-nya di-reset."""
        fn = self.on_peer_activity
        if fn is not None and peer_id and peer_id != self.my_id:
            try:
                fn(peer_id, mark_online=mark_online)
            except Exception as e:
                userdata.log_ignored("note_peer_activity", e)

    def emit_security(self, kind: str, peer_id: str, username: str = ""):
        """Laporkan kejadian keamanan ke UI lewat callbacks.on_security_event, dengan
        cooldown per (jenis, peer). Aman dipanggil dari thread mana pun (discovery,
        pool pesan). Satu pintu untuk semua service supaya cooldown-nya bersama."""
        now = time.monotonic()
        key = (kind, peer_id)
        with self._security_lock:
            last = self._security_last.get(key)
            if last is not None and now - last < SECURITY_EVENT_COOLDOWN:
                return
            self._security_last[key] = now
            if len(self._security_last) > 256:
                self._security_last = {k: t for k, t in self._security_last.items()
                                       if now - t < SECURITY_EVENT_COOLDOWN}
        callback = self.callbacks.on_security_event
        if callback:
            try:
                callback(kind, peer_id, username)
            except Exception as e:
                userdata.log_exception("Callback on_security_event error", e, "ERROR")

    def register_socket(self, sock):
        with self._res_lock:
            self.sockets.append(sock)

    def unregister_socket(self, sock):
        """Lepas socket yang sudah ditutup sendiri oleh pemiliknya (mis. listener yang dibangun ulang)."""
        with self._res_lock:
            try:
                self.sockets.remove(sock)
            except ValueError:
                pass

    def spawn(self, target, *args):
        """Jalankan thread latar jangka panjang (listener/loop) dan catat."""
        thread = threading.Thread(target=target, args=args, daemon=True)
        thread.start()
        with self._res_lock:
            self.threads = [t for t in self.threads if t.is_alive()]
            self.threads.append(thread)
        return thread

    def shutdown(self):
        self._stop_event.set()
        with self._res_lock:
            socks = list(self.sockets)
            self.sockets.clear()
            self.threads.clear()
        for sock in socks:
            try:
                # shutdown dulu: di Linux, close() saja tidak membangunkan
                # accept() yang sedang menunggu di thread lain.
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
