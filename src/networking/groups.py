"""GroupService: keanggotaan grup tanpa pemilik (semua anggota setara).

Setiap anggota menyimpan daftar anggotanya sendiri dan memeriksanya sendiri:
  * tiap GROUP_CHECK_INTERVAL detik, untuk setiap anggota lain dikirim `group_check`
    (berisi id grup, nonce, dan daftar anggota kita);
  * penerima membalas `group_ack` (nonce yang sama): "in_group" = apakah ia memegang grup itu dan
    pengirim ada di daftarnya, plus daftar anggotanya sendiri bila in_group;
  * tidak ada balasan dalam GROUP_ACK_TIMEOUT detik, atau kirim gagal = anggota dianggap TIDAK di grup
    (offline). Anggota yang dianggap tidak di grup tidak dikirimi pesan grup.
  * bukti kehadiran: balasan in_group, `group_check` yang datang dari anggota, atau pesan grup dari
    anggota. Salah satunya membuat anggota itu dianggap di grup lagi.
Daftar anggota digabung (union) hanya dari anggota yang SUDAH kita kenal di grup itu; orang asing
tidak bisa memasukkan dirinya hanya dengan mengetahui id grup. Itulah perbaikan otomatis bila ada
anggota yang tidak tercatat di sebagian peserta (mis. paket penambahan hilang).

Paket-paket ini memakai jalur yang sama dengan pesan lain: dienkripsi per peer, dan id pengirim
sudah diverifikasi MessageService._dispatch sebelum handler dipanggil.

State grup (daftar anggota) dimiliki UI; layanan ini hanya membacanya lewat
`ctx.group_lookup(group_id)` dan `ctx.group_snapshot()` (keduanya hanya-baca, dari thread jaringan).
"""
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .sanitize import MAX_GROUP_MEMBERS, clean_group_id, clean_id_list, clean_str
from data import userdata as userdata

GROUP_CHECK_INTERVAL = 15.0     # detik antar putaran pemeriksaan
GROUP_ACK_TIMEOUT = 8.0         # detik menunggu group_ack sebelum anggota dianggap tidak di grup
GROUP_SEND_TIMEOUT = 5.0
GROUP_WORKERS = 8
MAX_PENDING_CHECKS = 4096


class GroupService:
    def __init__(self, ctx, peers, messaging):
        self.ctx = ctx
        self.peers = peers
        self.messaging = messaging
        self._pool = ThreadPoolExecutor(max_workers=GROUP_WORKERS, thread_name_prefix="group")
        self._lock = threading.Lock()
        self._pending = {}                    # (group_id, peer_id) -> (nonce, waktu monotonic)
        self._wake = threading.Event()
        self._requested = set()               # group_id yang diminta diperiksa segera
        self._requested_all = False

    def message_handlers(self) -> dict:
        return {
            "group_check": self._on_check,
            "group_ack": self._on_ack,
            "group_update": self._on_update,
        }

    def start(self):
        self.ctx.spawn(self._loop)

    def stop(self):
        self._wake.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------
    # Pemeriksaan berkala
    def check_now(self, group_id: str = None):
        """Periksa sekarang (di luar jadwal), mis. setelah anggota ditambahkan."""
        with self._lock:
            if group_id:
                self._requested.add(group_id)
            else:
                self._requested_all = True
        self._wake.set()

    def _loop(self):
        next_round = time.monotonic() + GROUP_CHECK_INTERVAL
        while self.ctx.running:
            woke = self._wake.wait(1.0)
            if not self.ctx.running:
                return
            if woke:
                self._wake.clear()
                with self._lock:
                    only = None if self._requested_all else set(self._requested)
                    self._requested.clear()
                    self._requested_all = False
                self._round(only)
            elif time.monotonic() >= next_round:
                next_round = time.monotonic() + GROUP_CHECK_INTERVAL
                self._round(None)
            self._reap()

    def _snapshot(self) -> dict:
        fn = getattr(self.ctx, "group_snapshot", None)
        if fn is None:
            return {}
        try:
            return fn() or {}
        except Exception as e:
            userdata.log_exception("group_snapshot failed", e, "WARN")
            return {}

    def _round(self, only_group):   # only_group: set of group_id, atau None = semua
        for gid, members in self._snapshot().items():
            if only_group is not None and gid not in only_group:
                continue
            for pid in members:
                if pid != self.ctx.my_id:
                    self._submit(self._check_one, gid, pid, list(members))

    def _submit(self, fn, *args):
        try:
            self._pool.submit(self._guarded, fn, *args)
        except RuntimeError:
            pass    # pool sudah ditutup (aplikasi menutup)

    @staticmethod
    def _guarded(fn, *args):
        try:
            fn(*args)
        except Exception as e:
            userdata.log_exception("Error in the group worker", e, "ERROR")

    def _check_one(self, gid: str, pid: str, members: list):
        nonce = uuid.uuid4().hex[:16]
        with self._lock:
            if len(self._pending) >= MAX_PENDING_CHECKS:
                return
            self._pending[(gid, pid)] = (nonce, time.monotonic())
        payload = {"type": "group_check", "group_id": gid, "id": self.ctx.my_id,
                   "nonce": nonce, "members_ids": members}
        if self.messaging._send_to_peer(pid, payload, timeout=GROUP_SEND_TIMEOUT):
            return          # hasil menunggu group_ack, atau _reap bila tidak datang
        with self._lock:
            mine = self._pending.get((gid, pid))
            if mine is not None and mine[0] == nonce:
                del self._pending[(gid, pid)]
            else:
                return      # ack sudah keburu masuk
        self._report_presence(gid, pid, False)

    def _reap(self):
        now = time.monotonic()
        with self._lock:
            expired = [key for key, (_n, t) in self._pending.items() if now - t >= GROUP_ACK_TIMEOUT]
            for key in expired:
                del self._pending[key]
        for gid, pid in expired:
            self._report_presence(gid, pid, False)

    # ------------------------------------------------------------------
    # Laporan ke UI
    def _report_presence(self, gid: str, pid: str, present: bool):
        callback = self.ctx.callbacks.on_group_presence
        if callback:
            try:
                callback({"group_id": gid, "id": pid, "present": present})
            except Exception as e:
                userdata.log_exception("Callback on_group_presence error", e, "ERROR")

    def _report_members(self, gid: str, sender_id: str, members: list, explicit: bool):
        callback = self.ctx.callbacks.on_group_members
        if callback and members:
            try:
                callback({"group_id": gid, "id": sender_id, "members_ids": members, "explicit": explicit})
            except Exception as e:
                userdata.log_exception("Callback on_group_members error", e, "ERROR")

    # ------------------------------------------------------------------
    # Penerimaan (id pengirim sudah diverifikasi: packet["id"])
    def _holds(self, gid: str, sender_id: str):
        """Daftar anggota kita untuk grup ini bila kita memegangnya DAN pengirim anggotanya, kalau
        tidak None."""
        lookup = self.ctx.group_lookup
        if lookup is None:
            return None
        try:
            info = lookup(gid)
        except Exception as _exc:
            userdata.log_ignored("_holds", _exc)
            return None
        if not info or sender_id not in (info.get("members") or ()):
            return None
        return list(info["members"])

    def _on_check(self, packet, addr):
        sender_id = packet["id"]
        gid = clean_group_id(packet.get("group_id"))
        nonce = clean_str(packet.get("nonce"), 32)
        if not gid or not nonce:
            return
        roster = self._holds(gid, sender_id)
        in_group = roster is not None
        if in_group:
            # Pengirim memeriksa kita sebagai anggota grup yang sama: ia hadir, dan daftarnya boleh
            # dipercaya karena ia sudah ada di daftar kita.
            self._report_presence(gid, sender_id, True)
            self._report_members(gid, sender_id,
                                 clean_id_list(packet.get("members_ids"), MAX_GROUP_MEMBERS), False)
        ack = {"type": "group_ack", "group_id": gid, "id": self.ctx.my_id, "nonce": nonce,
               "in_group": in_group, "members_ids": roster or []}
        self._submit(self.messaging._send_to_peer, sender_id, ack, GROUP_SEND_TIMEOUT)

    def _on_ack(self, packet, addr):
        sender_id = packet["id"]
        gid = clean_group_id(packet.get("group_id"))
        nonce = clean_str(packet.get("nonce"), 32)
        if not gid or not nonce:
            return
        with self._lock:
            entry = self._pending.get((gid, sender_id))
            if entry is None or entry[0] != nonce:
                return      # tidak kita minta, atau sudah lewat waktu
            del self._pending[(gid, sender_id)]
        in_group = bool(packet.get("in_group"))
        self._report_presence(gid, sender_id, in_group)
        if in_group:
            self._report_members(gid, sender_id,
                                 clean_id_list(packet.get("members_ids"), MAX_GROUP_MEMBERS), False)

    def _on_update(self, packet, addr):
        """Anggota lain menambahkan orang: daftar anggota barunya. UI memeriksa bahwa pengirim memang
        anggota grup itu sebelum menerimanya."""
        gid = clean_group_id(packet.get("group_id"))
        members = clean_id_list(packet.get("members_ids"), MAX_GROUP_MEMBERS)
        if gid and members:
            # Jaminan sidik jari hanya dipercaya dari anggota grup yang KITA pegang (bukan sembarang peer),
            # supaya peer iseng tidak bisa memalsukan jaminan untuk id yang belum kita kenal.
            if self._holds(gid, packet["id"]) is not None:
                for pid in self.peers.expect_fingerprints(packet["id"], packet.get("members_fp")):
                    self.ctx.emit_security("group_key_mismatch", pid,
                                           (self.peers.get(pid) or {}).get("username", ""))
            self._report_members(gid, packet["id"], members, True)

    # ------------------------------------------------------------------
    # Pengiriman
    def send_update(self, group_id: str, members_ids: list, target_ids: list):
        members_ids = list(dict.fromkeys(members_ids))
        payload = {"type": "group_update", "group_id": group_id, "id": self.ctx.my_id,
                   "members_ids": members_ids}
        fingerprints = {pid: fp for pid in members_ids
                        if isinstance(pid, str) and pid != self.ctx.my_id
                        for fp in [self.peers.fingerprint_of(pid)] if fp}
        if fingerprints:
            payload["members_fp"] = fingerprints
        for pid in dict.fromkeys(target_ids):
            if pid != self.ctx.my_id:
                self._submit(self.messaging._send_to_peer, pid, payload, GROUP_SEND_TIMEOUT)
