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
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from data import userdata as userdata
from data.fixed_groups import sanitize_group_settings

from . import shared
from .sanitize import MAX_GROUP_MEMBERS, clean_finite_float, clean_group_id, clean_id_list, clean_str

GROUP_CHECK_ACTIVE_MIN = 20.0      # detik: interval minimum grup aktif (dibuka / baru ada aktivitas)
GROUP_CHECK_ACTIVE_MAX = 30.0      # detik: interval maksimum grup aktif
GROUP_CHECK_IDLE_INTERVAL = 50.0   # detik: interval grup idle (tidak dibuka & tidak ada aktivitas baru)
GROUP_ACTIVE_RECENT_WINDOW = 60.0  # detik: grup dengan aktivitas baru dianggap aktif selama jendela ini
GROUP_CHECK_INTERVAL = GROUP_CHECK_ACTIVE_MIN  # kompatibilitas nama lama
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
        self._paused = False
        self._active_group = None             # group_id yang chat-nya sedang dibuka di UI
        self._group_last_activity = {}        # group_id -> waktu monotonic aktivitas terakhir
        self._group_next_check = {}           # group_id -> waktu monotonic jadwal cek berikutnya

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

    def set_paused(self, paused: bool):
        """Pause/resume periodic outgoing group checks (mis. saat app tidak fokus, minimize, atau di tray)."""
        self._paused = bool(paused)
        if not self._paused:
            self._wake.set()

    def set_active_group(self, group_id: str | None):
        """Set grup yang sedang dibuka di UI (None jika chat privat/broadcast/kosong)."""
        gid = group_id or None
        now = time.monotonic()
        with self._lock:
            self._active_group = gid
            if gid:
                due = self._group_next_check.get(gid)
                if due is not None and due - now > GROUP_CHECK_ACTIVE_MAX:
                    self._group_next_check[gid] = now + self._interval_for_group_locked(gid, now)

    def note_group_activity(self, group_id: str):
        """Catat aktivitas baru pada grup (pesan masuk/keluar) agar masuk mode aktif (20–30s)."""
        if not group_id:
            return
        now = time.monotonic()
        with self._lock:
            self._group_last_activity[group_id] = now
            due = self._group_next_check.get(group_id)
            if due is not None and due - now > GROUP_CHECK_ACTIVE_MAX:
                self._group_next_check[group_id] = now + self._interval_for_group_locked(group_id, now)

    def _is_group_active_locked(self, gid: str, now: float) -> bool:
        if gid == self._active_group:
            return True
        last_act = self._group_last_activity.get(gid)
        return last_act is not None and (now - last_act) < GROUP_ACTIVE_RECENT_WINDOW

    def _interval_for_group_locked(self, gid: str, now: float) -> float:
        if self._is_group_active_locked(gid, now):
            return random.uniform(GROUP_CHECK_ACTIVE_MIN, GROUP_CHECK_ACTIVE_MAX)
        return float(GROUP_CHECK_IDLE_INTERVAL)

    def interval_for_group(self, gid: str, now: float | None = None) -> float:
        """Return interval pengecekan (detik) untuk grup: 20–30s jika aktif, 50s jika idle."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            return self._interval_for_group_locked(gid, ts)

    def _due_groups(self, now: float, snap: dict) -> set:
        due = set()
        with self._lock:
            for gid in list(self._group_next_check):
                if gid not in snap:
                    del self._group_next_check[gid]
            for gid in snap:
                next_at = self._group_next_check.get(gid)
                if next_at is None:
                    self._group_next_check[gid] = now + self._interval_for_group_locked(gid, now)
                elif now >= next_at:
                    due.add(gid)
                    self._group_next_check[gid] = now + self._interval_for_group_locked(gid, now)
        return due

    def _loop(self):
        while self.ctx.running:
            woke = self._wake.wait(1.0)
            if not self.ctx.running:
                return
            if self._paused:
                if woke:
                    self._wake.clear()
                self._reap()
                continue
            now = time.monotonic()
            snap = self._snapshot()
            checked = set()
            if woke:
                self._wake.clear()
                with self._lock:
                    only = None if self._requested_all else set(self._requested)
                    self._requested.clear()
                    self._requested_all = False
                if only is None:
                    self._round(None)
                    checked = set(snap.keys())
                elif only:
                    self._round(only)
                    checked = set(only)
                if checked:
                    with self._lock:
                        for gid in checked:
                            if gid in snap:
                                self._group_next_check[gid] = now + self._interval_for_group_locked(gid, now)
            due = self._due_groups(now, snap) - checked
            if due:
                self._round(due)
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
        if self._paused:
            return
        for gid, members in self._snapshot().items():
            if self._paused:
                return
            if only_group is not None and gid not in only_group:
                continue
            for pid in members:
                if self._paused:
                    return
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

    def _lookup_info(self, gid: str):
        lookup = self.ctx.group_lookup
        if lookup is None:
            return None
        try:
            return lookup(gid)
        except Exception as _exc:
            userdata.log_ignored("_lookup_info", _exc)
            return None

    def sign_heartbeat(self, gid: str, ts: float | None = None) -> tuple[float, str]:
        stamp = round(time.time() if ts is None else float(ts), 3)
        try:
            sig = shared.sign_discovery({
                "type": "group_hb",
                "group_id": gid,
                "admin_id": self.ctx.my_id,
                "ts": stamp,
            })
            return stamp, sig
        except Exception as exc:
            userdata.log_ignored("sign_heartbeat", exc)
            return 0.0, ""

    def verify_heartbeat(self, gid: str, admin_id: str, ts: float, sig_b64: str) -> bool:
        if not admin_id or not ts or not sig_b64:
            return False
        if admin_id == self.ctx.my_id:
            return True
        peer = self.peers.get(admin_id) or {}
        pk = peer.get("pubkey")
        if not pk:
            return False
        return shared.verify_discovery({
            "type": "group_hb",
            "group_id": gid,
            "admin_id": admin_id,
            "ts": round(float(ts), 3),
        }, sig_b64, pk)

    def _hb_fields(self, gid: str, info: dict | None) -> dict:
        if not info or info.get("group_type") != "fixed":
            return {}
        admin_id = info.get("admin_id") or ""
        out = {"group_type": "fixed", "admin_id": admin_id}
        if isinstance(info.get("settings"), dict):
            out["settings"] = sanitize_group_settings(info.get("settings"))
        if admin_id == self.ctx.my_id:
            ts, sig = self.sign_heartbeat(gid)
            if ts and sig:
                out["admin_hb_ts"] = ts
                out["admin_hb_sig"] = sig
        else:
            ts = float(info.get("admin_hb_ts") or 0.0)
            sig = str(info.get("admin_hb_sig") or "")
            if ts and sig:
                out["admin_hb_ts"] = ts
                out["admin_hb_sig"] = sig
        return out

    def _check_one(self, gid: str, pid: str, members: list):
        if self._paused:
            return
        nonce = uuid.uuid4().hex[:16]
        with self._lock:
            if len(self._pending) >= MAX_PENDING_CHECKS:
                return
            self._pending[(gid, pid)] = (nonce, time.monotonic())
        payload = {"type": "group_check", "group_id": gid, "id": self.ctx.my_id,
                   "nonce": nonce, "members_ids": members}
        payload.update(self._hb_fields(gid, self._lookup_info(gid)))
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

    def _extract_meta(self, gid: str, packet: dict, info: dict | None) -> dict:
        meta: dict = {}
        if packet.get("group_type") == "fixed" or (info and info.get("group_type") == "fixed"):
            meta["group_type"] = "fixed"
        elif packet.get("group_type") == "temporary":
            meta["group_type"] = "temporary"
        admin_id = clean_str(packet.get("admin_id"), 64).strip() or (info.get("admin_id", "") if info else "")
        if admin_id:
            meta["admin_id"] = admin_id
        if isinstance(packet.get("settings"), dict):
            meta["settings"] = sanitize_group_settings(packet.get("settings"))
        hb_ts = clean_finite_float(packet.get("admin_hb_ts"))
        hb_sig = clean_str(packet.get("admin_hb_sig"), 256)
        if admin_id and hb_ts and hb_sig and self.verify_heartbeat(gid, admin_id, hb_ts, hb_sig):
            meta["admin_hb_ts"] = hb_ts
            meta["admin_hb_sig"] = hb_sig
        return meta

    def _report_members(self, gid: str, sender_id: str, members: list, explicit: bool, meta: dict | None = None):
        callback = self.ctx.callbacks.on_group_members
        if callback and (members or (meta and meta.get("not_in_group"))):
            try:
                data = {"group_id": gid, "id": sender_id, "members_ids": members, "explicit": explicit}
                if meta:
                    data.update(meta)
                callback(data)
            except Exception as e:
                userdata.log_exception("Callback on_group_members error", e, "ERROR")

    # ------------------------------------------------------------------
    # Penerimaan (id pengirim sudah diverifikasi: packet["id"])
    def _holds(self, gid: str, sender_id: str):
        """Daftar anggota kita untuk grup ini bila kita memegangnya DAN pengirim anggotanya, kalau
        tidak None."""
        info = self._lookup_info(gid)
        if not info or sender_id not in (info.get("members") or ()):
            return None
        return list(info["members"])

    def _on_check(self, packet, addr):
        sender_id = packet["id"]
        gid = clean_group_id(packet.get("group_id"))
        nonce = clean_str(packet.get("nonce"), 32)
        if not gid or not nonce:
            return
        info = self._lookup_info(gid)
        roster = list(info["members"]) if (info and sender_id in (info.get("members") or ())) else None
        in_group = roster is not None
        if in_group:
            self._report_presence(gid, sender_id, True)
            meta = self._extract_meta(gid, packet, info)
            self._report_members(gid, sender_id,
                                 clean_id_list(packet.get("members_ids"), MAX_GROUP_MEMBERS), False, meta)
        ack = {"type": "group_ack", "group_id": gid, "id": self.ctx.my_id, "nonce": nonce,
               "in_group": in_group, "members_ids": roster or []}
        if in_group:
            ack.update(self._hb_fields(gid, info))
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
            info = self._lookup_info(gid)
            meta = self._extract_meta(gid, packet, info)
            self._report_members(gid, sender_id,
                                 clean_id_list(packet.get("members_ids"), MAX_GROUP_MEMBERS), False, meta)
        else:
            self._report_members(gid, sender_id, [], False, {"not_in_group": True})

    def _on_update(self, packet, addr):
        """Anggota lain menambahkan orang: daftar anggota barunya. UI memeriksa bahwa pengirim memang
        anggota grup itu sebelum menerimanya."""
        gid = clean_group_id(packet.get("group_id"))
        members = clean_id_list(packet.get("members_ids"), MAX_GROUP_MEMBERS)
        if gid and members:
            info = self._lookup_info(gid)
            if info and packet["id"] in (info.get("members") or ()):
                for pid in self.peers.expect_fingerprints(packet["id"], packet.get("members_fp")):
                    self.ctx.emit_security("group_key_mismatch", pid,
                                           (self.peers.get(pid) or {}).get("username", ""))
            meta = self._extract_meta(gid, packet, info)
            self._report_members(gid, packet["id"], members, True, meta)

    # ------------------------------------------------------------------
    # Pengiriman
    def send_update(self, group_id: str, members_ids: list, target_ids: list,
                    group_type: str = "temporary", admin_id: str = "", settings: dict = None,
                    admin_hb_ts: float = 0.0, admin_hb_sig: str = ""):
        members_ids = list(dict.fromkeys(members_ids))
        payload = {"type": "group_update", "group_id": group_id, "id": self.ctx.my_id,
                   "members_ids": members_ids,
                   "group_type": "fixed" if group_type == "fixed" else "temporary"}
        if admin_id:
            payload["admin_id"] = admin_id
        if isinstance(settings, dict):
            payload["settings"] = sanitize_group_settings(settings)
        if admin_hb_ts and admin_hb_sig:
            payload["admin_hb_ts"] = float(admin_hb_ts)
            payload["admin_hb_sig"] = admin_hb_sig
        fingerprints = {pid: fp for pid in members_ids
                        if isinstance(pid, str) and pid != self.ctx.my_id
                        for fp in [self.peers.fingerprint_of(pid)] if fp}
        if fingerprints:
            payload["members_fp"] = fingerprints
        for pid in dict.fromkeys(target_ids):
            if pid != self.ctx.my_id:
                self._submit(self.messaging._send_to_peer, pid, payload, GROUP_SEND_TIMEOUT)
