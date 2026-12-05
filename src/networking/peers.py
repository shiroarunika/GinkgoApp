"""PeerRegistry: daftar peer + lock + simpan/muat peers.json.

Status peer (field `status`):
  "online"   terakhir terlihat/terkonfirmasi hidup (hello, ack, atau pengecekan presence)
  "offline"  peer menyatakan keluar (bye), atau pengecekan presence gagal
  "unknown"  belum dikonfirmasi sejak aplikasi dimulai (semua peer dari peers.json
             dimuat dengan status ini). Tidak ada lagi timeout otomatis ke offline.
`last_checked` = waktu (epoch) terakhir status peer dikonfirmasi/diubah.

Field kunci per peer (TOFU, lihat `admit`):
  pubkey     public key Ed25519 (base64) yang dipercaya untuk id ini
  xpk        public key X25519 (base64) peer, dibawa paket discovery yang ditandatangani
             pubkey; dipakai menghitung kunci rahasia pasangan (lihat cipher.py)
  key_state  "trusted" (pubkey tersimpan) | "unverified" (peer versi lama, tanpa tanda tangan)
  blocked    True = semua paket dari id ini dibuang, dan peer tidak pernah tampil online
  idle_new   True = peer BARU yang belum pernah berinteraksi dengan kita (pesan, file, ping,
             atau undangan grup, ke arah mana pun). Dihapus otomatis saat offline. Peer yang sudah
             ada sebelum fitur ini tidak punya field ini, jadi tidak pernah dihapus otomatis.
  ip_state   "verified" = IP peer ini terakhir dikonfirmasi lewat paket discovery darinya;
             "expired"  = IP itu sekarang dipakai peer LAIN (mis. DHCP memberinya ke PC lain).
             Peer 'expired' tidak dikirimi apa pun dan tidak dipakai memilih kunci, sampai ia
             terlihat lagi (discovery darinya mengembalikan 'verified'). Tidak ada nilai = peer
             lama yang belum terlihat sejak fitur ini ada (dianggap boleh dikirimi).
  invite_ip  IP dari invite token yang dipakai untuk menyambung ke peer ini. Ada selama peer BELUM terlihat
             dari IP LAN lain di subnet lokal (lihat `_observe_ip_locked`); peer seperti itu dianggap VPN.
  vpn        klasifikasi VPN TERAKHIR yang teramati saat peer terlihat (dasar badge VPN saat peer
             offline). Untuk UI: `view()` menambah `is_vpn` pada salinan data, bukan pada data tersimpan.
Field yang diawali "_" hanya ada di memori dan tidak ikut disimpan ke peers.json
(mis. `_pending_key`/`_pending_xpk`: kunci berbeda yang mengaku id ini, menunggu keputusan user;
`_last_ts`: ts paket bertanda tangan terbaru yang diterima dari peer ini).
"""
import json
import os
import threading
import time
from collections import deque, namedtuple

from data import userdata as userdata
from core import vault as vault

from .shared import (KEY_CONFLICT_RENOTIFY, MAX_PEERS, NEW_PEERS_GLOBAL, NEW_PEERS_PER_IP,
                     NEW_PEERS_PER_IP_WINDOW, PEERS_FILE, fingerprint_hex, is_lan_ip, is_vpn_ip,
                     key_fingerprint)

# Penulisan peers.json digabung: banyak perubahan dalam jendela ini (gelombang hello/ack,
# hasil pengecekan presence) hanya menghasilkan SATU penulisan. Perubahan yang menyangkut
# kepercayaan (kunci, blokir) dan penutupan aplikasi memakai save(immediate=True)/flush().
SAVE_DEBOUNCE_SECONDS = 2.0

# Penyimpanan yang tertunda karena peers.json belum bisa dibaca dicoba lagi sesering ini (detik).
LOAD_RETRY_SECONDS = 15.0

# Sidik jari anggota yang diperkenalkan lewat undangan grup (lihat expect_fingerprints) berlaku sekian
# lama; sesudahnya kontak pertama kembali TOFU biasa.
GROUP_FP_TTL = 24 * 3600.0
MAX_EXPECTED_FP = 2048

STATUS_ONLINE = "online"
STATUS_OFFLINE = "offline"
STATUS_UNKNOWN = "unknown"

IP_VERIFIED = "verified"
IP_EXPIRED = "expired"

IDLE_NEW = "idle_new"
MAX_REMEMBERED_REMOVALS = 512


def _is_idle_new(info: dict) -> bool:
    """Boleh dihapus otomatis: peer baru tanpa interaksi, tidak diblokir (blokirnya harus bertahan),
    dan tidak sedang menunggu keputusan user soal kunci yang berbeda."""
    return bool(info.get(IDLE_NEW) and not info.get("blocked") and not info.get("_pending_key"))

# verdict:
#   "ok"                lolos; peer sudah ditandai online (info/is_new/was_offline/changed terisi)
#   "blocked"           id diblokir user -> paket dibuang diam-diam
#   "conflict"          kunci berbeda dari yang dipercaya -> paket dibuang; `notify` True
#                       kalau UI perlu diberi tahu (pertama kali / sudah lewat jeda ulang)
#   "downgrade"         paket tanpa tanda tangan dari id yang sudah punya kunci -> dibuang
#   "unsigned_rejected" paket tanpa tanda tangan sementara require_signed aktif -> dibuang
#   "stale"             ts paket lebih lama dari paket bertanda tangan terakhir peer ini
#                       -> dibuang (mencegah replay, mis. 'bye' lama menimpa status terbaru)
#   "group_key_mismatch" kunci kontak pertama tidak cocok dengan sidik jari yang diperkenalkan anggota
#                       grup yang sudah dipercaya (undangan grup) -> dibuang; `notify` True
#   "limited"           id BARU ditolak: daftar peer penuh, atau terlalu banyak id baru dari
#                       IP yang sama / secara total dalam waktu singkat (anti banjir)
AdmitResult = namedtuple("AdmitResult", "verdict notify info is_new was_offline changed")


def _rejected(verdict, notify=False):
    return AdmitResult(verdict, notify, None, False, False, False)


class PeerRegistry:
    def __init__(self, peers_file: str = PEERS_FILE):
        self.peers = {}
        self.lock = threading.Lock()
        self._file = peers_file
        # Penyimpanan terjadwal (debounce). _save_lock hanya melindungi flag/timer ini, TERPISAH
        # dari self.lock, jadi save() aman dipanggil dari kode yang sedang memegang self.lock.
        self._save_lock = threading.Lock()
        self._io_lock = threading.Lock()   # menyerialkan penulisan file
        self._dirty = False
        self._timer = None
        self._new_by_ip = {}              # ip -> deque waktu (monotonic) kemunculan id baru
        self._new_global = deque()        # waktu kemunculan id baru, semua IP
        # True = peers.json ADA tetapi belum bisa dibaca (galat sementara). Selama itu daftar di memori
        # tidak lengkap, jadi TIDAK boleh ditulis ke disk (akan menimpa kunci TOFU dan daftar blokir).
        self._load_failed = False
        self._load_warned = 0.0
        # peer_id -> {inviter_id: (fingerprint_hex, kedaluwarsa monotonic)}: kunci yang DIJAMIN anggota
        # grup tepercaya untuk id yang belum kita kenal (hanya memori).
        self._expected_fp = {}
        # peer_id -> (pubkey, ts paket terakhir) peer yang dihapus otomatis di sesi ini (hanya memori):
        # saat muncul lagi ia tidak memakan jatah "peer baru", dan paket lamanya tetap ditolak.
        self._auto_removed = {}
        # peer_id -> IP dari invite token untuk peer yang belum ada di daftar (hanya memori; dipasang
        # sebagai `invite_ip` begitu peer pertama kali terlihat). Dibatasi supaya tidak tumbuh tanpa batas.
        self._invited_pending = {}
        # () -> (local_ip, netmask) jaringan LAN kita sekarang; diisi facade. Tanpa pengisi, hanya aturan
        # 100.64.0.0/10 dan invite token yang berlaku.
        self.lan_provider = None
        self.load()

    # ------------------------------------------------------------------
    # Penyimpanan
    def _read_saved(self) -> dict:
        payload, _legacy = vault.read_file(self._file)
        saved = json.loads(payload.decode("utf-8-sig"))
        if not isinstance(saved, dict):
            raise ValueError("isi peers.json bukan objek JSON")
        return saved

    def _quarantine_unreadable(self, exc: Exception):
        moved = userdata.quarantine_corrupt(self._file, f"{type(exc).__name__}: {exc}")
        userdata.add_notice(
            "peers.json is corrupted, so the peer list was started empty"
            + (f" (the old file was saved as {os.path.basename(moved)})" if moved else "")
            + ". The peer identity keys and the block list stored there were lost: "
              "please review the peers you had blocked.")

    def load(self):
        """Muat daftar peer yang pernah ditemui dari file lokal. Semua peer dimuat
        dengan status 'unknown' (peer yang diblokir: 'offline') - baru berubah
        'online' kalau ada hello/ack masuk dari mereka setelah app jalan.

        Dua jenis kegagalan dibedakan:
          * file RUSAK (isi tidak bisa didekripsi/di-parse): dipindah ke '.corrupt-<waktu>' dan
            pengguna diberi tahu. Memulai kosong berarti memori kunci TOFU dan daftar blokir hilang.
          * file TIDAK BISA DIBACA SEKARANG (OSError, mis. antivirus mengunci; termasuk
            vault.VaultUnavailable): file asli tidak disentuh dan penyimpanan DITUNDA (_load_failed)
            sampai file berhasil dibaca dan digabung. Tanpa ini, penyimpanan berikutnya menimpa
            file asli dengan daftar yang kosong."""
        try:
            saved = self._read_saved()
        except FileNotFoundError:
            return
        except OSError as e:
            self._load_failed = True
            userdata.log(f"[WARN] peers.json cannot be read right now ({type(e).__name__}: {e}); "
                         "saving is postponed until the file can be read, so the old data is not overwritten.")
            return
        except Exception as e:
            self._quarantine_unreadable(e)
            return
        with self.lock:
            self._merge_saved_locked(saved)

    def _merge_saved_locked(self, saved: dict):
        """Gabungkan isi peers.json ke memori. Pemanggil memegang self.lock. Data dari disk menang untuk
        kepercayaan (kunci TOFU, blokir); data memori (ip, status, nama) dipakai bila kuncinya sama."""
        for peer_id, disk in saved.items():
            if not isinstance(peer_id, str) or not isinstance(disk, dict):
                continue
            disk = dict(disk)
            disk["status"] = STATUS_OFFLINE if disk.get("blocked") else STATUS_UNKNOWN
            mem = self.peers.get(peer_id)
            if mem is None:
                self.peers[peer_id] = disk
                continue
            merged = dict(disk)
            # Peer yang sudah ada di disk hanya tetap "baru tanpa interaksi" kalau KEDUA sisi bilang begitu.
            still_idle = bool(disk.get(IDLE_NEW) and mem.get(IDLE_NEW))
            disk_pk, mem_pk = disk.get("pubkey"), mem.get("pubkey")
            if not disk_pk or not mem_pk or disk_pk == mem_pk:
                merged.update(mem)
                merged["blocked"] = bool(disk.get("blocked") or mem.get("blocked"))
                if merged["blocked"]:
                    merged["status"] = STATUS_OFFLINE
            else:
                # Kontak pertama sesudah gagal baca membawa kunci yang BERBEDA dari yang pernah
                # dipercaya: kunci lama tetap trusted, kunci baru menunggu keputusan pengguna.
                merged["_pending_key"] = mem_pk
                merged["_pending_xpk"] = mem.get("xpk")
                userdata.log(f"[SECURITY] Peer {peer_id!r}: the key seen while peers.json was unreadable "
                             "differs from the stored key; the stored key is kept.")
            if still_idle:
                merged[IDLE_NEW] = True
            else:
                merged.pop(IDLE_NEW, None)
            self.peers[peer_id] = merged

    def _recover_load(self) -> bool:
        """Coba baca peers.json yang tadinya tidak terbaca. True kalau aman menulis sekarang."""
        try:
            saved = self._read_saved()
        except FileNotFoundError:
            self._load_failed = False       # file memang tidak ada: tidak ada yang bisa tertimpa
            return True
        except OSError:
            return False
        except Exception as e:
            self._quarantine_unreadable(e)
            self._load_failed = False
            return True
        with self.lock:
            self._merge_saved_locked(saved)
        self._load_failed = False
        userdata.log("[INFO] peers.json could be read again; the peer list was merged with the new data.")
        return True

    def _write_now(self):
        with self._io_lock:
            if self._load_failed and not self._recover_load():
                # Belum aman menulis: coba lagi nanti, dan jangan banjiri log.
                now = time.monotonic()
                with self._save_lock:
                    self._dirty = True
                    if self._timer is None:
                        self._timer = threading.Timer(LOAD_RETRY_SECONDS, self._timer_fired)
                        self._timer.daemon = True
                        self._timer.start()
                if now - self._load_warned > 60.0:
                    self._load_warned = now
                    userdata.log("[WARN] peers.json still cannot be read; peer changes have not been saved.")
                return
            with self._save_lock:
                self._dirty = False
            with self.lock:
                # salin per peer di bawah lock; field "_..." (hanya-memori) tidak disimpan
                data = {pid: {k: v for k, v in info.items() if not k.startswith("_")}
                        for pid, info in self.peers.items()}
            try:
                vault.write_file(self._file, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            except Exception as e:
                with self._save_lock:
                    self._dirty = True     # coba lagi pada penyimpanan berikutnya
                userdata.log(f"[WARN] Failed to save peers.json: {type(e).__name__}: {e}")

    def _timer_fired(self):
        with self._save_lock:
            self._timer = None
            dirty = self._dirty
        if dirty:
            self._write_now()

    def save(self, immediate: bool = False):
        """Minta peers.json disimpan. Biasanya digabung (SAVE_DEBOUNCE_SECONDS); immediate=True
        menulis sekarang juga (untuk perubahan kepercayaan/blokir). JANGAN memakai immediate=True
        dari kode yang sedang memegang self.lock."""
        if immediate:
            with self._save_lock:
                timer, self._timer = self._timer, None
            if timer is not None:
                timer.cancel()
            self._write_now()
            return
        with self._save_lock:
            self._dirty = True
            if self._timer is None:
                self._timer = threading.Timer(SAVE_DEBOUNCE_SECONDS, self._timer_fired)
                self._timer.daemon = True
                self._timer.start()

    def flush(self):
        """Tulis sekarang kalau ada perubahan yang belum disimpan (dipanggil saat aplikasi ditutup)."""
        with self._save_lock:
            timer, self._timer = self._timer, None
            dirty = self._dirty
        if timer is not None:
            timer.cancel()
        if dirty:
            self._write_now()

    def remove(self, peer_id: str) -> bool:
        """Hapus peer dari daftar (memori + peers.json). Kunci TOFU-nya ikut hilang: kalau
        peer itu muncul lagi, ia diperlakukan sebagai kontak baru. True kalau ada yang dihapus."""
        with self.lock:
            if self.peers.pop(peer_id, None) is None:
                return False
        self.save(immediate=True)
        return True

    # ------------------------------------------------------------------
    # Peer baru tanpa interaksi (hapus otomatis)
    def mark_engaged(self, peer_ids):
        """Catat bahwa sudah ada interaksi dengan peer-peer ini: mereka tidak lagi dihapus otomatis.
        Aman dipanggil berulang; menulis ke disk hanya saat ada yang berubah."""
        changed = False
        with self.lock:
            for peer_id in peer_ids:
                info = self.peers.get(peer_id)
                if info is not None and info.pop(IDLE_NEW, None) is not None:
                    changed = True
        if changed:
            self.save(immediate=True)

    def is_idle_new(self, peer_id: str) -> bool:
        with self.lock:
            info = self.peers.get(peer_id)
            return info is not None and _is_idle_new(info)

    def idle_new_ids(self) -> list:
        with self.lock:
            return [pid for pid, info in self.peers.items() if _is_idle_new(info)]

    def remove_idle(self, peer_id: str, require_offline: bool = True, seen_since: float = 0.0) -> bool:
        """Hapus peer HANYA kalau ia masih baru tanpa interaksi (diperiksa dan dihapus dalam satu
        kunci, jadi pesan yang baru masuk tidak terlewat). require_offline: statusnya harus offline.
        seen_since: peer harus terlihat setelah waktu itu (dipakai supaya perubahan jaringan KITA
        tidak menghapus siapa pun). True kalau dihapus."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or not _is_idle_new(info):
                return False
            if require_offline and info.get("status") != STATUS_OFFLINE:
                return False
            if info.get("last_seen", 0) < seen_since:
                return False
            del self.peers[peer_id]
            self._auto_removed[peer_id] = (info.get("pubkey"), info.get("_last_ts"))
            while len(self._auto_removed) > MAX_REMEMBERED_REMOVALS:
                del self._auto_removed[next(iter(self._auto_removed))]
        self.save(immediate=True)
        return True

    # ------------------------------------------------------------------
    # Akses
    def get(self, peer_id):
        """Salinan info satu peer, atau None kalau tidak dikenal."""
        with self.lock:
            info = self.peers.get(peer_id)
            return dict(info) if info is not None else None

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.peers)

    # ------------------------------------------------------------------
    # Peer lewat VPN
    def _lan_info(self):
        provider = self.lan_provider
        if provider is None:
            return "", ""
        try:
            local_ip, netmask = provider()
            return local_ip or "", netmask or ""
        except Exception as e:
            userdata.log_ignored("lan_provider", e)
            return "", ""

    def _observe_ip_locked(self, info: dict) -> bool:
        """Dipanggil (di bawah self.lock) setiap `ip` peer baru diterima atau `invite_ip` berubah.
        Peer yang tersambung lewat invite token tetap dianggap VPN sampai ia terlihat dari IP LAIN di
        subnet LAN lokal (artinya ia kini ada di LAN): saat itu `invite_ip` dibuang dan peer kembali normal.
        Return True kalau klasifikasi VPN peer berubah."""
        local_ip, netmask = self._lan_info()
        ip, invite_ip = info.get("ip"), info.get("invite_ip")
        if invite_ip and ip and ip != invite_ip and is_lan_ip(ip, local_ip, netmask):
            info.pop("invite_ip", None)
            invite_ip = None
        vpn = bool(invite_ip) or is_vpn_ip(ip, local_ip, netmask)
        changed = bool(info.get("vpn")) != vpn
        info["vpn"] = vpn
        return changed

    def mark_invited(self, peer_id: str, ip: str) -> bool:
        """Peer disambungkan lewat invite token (`ip` = alamat di token). Peer yang belum dikenal dicatat
        dulu dan ditandai begitu ia terlihat. True kalau klasifikasi VPN peer yang SUDAH dikenal berubah."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                self._invited_pending.pop(peer_id, None)
                while len(self._invited_pending) >= 64:
                    self._invited_pending.pop(next(iter(self._invited_pending)))
                self._invited_pending[peer_id] = ip
                return False
            info["invite_ip"] = ip
            changed = self._observe_ip_locked(info)
        self.save()
        return changed

    def view(self) -> dict:
        """Salinan semua peer untuk UI, masing-masing dengan `is_vpn` (True = lewat VPN / link undangan).
        Peer online dihitung dari IP-nya SEKARANG terhadap jaringan sekarang; peer offline memakai
        klasifikasi terakhir saat ia terlihat (pindah jaringan tidak membuat peer lama mendadak 'VPN').
        Tidak mengubah data yang disimpan, jadi `is_vpn` tidak ikut tertulis ke peers.json."""
        local_ip, netmask = self._lan_info()
        with self.lock:
            out = {}
            for pid, info in self.peers.items():
                item = dict(info)
                if info.get("status") == STATUS_ONLINE:
                    item["is_vpn"] = bool(info.get("invite_ip")) or is_vpn_ip(info.get("ip"), local_ip, netmask)
                else:
                    item["is_vpn"] = bool(info.get("vpn"))
                out[pid] = item
            return out

    def resolve_ips(self, peer_ids, exclude_id=None):
        """Ubah daftar id peer jadi daftar IP saat ini. Return (ips, missing_ids);
        missing_ids = id yang tidak dikenal / belum punya IP. `exclude_id` dilewati.
        Peer yang diblokir dilewati juga (tidak dikirimi apa pun, dan bukan 'missing')."""
        ips, missing = [], []
        with self.lock:
            for pid in dict.fromkeys(p for p in peer_ids if isinstance(p, str)):
                if pid == exclude_id:
                    continue
                info = self.peers.get(pid) or {}
                if info.get("blocked"):
                    continue
                ip = info.get("ip")
                if ip and info.get("ip_state") != IP_EXPIRED:
                    ips.append(ip)
                else:
                    missing.append(pid)
        return ips, missing

    def resolve_targets(self, peer_ids, exclude_id=None):
        """Seperti resolve_ips, tetapi mengembalikan pasangan (peer_id, ip): pengiriman memakai
        IDENTITAS (kunci milik peer_id), bukan 'siapa pun yang sekarang di IP itu'.
        Return (pairs, missing_ids)."""
        pairs, missing = [], []
        with self.lock:
            for pid in dict.fromkeys(p for p in peer_ids if isinstance(p, str)):
                if pid == exclude_id:
                    continue
                info = self.peers.get(pid) or {}
                if info.get("blocked"):
                    continue
                ip = info.get("ip")
                if ip and info.get("ip_state") != IP_EXPIRED:
                    pairs.append((pid, ip))
                else:
                    missing.append(pid)
        return pairs, missing

    def peer_for_ip(self, ip: str):
        """id peer yang SAAT INI sah di `ip` (online/terbaru lebih dulu, punya kunci enkripsi), atau None.
        Dipakai mengubah daftar IP dari UI menjadi identitas sebelum mengirim."""
        candidates = self.keyed_peers_by_ip(ip)
        return candidates[0][0] if candidates else None

    # ------------------------------------------------------------------
    # Perkenalan anggota grup (BUG-18): TOFU kontak pertama dicocokkan dengan sidik jari yang dijamin
    # anggota grup yang SUDAH dipercaya, jadi penyerang yang kebetulan lebih dulu terlihat tidak bisa
    # mengambil id anggota yang baru kita kenal lewat undangan.
    def fingerprint_of(self, peer_id: str) -> str:
        """Sidik jari ringkas kunci Ed25519 yang dipercaya untuk `peer_id`, atau "" kalau belum trusted."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("key_state") != "trusted" or not info.get("pubkey"):
                return ""
            return fingerprint_hex(info["pubkey"])

    def expect_fingerprints(self, inviter_id: str, mapping, ttl: float = GROUP_FP_TTL) -> list:
        """Catat sidik jari yang dijamin `inviter_id` (peer tepercaya) untuk id lain.
        Return daftar id yang PEMEGANG KUNCINYA SUDAH KITA KENAL tetapi sidik jarinya berbeda dari
        jaminan itu (dua pihak tepercaya berselisih tentang kunci id yang sama: tanda bahaya)."""
        mismatches = []
        if not isinstance(mapping, dict):
            return mismatches
        now = time.monotonic()
        with self.lock:
            for pid, fp in list(mapping.items())[:256]:
                if (not isinstance(pid, str) or not pid or len(pid) > 64 or pid == inviter_id
                        or not isinstance(fp, str) or len(fp) != 32
                        or any(c not in "0123456789abcdef" for c in fp)):
                    continue
                known = self.peers.get(pid)
                if known is not None and known.get("key_state") == "trusted" and known.get("pubkey"):
                    if fingerprint_hex(known["pubkey"]) != fp:
                        mismatches.append(pid)
                    continue            # sudah dikenal: jaminan tidak perlu disimpan
                bucket = self._expected_fp.setdefault(pid, {})
                bucket[inviter_id] = (fp, now + ttl)
            if len(self._expected_fp) > MAX_EXPECTED_FP:       # buang yang sudah kedaluwarsa, lalu yang tertua
                for key in [k for k, b in self._expected_fp.items() if all(exp < now for _f, exp in b.values())]:
                    del self._expected_fp[key]
                while len(self._expected_fp) > MAX_EXPECTED_FP:
                    del self._expected_fp[next(iter(self._expected_fp))]
        return mismatches

    def _fp_expectation_ok_locked(self, peer_id: str, pk: str) -> bool:
        """False kalau ada jaminan sidik jari (belum kedaluwarsa) untuk id ini dan kunci `pk` tidak cocok
        dengan satu pun. Tanpa jaminan: True (TOFU biasa). Pemanggil memegang self.lock."""
        bucket = self._expected_fp.get(peer_id)
        if not bucket:
            return True
        now = time.monotonic()
        live = {fp for fp, exp in bucket.values() if exp >= now}
        if not live:
            del self._expected_fp[peer_id]
            return True
        if fingerprint_hex(pk) in live:
            del self._expected_fp[peer_id]      # terpenuhi: kunci ini sudah diperkenalkan dengan benar
            return True
        return False

    # ------------------------------------------------------------------
    # Dipakai DiscoveryService
    def _mark_seen_locked(self, peer_id, username, ip, pp_ver=None, extra=None):
        """Isi mark_seen. Pemanggil WAJIB memegang self.lock. `extra`: field tambahan
        yang ditulis bersamaan (mis. pubkey/key_state)."""
        existing = self.peers.get(peer_id)
        is_new = existing is None
        was_offline = existing is not None and existing.get("status") != STATUS_ONLINE
        changed = (is_new or was_offline
                   or existing.get("username") != username
                   or existing.get("ip") != ip
                   or (pp_ver is not None and existing.get("pp_ver") != pp_ver))
        info = dict(existing) if existing else {}
        now = time.time()
        info.update({
            "username": username,
            "ip": ip,
            "last_seen": now,
            "last_checked": now,
            "status": STATUS_ONLINE,
        })
        if pp_ver is not None:
            info["pp_ver"] = pp_ver   # versi foto profil yang DISIARKAN peer
        for key, value in (extra or {}).items():
            if info.get(key) != value:
                info[key] = value
                changed = True
        pending = self._invited_pending.pop(peer_id, None)
        if pending:
            info["invite_ip"] = pending
        if self._observe_ip_locked(info):
            changed = True
        self.peers[peer_id] = info
        return info, is_new, was_offline, changed

    def mark_seen(self, peer_id: str, username: str, ip: str, pp_ver=None):
        """Catat bahwa peer baru saja terlihat (online). Field lain yang sudah
        tersimpan (mis. pp_ver_have, pubkey) dipertahankan.
        Return (info, is_new, was_offline, changed).
        Peer yang diblokir TIDAK pernah ditandai online (dipakai juga oleh PresenceService)."""
        with self.lock:
            existing = self.peers.get(peer_id)
            if existing is None and peer_id in self._auto_removed:
                # pong yang terlambat tidak boleh menghidupkan lagi peer yang baru dihapus otomatis
                return {}, False, False, False
            if existing is not None and (existing.get("blocked") or existing.get("ip_state") == IP_EXPIRED):
                # diblokir, atau IP-nya sudah dipakai peer lain: balasan dari IP itu bukan miliknya
                return dict(existing), False, False, False
            return self._mark_seen_locked(peer_id, username, ip, pp_ver)

    def reachable_ip(self, peer_id: str):
        """IP yang boleh dipakai mengirim ke `peer_id`, atau None (tidak dikenal, diblokir, belum
        punya IP, atau IP-nya 'expired' karena sudah dipakai peer lain)."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("blocked") or info.get("ip_state") == IP_EXPIRED:
                return None
            return info.get("ip") or None

    def _allow_new_peer_locked(self, ip: str) -> bool:
        """Batas kemunculan id BARU. Pemanggil memegang self.lock."""
        if len(self.peers) >= MAX_PEERS:
            return False
        now = time.monotonic()
        window = NEW_PEERS_PER_IP_WINDOW
        while self._new_global and now - self._new_global[0] > window:
            self._new_global.popleft()
        recent = self._new_by_ip.get(ip)
        if recent is not None:
            while recent and now - recent[0] > window:
                recent.popleft()
        if len(self._new_global) >= NEW_PEERS_GLOBAL or (recent is not None and len(recent) >= NEW_PEERS_PER_IP):
            return False
        self._new_global.append(now)
        self._new_by_ip.setdefault(ip, deque()).append(now)
        if len(self._new_by_ip) > 4096:   # buang IP yang sudah sepi
            self._new_by_ip = {k: v for k, v in self._new_by_ip.items() if v and now - v[-1] <= window}
        return True

    def _expire_ip_holders_locked(self, peer_id: str, ip: str) -> bool:
        """`peer_id` baru saja terbukti ada di `ip`: peer lain yang tercatat di IP yang sama tidak
        mungkin masih di sana. Tandai 'expired' + offline. True kalau ada yang berubah."""
        changed = False
        now = time.time()
        for other_id, other in self.peers.items():
            if other_id == peer_id or other.get("ip") != ip or other.get("ip_state") == IP_EXPIRED:
                continue
            other["ip_state"] = IP_EXPIRED
            if other.get("status") == STATUS_ONLINE:
                other["status"] = STATUS_OFFLINE
                other["last_checked"] = now
            changed = True
        return changed

    def roam(self, peer_id: str, ip: str) -> bool:
        """Peer terbukti (lewat enkripsi) mengirim dari `ip`: catat sebagai IP-nya sekarang.
        Pemanggil WAJIB sudah memverifikasi identitasnya. True kalau ada yang berubah."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("blocked"):
                return False
            if info.get("ip") == ip and info.get("ip_state") != IP_EXPIRED:
                return False
            info["ip"] = ip
            info["ip_state"] = IP_VERIFIED
            self._observe_ip_locked(info)
            self._expire_ip_holders_locked(peer_id, ip)
        self.save()
        return True

    def all_keyed_peers(self) -> list:
        """[(peer_id, xpk_base64)] SEMUA peer tak-diblokir yang punya public key X25519 (untuk
        mengenali pengirim yang IP-nya berubah). Yang online dan paling baru terlihat lebih dulu."""
        with self.lock:
            found = [(info.get("status") == STATUS_ONLINE, info.get("last_seen", 0), pid, info["xpk"])
                     for pid, info in self.peers.items() if info.get("xpk") and not info.get("blocked")]
        found.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [(pid, xpk) for _online, _seen, pid, xpk in found]

    def keyed_peers_by_ip(self, ip: str) -> list:
        """[(peer_id, xpk_base64)] untuk peer tak-diblokir yang IP-nya `ip` dan punya public key
        X25519. Yang online dan paling baru terlihat lebih dulu (IP DHCP bisa pindah tangan, jadi
        entri basi dengan IP yang sama mungkin ada)."""
        with self.lock:
            found = [(info.get("status") == STATUS_ONLINE, info.get("last_seen", 0), pid, info["xpk"])
                     for pid, info in self.peers.items()
                     if info.get("ip") == ip and info.get("xpk") and not info.get("blocked")
                     and info.get("ip_state") != IP_EXPIRED]
        found.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [(pid, xpk) for _online, _seen, pid, xpk in found]

    def admit(self, peer_id: str, username: str, ip: str, pp_ver=None,
              pk=None, ts=None, require_signed: bool = False, xpk=None,
              roaming: bool = False, ip_mismatch: bool = False) -> AdmitResult:
        """Gerbang TOFU + mark_seen dalam SATU operasi atomik di bawah lock.

        `pk` = public key (base64) dari paket yang tanda tangannya SUDAH lolos verifikasi,
        atau None untuk paket tanpa tanda tangan (peer versi lama). `xpk` = public key X25519
        dari paket yang sama (ikut ditandatangani, jadi terikat ke `pk`), atau None. `ts` = timestamp paket
        bertanda tangan itu (None kalau tanpa tanda tangan). Urutan cek:
          1. id diblokir            -> "blocked" (sebelum membandingkan kunci, supaya
                                       peer terblokir tidak memicu event berulang)
          2. tanpa tanda tangan     -> "unsigned_rejected" / "downgrade" / diterima 'unverified'
          3. kunci beda dari yang   -> "conflict": kunci baru hanya jadi `_pending_key`.
             dipercaya                 Peer TETAP trusted, jadi paket berkunci lama tetap
                                       jalan; pihak luar tidak bisa memutus peer asli hanya
                                       dengan mengirim kunci lain atas namanya.
          4. ts lebih lama dari     -> "stale"
             paket terakhir peer
          5. kunci sama / belum ada -> "ok" (kontak pertama otomatis dipercaya, TOFU)
        `ip_mismatch` = IP di paket != IP asal sementara roaming OFF. Paket seperti ini tetap
        melewati langkah 1-3 (supaya kunci yang berubah tetap memicu peringatan), tetapi sesudah
        itu ditolak dengan "ip_mismatch" SEBELUM menyentuh state apa pun (tanpa mark_seen, tanpa
        _last_ts, tanpa membuat peer baru, tanpa memindahkan IP).
        """
        with self.lock:
            existing = self.peers.get(peer_id)
            if existing is not None and existing.get("blocked"):
                return _rejected("blocked")
            stored = existing.get("pubkey") if existing is not None else None

            if pk is None:
                if require_signed:
                    return _rejected("unsigned_rejected")
                if stored:
                    return _rejected("downgrade")   # peer yang pernah bertanda tangan tidak boleh 'turun versi'
                extra = None if (existing and existing.get("key_state")) else {"key_state": "unverified"}
            else:
                if stored is not None and stored != pk:
                    return self._conflict_locked(existing, pk, xpk)
                if ip_mismatch:
                    return _rejected("ip_mismatch")
                if stored is None and not self._fp_expectation_ok_locked(peer_id, pk):
                    return _rejected("group_key_mismatch", notify=True)
                last_ts = existing.get("_last_ts") if existing is not None else None
                if ts is not None and last_ts is not None and ts < last_ts:
                    return _rejected("stale")
                # Roaming: pindah IP hanya untuk paket yang BENAR-BENAR lebih baru, supaya salinan
                # paket terakhir yang diputar ulang dari PC lain tidak memindahkan IP peer.
                if (roaming and ts is not None and last_ts is not None and ts == last_ts
                        and existing.get("ip") != ip):
                    return _rejected("stale")
                # Roaming OFF: peer dikenal (kunci sama) tiba-tiba muncul dari IP lain daripada yang
                # tercatat. IP TIDAK dipindahkan diam-diam; user diminta memutuskan (peringatan
                # "ip_changed"). Paket ini sudah lolos tanda tangan, IP-nya cocok dengan IP asal, dan
                # lolos cek urutan waktu, jadi hanya pemilik kunci yang bisa menghasilkannya.
                if (not roaming and stored is not None and existing.get("ip")
                        and existing.get("ip") != ip):
                    return self._ip_change_locked(existing, ip)
                extra = {"pubkey": pk, "key_state": "trusted"}
                if xpk is not None:
                    extra["xpk"] = xpk   # ditandatangani kunci Ed25519 yang dipercaya: aman diperbarui

            gone = self._auto_removed.get(peer_id) if existing is None else None
            if gone is not None and gone[0] == pk:
                # peer yang tadi dihapus otomatis muncul lagi dengan kunci yang sama
                if ts is not None and gone[1] is not None and ts < gone[1]:
                    return _rejected("stale")
            elif existing is None and not self._allow_new_peer_locked(ip):
                return _rejected("limited")

            info, is_new, was_offline, changed = self._mark_seen_locked(
                peer_id, username, ip, pp_ver, extra)
            if is_new:
                info[IDLE_NEW] = True
                self._auto_removed.pop(peer_id, None)
            # Paket ini membuktikan peer ada di `ip` SEKARANG: IP itu 'verified' untuknya dan
            # 'expired' untuk peer lain yang masih tercatat di sana.
            if info.get("ip_state") != IP_VERIFIED:
                info["ip_state"] = IP_VERIFIED
                changed = True
            if self._expire_ip_holders_locked(peer_id, ip):
                changed = True
            info.pop("_pending_ip", None)          # peer kembali/tetap di IP tercatat: usulan pindah IP basi
            info.pop("_pending_ip_notified", None)
            if pk is not None and ts is not None:
                info["_last_ts"] = ts   # langsung, BUKAN lewat `extra` (itu akan menandai changed tiap paket)
            return AdmitResult("ok", False, info, is_new, was_offline, changed)

    def depart(self, peer_id: str, pk: str, ts: int) -> bool:
        """Peer menyiarkan 'bye'. Hanya dipercaya kalau peer sudah dikenal, tidak diblokir,
        kuncinya SAMA dengan kunci tersimpan, dan ts tidak lebih lama dari paket bertanda
        tangan terakhir dari peer itu. Peer tidak dikenal tidak dibuatkan entri.
        Return True kalau status berubah (online/unknown -> offline)."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("blocked"):
                return False
            if not pk or info.get("pubkey") != pk:
                return False
            last_ts = info.get("_last_ts")
            if last_ts is not None and ts < last_ts:
                return False
            info["_last_ts"] = ts
            if info.get("status") == STATUS_OFFLINE:
                return False
            info["status"] = STATUS_OFFLINE
            info["last_checked"] = time.time()
            return True

    def _conflict_locked(self, existing, pk, xpk=None) -> AdmitResult:
        """Catat kunci yang berbeda sebagai pending. Hanya kunci PERTAMA yang ditampung
        (kunci acak berikutnya diabaikan, jadi dialog tidak bisa dibanjiri dan kunci yang
        sedang dilihat user tidak bisa tertukar). `notify` True hanya saat pending baru
        dibuat atau sudah lewat KEY_CONFLICT_RENOTIFY."""
        now = time.monotonic()
        pending = existing.get("_pending_key")
        notify = False
        if pending is None:
            existing["_pending_key"] = pk
            existing["_pending_xpk"] = xpk
            existing["_pending_notified"] = now
            notify = True
        elif pending == pk and now - existing.get("_pending_notified", now) >= KEY_CONFLICT_RENOTIFY:
            existing["_pending_notified"] = now
            notify = True
        return _rejected("conflict", notify)

    def _ip_change_locked(self, existing, ip) -> AdmitResult:
        """Catat IP baru sebagai `_pending_ip` (yang terbaru menggantikan yang lama: paketnya
        bertanda tangan kunci yang dipercaya). `notify` True hanya saat pending baru dibuat atau
        sudah lewat KEY_CONFLICT_RENOTIFY. IP tersimpan TIDAK berubah sampai user menerima."""
        now = time.monotonic()
        previous = existing.get("_pending_ip")
        existing["_pending_ip"] = ip
        notify = False
        if previous is None:
            existing["_pending_ip_notified"] = now
            notify = True
        elif now - existing.get("_pending_ip_notified", now) >= KEY_CONFLICT_RENOTIFY:
            existing["_pending_ip_notified"] = now
            notify = True
        return _rejected("ip_changed", notify)

    def promote_pending_ip(self, peer_id: str, ip: str) -> bool:
        """User menerima IP baru. Hanya berhasil kalau pending MASIH sama dengan IP yang
        ditampilkan ke user."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("blocked"):
                return False
            if not ip or info.get("_pending_ip") != ip:
                return False
            info["ip"] = ip
            info["ip_state"] = IP_VERIFIED
            info.pop("_pending_ip", None)
            info.pop("_pending_ip_notified", None)
            self._observe_ip_locked(info)
            self._expire_ip_holders_locked(peer_id, ip)
            return True

    def mark_offline(self, peer_id: str) -> bool:
        """Tandai satu peer offline (mis. pengecekan presence gagal).
        True kalau statusnya berubah (sebelumnya online ATAU unknown)."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("status") == STATUS_OFFLINE:
                return False
            info["status"] = STATUS_OFFLINE
            info["last_checked"] = time.time()
            return True

    def set_field(self, peer_id: str, key: str, value) -> bool:
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                return False
            info[key] = value
            return True

    # expire() sengaja DIHAPUS: tidak ada lagi timeout "diam N detik = offline".
    # Offline datang dari `bye` (depart) atau pengecekan presence (mark_offline).

    # ------------------------------------------------------------------
    # Kunci & blokir (dipanggil UI lewat LANMessenger)
    def get_key_info(self, peer_id: str):
        """Ringkasan status kunci untuk UI, atau None kalau peer tidak dikenal."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                return None
            pubkey = info.get("pubkey")
            pending = info.get("_pending_key")
            return {
                "username": info.get("username", ""),
                "state": info.get("key_state") or "unverified",
                "blocked": bool(info.get("blocked")),
                "fingerprint": key_fingerprint(pubkey) if pubkey else "",
                "pending_fingerprint": key_fingerprint(pending) if pending else "",
                "online": info.get("status") == STATUS_ONLINE,
                "ip": info.get("ip") or "",
                "pending_ip": info.get("_pending_ip") or "",
            }

    def list_identity_peers(self) -> list:
        """Peer untuk panel Security, dikelompokkan lewat field "category":
        "blocked"  = diblokir user;
        "pending"  = menunggu keputusan user (kunci baru `_pending_key` dan/atau IP baru `_pending_ip`);
        "trusted"  = kuncinya sudah dipercaya (TOFU / disetujui user).
        Peer tanpa kunci (versi lama, 'unverified') tidak masuk daftar mana pun."""
        out = []
        with self.lock:
            for pid, info in self.peers.items():
                pubkey = info.get("pubkey")
                pending_key = info.get("_pending_key")
                pending_ip = info.get("_pending_ip")
                if info.get("blocked"):
                    category = "blocked"
                elif pending_key or pending_ip:
                    category = "pending"
                elif pubkey and info.get("key_state") == "trusted":
                    category = "trusted"
                else:
                    continue
                out.append({
                    "id": pid,
                    "name": info.get("username") or pid[:8],
                    "ip": info.get("ip") or "",
                    "category": category,
                    "online": info.get("status") == STATUS_ONLINE,
                    "fingerprint": key_fingerprint(pubkey) if pubkey else "",
                    "pending_fingerprint": key_fingerprint(pending_key) if pending_key else "",
                    "pending_ip": pending_ip or "",
                    "verified": bool(info.get("key_verified")),
                })
        return out

    def promote_pending(self, peer_id: str, fingerprint: str) -> bool:
        """Jadikan kunci pending sebagai kunci trusted. Hanya berhasil kalau pending
        MASIH sama dengan yang fingerprint-nya ditampilkan ke user."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or info.get("blocked"):
                return False
            pending = info.get("_pending_key")
            if not pending or key_fingerprint(pending) != fingerprint:
                return False
            self._promote_pending_locked(info)
            return True

    def _promote_pending_locked(self, info) -> None:
        """Jadikan `_pending_key` kunci trusted. Pemanggil memegang self.lock dan sudah memastikan
        pending ada. Kunci berganti, jadi tanda "terverifikasi" untuk kunci lama dicabut."""
        info["pubkey"] = info["_pending_key"]
        info["key_state"] = "trusted"
        info.pop("key_verified", None)
        pending_xpk = info.pop("_pending_xpk", None)
        if pending_xpk:
            info["xpk"] = pending_xpk
        else:
            info.pop("xpk", None)   # kunci baru belum membawa xpk: tunggu discovery berikutnya
        info.pop("_pending_key", None)
        info.pop("_pending_notified", None)
        info.pop("_last_ts", None)        # kunci baru = pengirim baru, urutan waktu mulai dari nol

    def verify_key(self, peer_id: str, fp_hex: str) -> str:
        """Cocokkan sidik jari (32 hex huruf kecil) yang diterima lewat jalur lain dengan kunci
        yang tercatat untuk peer ini, lalu terapkan akibatnya. Return:
        "trusted_new_key" = cocok dengan kunci PENDING: dipercaya + terverifikasi;
        "unblocked"       = peer diblokir dan cocok dengan kunci tersimpan: dibuka blokirnya, trusted;
        "verified"        = cocok dengan kunci tersimpan: ditandai terverifikasi;
        "matches_old_key" = ada kunci pending, tetapi yang cocok kunci LAMA (pending mencurigakan;
                            tidak dipercaya, kunci lama ditandai terverifikasi);
        "mismatch" / "no_key" / "no_peer"."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                return "no_peer"
            stored = info.get("pubkey")
            pending = info.get("_pending_key")
            if not stored and not pending:
                return "no_key"
            if pending and not info.get("blocked") and fingerprint_hex(pending) == fp_hex:
                self._promote_pending_locked(info)
                info["key_verified"] = True
                return "trusted_new_key"
            if stored and fingerprint_hex(stored) == fp_hex:
                was_blocked = bool(info.get("blocked"))
                info["blocked"] = False
                info["key_state"] = "trusted"
                info["key_verified"] = True
                if was_blocked:
                    return "unblocked"
                return "matches_old_key" if pending else "verified"
            return "mismatch"

    def block(self, peer_id: str):
        """Blokir id ini dan langsung tandai offline. Return (dikenal, tadinya_online)."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None:
                return False, False
            was_online = info.get("status") == STATUS_ONLINE
            info["blocked"] = True
            info["status"] = STATUS_OFFLINE
            info.pop("_pending_key", None)
            info.pop("_pending_xpk", None)
            info.pop("_pending_notified", None)
            info.pop("_pending_ip", None)
            info.pop("_pending_ip_notified", None)
            return True, was_online

    def unblock(self, peer_id: str) -> bool:
        """Buka blokir. Peer tetap offline sampai ada discovery yang lolos."""
        with self.lock:
            info = self.peers.get(peer_id)
            if info is None or not info.get("blocked"):
                return False
            info["blocked"] = False
            return True
