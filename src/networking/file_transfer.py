"""FileTransferService: tawaran file (offer/accept/reject) + stream file lewat TCP.

Alur kirim:  file_offer (lewat port pesan) -> penerima balas file_accept /
file_reject -> kalau diterima, data file dialirkan lewat FILE_PORT.

Laporan progres (callback `on_file_progress(event)`), hanya untuk file biasa
(bukan foto profil). `event` adalah dict:
    transfer_id : id yang dilihat UI. Pengirim: id yang diberikan pemanggil.
                  Penerima: id dari pengirim.
    direction   : "send" | "receive"
    state       : "waiting"      pengirim menunggu persetujuan penerima
                  "transferring" data sedang mengalir
                  "done" | "rejected" | "failed"   (final)
    done, total : byte terkirim/diterima, dan total byte
    name        : nama file
    peer_id     : pengirim (receive) / tujuan (send private); None untuk grup/broadcast
    is_group, group_id, path
    is_folder   : True kalau yang dikirim satu folder (name = nama folder, total = jumlah byte semua
                  file, path = folder tujuan di penerima / folder sumber di pengirim)
Untuk grup/broadcast, satu transfer_id mewakili semua tujuan dan done/total adalah jumlah semuanya.
"""
import json
import os
import socket
import threading
import time
import uuid

from concurrent.futures import ThreadPoolExecutor

from config import reader as configreader
from data import userdata as userdata

from .sanitize import (AUTO_ACCEPT_EXTENSIONS, MAX_ID_LEN, PP_EXTENSIONS, VOICE_HEADER_BYTES,
                       VOICE_MAX_BYTES, clean_group_id, clean_str, find_peer_photo, looks_like_image,
                       looks_like_voicenote, safe_filename)
from .shared import (DOWNLOAD_DIR, FILE_PORT, MAX_FILE_HEADER_SIZE, MAX_PP_BYTES,
                     MESSAGE_PORT, PEER_PHOTO_DIR, _recv_exact, _send_framed_tcp,
                     get_channel, my_pp_version, prepare_listen_socket, run_async)
from .cipher import PREFIX_LEN, TAG_LEN
from .folder import MAX_FOLDER_FILES, safe_relpath, scan_folder

CHUNK_SIZE = 65536
SEND_STALL_TIMEOUT = 30.0       # detik tanpa kemajuan pada satu sendall sebelum pengiriman dibatalkan
PROGRESS_INTERVAL = 0.1        # detik antar laporan progres (supaya UI tidak banjir)
PP_REQUEST_COOLDOWN = 30.0     # detik minimal antar permintaan foto profil ke peer yang sama
PP_SERVE_COOLDOWN = 30.0       # detik minimal antar pengiriman foto kita ke peer yang sama
PP_SERVE_WORKERS = 4           # pekerja pengirim foto (menjawab req_pp)
PP_PUSH_WORKERS = 8            # pekerja dorong foto ke peer saat kita ganti foto
MAX_CONCURRENT_RECEIVES = 16   # koneksi data file yang diproses bersamaan
OFFER_TTL = 3600.0             # tawaran yang belum dijawab dibuang setelah ini
TRANSFER_TTL = 600.0           # tawaran yang sudah disetujui tapi datanya tak kunjung datang
MAX_OFFERS_PER_SENDER = 20
MAX_OFFERS_TOTAL = 200
RESULT_TIMEOUT = 30.0          # detik pengirim menunggu file_result dari penerima setelah data terkirim
RESULT_SEND_ATTEMPTS = 3       # penerima mengulang pengiriman file_result bila gagal
RESULT_RETRY_DELAY = 1.0
LISTEN_RETRY_MIN = 0.5
LISTEN_RETRY_MAX = 10.0
LISTEN_MAX_ACCEPT_ERRORS = 5

# Format aliran data file (selalu terenkripsi, lihat networking/cipher.py), protokol v3:
#   [16 byte salt aliran acak]
#   lalu frame: [4 byte panjang][ciphertext + tag 16 byte]
#     frame seq 0     = header JSON
#     frame seq 1..N  = potongan data <= CHUNK_SIZE
# Kunci aliran diturunkan dari salt (dan arah pengirim -> penerima); nonce = seq (counter). seq juga
# masuk AAD dan tidak dikirim, jadi frame yang dibuang, diulang, atau ditukar urutannya gagal
# verifikasi tag.
#
# Hasil akhir: setelah SEMUA data diterima (atau gagal), penerima mengirim paket kontrol `file_result`
# {transfer_id, ok} ke pengirim. Pengirim baru melaporkan "done" bila ok=True; tanpa konfirmasi
# (RESULT_TIMEOUT) transfer dianggap gagal, karena sendall() yang selesai hanya berarti data masuk
# buffer OS.
#
# Folder memakai satu koneksi dengan format yang sama; header (seq 0) membawa folder=true, lalu
# tiap file adalah: frame catatan {"rel": "sub/a.txt", "size": n} diikuti frame data sebanyak n byte,
# dan diakhiri frame catatan {"end": true}. Tanpa penanda akhir, penerima menganggap transfer gagal.
MAX_DATA_FRAME = CHUNK_SIZE + TAG_LEN
MAX_HEADER_FRAME = MAX_FILE_HEADER_SIZE + TAG_LEN


def auto_accept_safe_files_enabled() -> bool:
    """[transfer] auto_accept_safe_files (dibaca tiap dipakai). Belum ada di config = aktif; nilai yang
    tidak bisa dibaca = tidak aktif (semua file minta persetujuan)."""
    try:
        return configreader.config.getboolean("transfer", "auto_accept_safe_files", fallback=True)
    except Exception:
        return False


def _recv_frame(conn, max_len: int) -> bytes:
    """Baca satu frame [4 byte panjang][ciphertext]. Raise ValueError kalau ukurannya tidak wajar."""
    frame_len = int.from_bytes(_recv_exact(conn, 4), "big")
    if frame_len <= TAG_LEN or frame_len > max_len:
        raise ValueError(f"unreasonable frame size ({frame_len} bytes)")
    return _recv_exact(conn, frame_len)


_unique_path = userdata.unique_path


def _claim_unique_path(path: str) -> str:
    """Seperti unique_path, tapi nama akhirnya DIPESAN secara atomik (file kosong dibuat dengan O_EXCL).
    Dua transfer yang selesai bersamaan dengan nama sama tidak lagi memilih nama akhir yang sama
    dan saling menimpa; file kosong itu lalu diganti isinya oleh replace_file."""
    stem, ext = os.path.splitext(path)
    candidate, n = path, 0
    while True:
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            n += 1
            candidate = f"{stem} ({n}){ext}"
            continue
        os.close(fd)
        return candidate


def _claim_unique_dir(path: str) -> str:
    """Buat folder `path` (atau 'path (1)', 'path (2)', ...) secara atomik dan kembalikan namanya."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    candidate, n = path, 0
    while True:
        try:
            os.mkdir(candidate)
            return candidate
        except FileExistsError:
            n += 1
            candidate = f"{path} ({n})"


class _Throttle:
    def __init__(self, interval: float = PROGRESS_INTERVAL):
        self._interval = interval
        self._last = 0.0

    def ready(self) -> bool:
        now = time.monotonic()
        if now - self._last >= self._interval:
            self._last = now
            return True
        return False


class _SendTracker:
    """Satu transfer yang terlihat di UI. Bisa ke banyak tujuan (grup/broadcast):
    progres dan status akhir digabung jadi satu laporan."""

    def __init__(self, service, transfer_id, filepath, filesize, n_targets,
                 peer_id=None, is_group=False, group_id="", is_folder=False):
        self._service = service
        self.transfer_id = transfer_id
        self.filepath = filepath
        self.is_folder = is_folder
        self.name = os.path.basename(os.path.normpath(filepath)) or filepath
        self.filesize = filesize
        self.peer_id = peer_id
        self.is_group = is_group
        self.group_id = group_id
        self._done = [0] * n_targets
        self._outcome = [None] * n_targets
        self._transferring = False
        self.final_state = None
        self._lock = threading.Lock()
        self._throttle = _Throttle()
        self._emit("waiting")

    def _emit(self, state: str):
        self._service._emit_progress(
            transfer_id=self.transfer_id, direction="send", state=state,
            done=sum(self._done), total=self.filesize * len(self._done),
            name=self.name, peer_id=self.peer_id, is_group=self.is_group,
            group_id=self.group_id, path=self.filepath, is_folder=self.is_folder,
        )

    def progress(self, idx: int, done: int):
        with self._lock:
            self._done[idx] = done
            self._transferring = True
            ready = self._throttle.ready()
        if ready:
            self._emit("transferring")

    def finish(self, idx: int, outcome: str):
        """outcome: "done" | "rejected" | "failed"."""
        with self._lock:
            self._outcome[idx] = outcome
            if outcome == "done":
                self._done[idx] = self.filesize
            finished = all(o is not None for o in self._outcome)
            self.final_state = None
            if finished:
                if "done" in self._outcome:
                    self.final_state = "done"
                elif all(o == "rejected" for o in self._outcome):
                    self.final_state = "rejected"
                else:
                    self.final_state = "failed"
        if self.final_state:
            self._emit(self.final_state)
        elif self._throttle.ready():
            self._emit("transferring" if self._transferring else "waiting")

    def fail_no_targets(self):
        self.final_state = "failed"
        self._emit("failed")


class FileTransferService:
    def __init__(self, ctx, peers):
        self.ctx = ctx
        self.peers = peers
        self.pending_offers = {}      # transfer_id -> {"event", "status", "ip"}  (sisi pengirim)
        # sisi penerima: tawaran yang sudah diterima tetapi belum dijawab, dan
        # tawaran yang sudah disetujui. Header di FILE_PORT harus cocok dengan keduanya.
        self._offered = {}            # transfer_id -> {"size", "is_pp", "t", "ip", ...}
        self._offer_lock = threading.Lock()   # melindungi _offered DAN pending_transfers
        self.pending_transfers = {}   # transfer_id -> {"path", "size", "is_pp", "auto", "ip", "t", ...}
        # sisi pengirim: transfer yang datanya sudah/sedang dikirim dan menunggu hasil akhir dari penerima
        self._results = {}            # transfer_id -> {"event", "ok", "reason", "ip", "peer_id"}
        self._results_lock = threading.Lock()
        self._listen_error = None
        self._pp_last_request = {}
        self._pp_checked = set()      # peer yang fotonya sudah kita cek di sesi ini
        self._pp_served = {}          # peer -> waktu terakhir kita mengirim foto ke dia
        self._pp_lock = threading.Lock()
        self._pp_pool = ThreadPoolExecutor(max_workers=PP_SERVE_WORKERS, thread_name_prefix="pp-serve")
        self._pp_push_pool = ThreadPoolExecutor(max_workers=PP_PUSH_WORKERS, thread_name_prefix="pp-push")
        self._recv_sem = threading.BoundedSemaphore(MAX_CONCURRENT_RECEIVES)

    def message_handlers(self) -> dict:
        """Tipe paket yang ditangani service ini (didaftarkan ke MessageService)."""
        return {
            "file_offer": self._on_file_offer,
            "file_accept": self._on_file_accept,
            "file_reject": self._on_file_reject,
            "file_request": self._on_file_request,
            "file_result": self._on_file_result,
            "req_pp": self._on_req_pp,
        }

    def start(self):
        self.ctx.spawn(self._listen)

    def stop(self):
        for pool in (self._pp_pool, self._pp_push_pool):
            pool.shutdown(wait=False, cancel_futures=True)

    def _emit_progress(self, **event):
        callback = self.ctx.callbacks.on_file_progress
        if callback:
            try:
                callback(event)
            except Exception as e:
                userdata.log_exception("Callback on_file_progress error", e, "ERROR")

    # ------------------------------------------------------------------
    # Handler paket kontrol
    @staticmethod
    def _default_save_path(sender_id, filename, is_pp: bool, is_voicenote: bool = False) -> str:
        name = safe_filename(filename)
        if is_voicenote:
            return os.path.join(userdata.VOICE_DIR, name)    # pesan suara: folder data aplikasi, bukan Downloads
        if is_pp:
            ext = os.path.splitext(name)[1].lower()
            if ext not in PP_EXTENSIONS:
                ext = ".jpg"
            return os.path.join(PEER_PHOTO_DIR, f"{userdata.file_stem_for_id(sender_id)}{ext}")
        return os.path.join(userdata.DOWNLOAD_DIR, name)     # dibaca saat dipakai: ikut perubahan pengguna

    def _sender_in_group(self, sender_id: str, group_id: str) -> bool:
        """True kalau grup dikenal UI dan pengirim tercatat sebagai anggotanya."""
        lookup = self.ctx.group_lookup
        if not group_id or lookup is None:
            return False
        try:
            info = lookup(group_id)
        except Exception as _exc:
            userdata.log_ignored("_sender_in_group", _exc)
            return False
        return bool(info) and sender_id in (info.get("members") or ())

    def _on_file_offer(self, packet, addr):
        sender_id = clean_str(packet.get("id"), MAX_ID_LEN)
        if not sender_id:
            userdata.log(f"[WARN] File offer from {addr[0]} has no sender id, ignored.")
            return
        # Untuk tawaran grup, id pengirim sudah dicocokkan dengan IP oleh MessageService._dispatch.
        is_group = bool(packet.get("is_group", False))
        group_id = ""
        if is_group:
            group_id = clean_group_id(packet.get("group_id"))
            if not self._sender_in_group(sender_id, group_id):
                userdata.log(f"[WARN] Group file offer from {addr[0]} ignored: unknown group or the sender is not a member.")
                return
        transfer_id = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        if not transfer_id:
            userdata.log(f"[WARN] File offer from {addr[0]} has no transfer_id, ignored.")
            return
        try:
            filesize = int(packet.get("size", 0))
        except (TypeError, ValueError):
            userdata.log(f"[WARN] File offer from {addr[0]} has an invalid size, ignored.")
            return
        if filesize < 0:
            userdata.log(f"[WARN] File offer from {addr[0]} has a negative size, ignored.")
            return
        is_pp = bool(packet.get("is_pp", False))
        is_voicenote = bool(packet.get("is_voicenote", False))
        name = safe_filename(packet.get("name"))
        is_folder = bool(packet.get("is_folder", False))
        file_count = 0
        if is_folder:
            try:
                file_count = int(packet.get("file_count", 0))
            except (TypeError, ValueError):
                file_count = 0
            if is_pp or file_count < 1 or file_count > MAX_FOLDER_FILES:
                userdata.log(f"[WARN] Folder offer from {addr[0]} rejected (invalid file count).")
                self._reply_ip(addr[0], {"type": "file_reject", "id": self.ctx.my_id, "transfer_id": transfer_id},
                               sender_id)
                return
        if is_pp:
            # Foto profil: kecil, bergambar, dan hanya dari pengirim itu sendiri (bukan grup).
            if is_group or filesize <= 0 or filesize > MAX_PP_BYTES \
                    or os.path.splitext(name)[1].lower() not in PP_EXTENSIONS:
                userdata.log(f"[WARN] Profile photo from {addr[0]} rejected (invalid size/type).")
                self._reply_ip(addr[0], {"type": "file_reject", "id": self.ctx.my_id, "transfer_id": transfer_id},
                               sender_id)
                return
        if is_voicenote:
            # Pesan suara: bukan folder / foto profil, WAV, ukuran masuk akal (maks 5 menit). Isi WAV-nya
            # diperiksa lagi sesudah selesai diterima.
            if (is_pp or is_folder or filesize <= VOICE_HEADER_BYTES or filesize > VOICE_MAX_BYTES
                    or os.path.splitext(name)[1].lower() != ".wav"):
                userdata.log(f"[WARN] Voice message from {addr[0]} rejected (invalid size/type).")
                self._reply_ip(addr[0], {"type": "file_reject", "id": self.ctx.my_id, "transfer_id": transfer_id},
                               sender_id)
                return
        max_size_bytes = configreader.max_auto_download_mb * 1024 * 1024
        if not self._remember_offer(transfer_id, filesize, is_pp, sender_id, is_group, group_id, addr[0],
                                    name=name, is_folder=is_folder, file_count=file_count,
                                    is_voicenote=is_voicenote):
            userdata.log(f"[WARN] Too many pending file offers from {addr[0]}, new offer rejected.")
            self._reply_ip(addr[0], {"type": "file_reject", "id": self.ctx.my_id, "transfer_id": transfer_id},
                           sender_id)
            return

        ext = os.path.splitext(name)[1].lower()
        # Terima otomatis hanya jenis file yang aman DAN kecil. Selain itu (exe, lnk, js, ...)
        # selalu lewat persetujuan user. Folder SELALU lewat persetujuan: isinya bebas.
        # Pesan suara ikut aturan yang sama dengan file aman lainnya: otomatis kalau "auto accept safe
        # files" aktif dan ukurannya di bawah batas auto-download; selain itu minta persetujuan.
        if not is_folder and (is_pp or (auto_accept_safe_files_enabled() and filesize <= max_size_bytes
                                        and (ext in AUTO_ACCEPT_EXTENSIONS or is_voicenote))):
            save_path = self._default_save_path(sender_id, name, is_pp, is_voicenote)
            if not is_pp:
                save_path = _unique_path(save_path)   # jangan menimpa file yang sudah ada
            self.accept_file_offer(sender_id, transfer_id, save_path, fallback_ip=addr[0], auto=True)
        else:
            callback = self.ctx.callbacks.on_file_offer
            if callback:
                # nama file dibersihkan dulu sebelum sampai ke UI
                callback(sender_id, {**packet, "name": name, "size": filesize,
                                     "is_folder": is_folder, "file_count": file_count})

    def _answer_offer(self, packet, addr, status: str):
        # packet["id"] sudah diverifikasi MessageService._dispatch (id dikenal & IP cocok).
        # Jawaban hanya sah dari IP yang memang kita tawari file itu.
        offer = self.pending_offers.get(clean_str(packet.get("transfer_id"), MAX_ID_LEN))
        if offer and offer.get("ip") == addr[0] and offer.get("peer_id") in (None, packet.get("id")):
            offer["status"] = status
            offer["event"].set()

    def _on_file_accept(self, packet, addr):
        self._answer_offer(packet, addr, "accepted")

    def _on_file_reject(self, packet, addr):
        self._answer_offer(packet, addr, "rejected")

    def _on_file_request(self, packet, addr):
        """Penerima yang tadi menolak (atau tawarannya kedaluwarsa) meminta file itu lagi.
        packet["id"] sudah diverifikasi MessageService._dispatch (id dikenal, IP cocok, tidak diblokir).
        Di sini hanya diteruskan ke UI; UI-lah yang memeriksa bahwa tawaran itu memang milik kita,
        ditujukan ke peer ini, dan filenya masih ada. File TIDAK dikirim otomatis: penerima tetap
        harus menyetujui tawaran baru."""
        transfer_id = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        peer_id = packet.get("id")
        if not transfer_id or not isinstance(peer_id, str):
            userdata.log("[WARN] file_request without a valid transfer_id/id from "
                         f"{addr[0]}, ignored.")
            return
        userdata.log(f"[INFO] file_request received from {peer_id!r} ({addr[0]}) for transfer {transfer_id}")
        callback = self.ctx.callbacks.on_file_request
        if callback:
            try:
                callback({"id": peer_id, "transfer_id": transfer_id})
            except Exception as e:
                userdata.log_exception("Callback on_file_request error", e, "ERROR")

    def request_file(self, peer_id: str, transfer_id: str) -> bool:
        """Minta pengirim `peer_id` mengirim ulang tawaran file `transfer_id`. False kalau peer
        tidak dikenal / tidak punya IP yang sah."""
        peer = self.peers.get(peer_id)
        ip = self.peers.reachable_ip(peer_id) if peer is not None else None
        if ip is None:
            userdata.log(f"[WARN] request_file: peer {peer_id!r} is unknown or has no valid IP.")
            return False
        userdata.log(f"[INFO] request_file: requesting transfer {transfer_id} from {peer_id!r} ({ip})")
        self._reply_ip(ip, {"type": "file_request", "id": self.ctx.my_id, "transfer_id": transfer_id}, peer_id)
        return True

    # ------------------------------------------------------------------
    # Hasil akhir penerimaan (konfirmasi dari penerima)
    def _register_result(self, transfer_id: str, ip: str, peer_id):
        with self._results_lock:
            self._results[transfer_id] = {"event": threading.Event(), "ok": None, "reason": "",
                                          "ip": ip, "peer_id": peer_id}

    def _drop_result(self, transfer_id: str):
        with self._results_lock:
            self._results.pop(transfer_id, None)

    def _await_result(self, transfer_id: str, timeout: float = RESULT_TIMEOUT):
        """Tunggu file_result dari penerima. Return (ok, reason); ok None = tidak ada konfirmasi."""
        with self._results_lock:
            entry = self._results.get(transfer_id)
        if entry is None:
            return None, "not registered"
        entry["event"].wait(timeout)
        return entry["ok"], entry["reason"]

    def _on_file_result(self, packet, addr):
        # packet["id"] sudah diverifikasi MessageService._dispatch (id dikenal, kunci cocok, IP cocok).
        # Hasil hanya sah dari IP DAN peer yang memang kita kirimi transfer itu.
        transfer_id = clean_str(packet.get("transfer_id"), MAX_ID_LEN)
        with self._results_lock:
            entry = self._results.get(transfer_id)
            if entry is None or entry["ip"] != addr[0] or entry["peer_id"] not in (None, packet.get("id")):
                return
            entry["ok"] = bool(packet.get("ok"))
            entry["reason"] = clean_str(packet.get("reason"), 40)
        entry["event"].set()

    def _send_result(self, sender_id: str, ip: str, transfer_id: str, ok: bool, reason: str = ""):
        """Penerima melapor ke pengirim (di thread latar; diulang bila gagal terkirim)."""
        payload = {"type": "file_result", "id": self.ctx.my_id, "transfer_id": transfer_id, "ok": bool(ok)}
        if reason:
            payload["reason"] = reason

        def worker():
            for attempt in range(RESULT_SEND_ATTEMPTS):
                if _send_framed_tcp(ip, MESSAGE_PORT, payload, 5.0, sender_id):
                    return
                if attempt + 1 < RESULT_SEND_ATTEMPTS and self.ctx.wait(RESULT_RETRY_DELAY):
                    return
            userdata.log(f"[WARN] The result of transfer {transfer_id} could not be sent to {ip}.")
        run_async(worker)

    def _on_req_pp(self, packet, addr):
        sender_id = packet.get("id")      # sudah diverifikasi: dikenal, tidak diblokir, IP cocok
        path = configreader.my_pp_path
        if not path or not os.path.exists(path):
            return
        now = time.monotonic()
        with self._pp_lock:
            if now - self._pp_served.get(sender_id, -PP_SERVE_COOLDOWN) < PP_SERVE_COOLDOWN:
                return
            self._pp_served[sender_id] = now
        try:
            self._pp_pool.submit(self._serve_pp, addr[0], path, sender_id)
        except RuntimeError:
            pass   # aplikasi sedang menutup

    def _serve_pp(self, target_ip: str, path: str, peer_id=None):
        try:
            outcome = self._send_file_to_ip(target_ip, path, is_pp=True, peer_id=peer_id)
        except Exception as e:
            userdata.log(f"[WARN] Failed to send the profile photo to {target_ip}: {type(e).__name__}: {e}")
            return
        if outcome != "done":
            userdata.log(f"[WARN] Profile photo to {target_ip} was not delivered ({outcome}).")

    # ------------------------------------------------------------------
    # Balasan terhadap tawaran
    def _purge_locked(self, now: float):
        for tid in [t for t, o in self._offered.items() if now - o["t"] > OFFER_TTL]:
            self._offered.pop(tid, None)           # tawaran basi yang tidak pernah dijawab
        for tid in [t for t, o in self.pending_transfers.items() if now - o["t"] > TRANSFER_TTL]:
            old = self.pending_transfers.pop(tid, None)  # disetujui tapi datanya tak pernah datang
            if old and old.get("is_folder"):
                try:
                    os.rmdir(old["path"])    # folder tujuan yang tadi dibuat dan tetap kosong
                except OSError as _exc:
                    userdata.log_ignored("_purge_locked", _exc)

    def _remember_offer(self, transfer_id: str, size: int, is_pp: bool, sender_id: str,
                        is_group: bool, group_id: str, ip: str, name: str = "",
                        is_folder: bool = False, file_count: int = 0, is_voicenote: bool = False) -> bool:
        """Catat tawaran masuk. False kalau pengirim ini sudah punya terlalu banyak
        tawaran tertunda (mencegah memori membengkak oleh pengirim yang usil)."""
        now = time.monotonic()
        with self._offer_lock:
            self._purge_locked(now)
            if len(self._offered) >= MAX_OFFERS_TOTAL:
                return False
            if sum(1 for o in self._offered.values() if o["sender_id"] == sender_id) >= MAX_OFFERS_PER_SENDER:
                return False
            self._offered[transfer_id] = {"size": size, "is_pp": is_pp, "t": now, "ip": ip,
                                          "sender_id": sender_id, "is_group": is_group, "group_id": group_id,
                                          "name": name, "is_folder": is_folder, "count": file_count,
                                          "is_voicenote": is_voicenote}
        return True

    def accept_file_offer(self, peer_id: str, transfer_id: str, save_path: str,
                          fallback_ip: str = None, auto: bool = False):
        """Setujui tawaran. Untuk folder, `save_path` adalah folder tujuan yang diinginkan: folder
        dibuat sekarang (nama dibuat unik) dan path akhirnya DIKEMBALIKAN. None kalau gagal."""
        now = time.monotonic()
        with self._offer_lock:
            offer = self._offered.pop(transfer_id, None)
        if offer is None:
            userdata.log(f"[WARN] Accepting offer {transfer_id!r} cancelled: the offer is unknown or has expired.")
            return None
        if offer.get("is_folder"):
            try:
                save_path = _claim_unique_dir(save_path)
            except OSError as e:
                userdata.log(f"[WARN] The destination folder could not be created ({type(e).__name__}: {e}), folder offer rejected.")
                self._reply_ip(offer["ip"], {"type": "file_reject", "id": self.ctx.my_id,
                                             "transfer_id": transfer_id}, offer["sender_id"])
                return None
        with self._offer_lock:
            self.pending_transfers[transfer_id] = {
                "path": save_path, "size": offer["size"], "is_pp": offer["is_pp"], "auto": auto,
                "sender_id": offer["sender_id"], "is_group": offer["is_group"],
                "group_id": offer["group_id"], "ip": offer["ip"], "t": now,
                "name": offer.get("name", ""), "is_folder": offer.get("is_folder", False),
                "count": offer.get("count", 0), "is_voicenote": offer.get("is_voicenote", False),
            }
        self._reply_ip(offer["ip"], {"type": "file_accept", "id": self.ctx.my_id, "transfer_id": transfer_id},
                       offer["sender_id"])
        return save_path

    def reject_file_offer(self, peer_id: str, transfer_id: str, fallback_ip: str = None):
        with self._offer_lock:
            offer = self._offered.pop(transfer_id, None)
        ip = offer["ip"] if offer else None
        if ip:
            self._reply_ip(ip, {"type": "file_reject", "id": self.ctx.my_id, "transfer_id": transfer_id},
                           offer["sender_id"])

    @staticmethod
    def _reply_ip(ip: str, payload: dict, peer_id=None):
        run_async(_send_framed_tcp, ip, MESSAGE_PORT, payload, 5.0, peer_id)

    # ------------------------------------------------------------------
    # Foto profil
    def request_pp(self, peer_id: str):
        """Minta foto profil peer (peer akan mengirimnya sebagai file is_pp)."""
        ip = self.peers.reachable_ip(peer_id)
        if ip is None:
            return
        payload = {"type": "req_pp", "id": self.ctx.my_id}
        run_async(_send_framed_tcp, ip, MESSAGE_PORT, payload, 5.0, peer_id)

    def request_pp_if_stale(self, peer_id: str):
        """Dipanggil Discovery saat versi foto yang disiarkan peer beda dari yang kita punya.

        Kebijakan: foto peer hanya dicek SEKALI per sesi aplikasi (saat peer pertama terlihat
        setelah kita dibuka). Sesudah itu foto hanya berubah kalau peer mendorongnya sendiri
        karena dia mengganti foto. Pengecualian: file foto lokal hilang -> boleh minta lagi."""
        now = time.monotonic()
        with self._pp_lock:
            if peer_id in self._pp_checked and find_peer_photo(peer_id):
                return
            if now - self._pp_last_request.get(peer_id, -PP_REQUEST_COOLDOWN) < PP_REQUEST_COOLDOWN:
                return
            self._pp_checked.add(peer_id)
            self._pp_last_request[peer_id] = now
        self.request_pp(peer_id)

    def broadcast_pp_update(self):
        """Dorong foto profil kita ke peer yang SEDANG online dan tidak diblokir (dipanggil
        hanya saat kita mengganti foto). Peer yang offline mengambilnya sendiri saat
        aplikasinya dibuka berikutnya. Pengiriman lewat pool tetap, bukan satu thread per peer."""
        path = configreader.my_pp_path
        if not path or not os.path.exists(path):
            return
        for peer_id, info in self.peers.snapshot().items():
            if info.get("blocked") or info.get("status") != "online":
                continue
            try:
                self._pp_push_pool.submit(self.send_file, peer_id, path, True)
            except RuntimeError:
                return

    def forget_peer(self, peer_id: str):
        """Hapus foto lokal peer dan catatan sesinya (dipakai saat peer dihapus)."""
        with self._pp_lock:
            self._pp_checked.discard(peer_id)
            self._pp_last_request.pop(peer_id, None)
            self._pp_served.pop(peer_id, None)
        self._remove_stale_profile_files(peer_id, keep_path="")

    @staticmethod
    def _remove_stale_profile_files(sender_id: str, keep_path: str):
        """Hapus foto lama peer yang berbeda ekstensi (mis. .png lama saat yang baru .jpg).
        Nama dicocokkan PERSIS (stem x ekstensi), tidak lewat listdir/awalan."""
        stem = userdata.file_stem_for_id(sender_id)
        keep = os.path.abspath(keep_path) if keep_path else None
        for ext in PP_EXTENSIONS:
            full = os.path.join(PEER_PHOTO_DIR, stem + ext)
            if keep and os.path.abspath(full) == keep:
                continue
            try:
                os.remove(full)
            except OSError as _exc:
                userdata.log_ignored("_remove_stale_profile_files", _exc)

    # ------------------------------------------------------------------
    # PENERIMAAN file
    def _open_listen_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            prepare_listen_socket(sock)
            sock.bind(("", FILE_PORT))
            sock.listen(100)
        except OSError as e:
            sock.close()
            self._listen_error = e
            return None
        return sock

    def _listen(self):
        """Listener data file. Tahan galat sementara: gagal bind atau galat accept() beruntun membuat
        socket DIBANGUN ULANG (jeda naik sampai LISTEN_RETRY_MAX); hanya shutdown yang mengakhiri loop."""
        delay, failures = LISTEN_RETRY_MIN, 0
        while self.ctx.running:
            sock = self._open_listen_socket()
            if sock is None:
                failures += 1
                if failures == 1 or failures % 6 == 0:
                    userdata.log(f"[ERROR] Failed to bind file port {FILE_PORT}: {self._listen_error}. "
                                 "The port may be in use by another process; retrying automatically.")
                if self.ctx.wait(delay):
                    return
                delay = min(delay * 2, LISTEN_RETRY_MAX)
                continue
            if failures:
                userdata.log(f"[INFO] File listener (TCP) is active again on port {FILE_PORT}.")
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
            userdata.log("[WARN] File listener stopped because accept() kept failing; the socket is being rebuilt.")
            if self.ctx.wait(LISTEN_RETRY_MIN):
                return

    def _accept_loop(self, sock):
        errors = 0
        while self.ctx.running:
            try:
                conn, addr = sock.accept()
            except OSError as e:
                if not self.ctx.running:
                    return
                errors += 1
                if errors >= LISTEN_MAX_ACCEPT_ERRORS:
                    userdata.log(f"[WARN] accept() for file data failed {errors} times in a row: {type(e).__name__}: {e}")
                    return
                if self.ctx.wait(0.2):
                    return
                continue
            errors = 0
            # Tiap koneksi di thread sendiri: satu pengirim lambat/putus
            # tidak menahan atau mematikan listener.
            run_async(self._receive_file, conn, addr)

    def _has_pending_from(self, ip: str) -> bool:
        with self._offer_lock:
            self._purge_locked(time.monotonic())
            return any(o["ip"] == ip for o in self.pending_transfers.values())

    def _receive_file(self, conn: socket.socket, addr):
        # Koneksi data hanya berarti kalau kita memang sudah menyetujui tawaran dari IP ini.
        # Selain itu dibuang sebelum satu byte pun dibaca.
        if not self._has_pending_from(addr[0]):
            userdata.log(f"[WARN] File data connection from {addr[0]} has no approved offer, closed.")
            conn.close()
            return
        if not self._recv_sem.acquire(blocking=False):
            userdata.log(f"[WARN] Too many simultaneous file receptions, connection from {addr[0]} closed.")
            conn.close()
            return
        try:
            self._receive_file_locked(conn, addr)
        finally:
            self._recv_sem.release()

    def _receive_file_locked(self, conn: socket.socket, addr):
        save_path = None
        complete = False
        base_event = None   # terisi kalau transfer ini diumumkan ke UI
        result_to = None    # (sender_id, transfer_id): terisi begitu tawarannya cocok; hasil akhir dilaporkan
        ok, reason = False, "error"
        try:
            conn.settimeout(15.0)
            prefix = _recv_exact(conn, PREFIX_LEN)
            header_ct = _recv_frame(conn, MAX_HEADER_FRAME)
            # Header WAJIB terenkripsi dengan kunci file pasangan. Pengirim dikenali dari IP asal;
            # kunci kandidat dicoba, dan hanya kunci yang benar yang lolos verifikasi tag.
            opener = authed_id = header_data = None
            try:
                candidates = get_channel().file_openers_for_ip(addr[0], prefix)
            except Exception as e:
                userdata.log(f"[WARN] File data connection from {addr[0]} rejected: {e}")
                return
            for cand_id, cand_opener in candidates:
                try:
                    header_data = cand_opener.open(header_ct)
                except Exception:
                    continue
                opener, authed_id = cand_opener, cand_id
                break
            if opener is None:
                userdata.log(f"[WARN] File header from {addr[0]} could not be decrypted, connection rejected.")
                return
            header = json.loads(header_data.decode("utf-8"))

            filename = header["name"]
            sender_id = clean_str(header["id"], MAX_ID_LEN)
            filesize = int(header["size"])
            if filesize < 0:
                raise ValueError("negative file size")
            is_pp = bool(header.get("is_pp", False))
            transfer_id = clean_str(str(header.get("transfer_id") or ""), MAX_ID_LEN)
            is_group = bool(header.get("is_group", False))
            group_id = clean_str(header.get("group_id", ""), MAX_ID_LEN)
            pp_ver = clean_str(header.get("pp_ver", ""), 40) if is_pp else ""

            # Hanya transfer yang sebelumnya ditawarkan DAN disetujui yang boleh menulis file,
            # dan ukuran/jenisnya harus sama dengan tawarannya.
            with self._offer_lock:
                entry = self.pending_transfers.get(transfer_id) if transfer_id else None
                if entry is None:
                    userdata.log(f"[WARN] File data from {addr[0]} has no approved offer, connection rejected.")
                    return
                if (entry["ip"] != addr[0] or filesize != entry["size"] or is_pp != entry["is_pp"]
                        or sender_id != entry["sender_id"] or sender_id != authed_id
                        or bool(header.get("folder", False)) != bool(entry.get("is_folder"))
                        or bool(header.get("is_voicenote", False)) != bool(entry.get("is_voicenote"))):
                    userdata.log(f"[WARN] File header from {addr[0]} does not match its offer, connection rejected.")
                    return
                self.pending_transfers.pop(transfer_id, None)
            result_to = (sender_id, transfer_id)
            # Asal file (siapa pengirimnya, grup mana) diambil dari tawaran yang sudah
            # diverifikasi, bukan dari header yang bisa diisi sembarang.
            is_group = entry["is_group"]
            group_id = entry["group_id"]
            save_path = entry["path"]
            if entry.get("is_folder"):
                ok = bool(self._receive_folder(conn, opener, entry, transfer_id, addr))
                reason = "" if ok else "incomplete"
                return
            # Ditulis dulu ke .part, baru dipindah saat lengkap. Nama .part UNIK per transfer: dua
            # transfer dengan nama file sama (mis. dua peer mengirim "scan.pdf") tidak berbagi
            # satu .part dan tidak saling menimpa atau menghapus.
            tmp_path = f"{save_path}.{uuid.uuid4().hex[:8]}.part"
            os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)

            throttle = _Throttle()
            if not is_pp:
                base_event = dict(
                    transfer_id=transfer_id, direction="receive", name=safe_filename(filename),
                    peer_id=sender_id, is_group=is_group, group_id=group_id,
                    path=save_path, total=filesize,
                )
                self._emit_progress(state="transferring", done=0, **base_event)

            conn.settimeout(60.0)  # batas diam antar-potongan data
            received = 0
            try:
                with open(tmp_path, "wb") as f:
                    while received < filesize:
                        # Error di sini (frame palsu/rusak/urutan salah) jatuh ke `finally`
                        # di bawah, sehingga file separuh jadi dihapus.
                        chunk = opener.open(_recv_frame(conn, MAX_DATA_FRAME))
                        if received + len(chunk) > filesize:
                            raise ValueError("data exceeds the size promised in the header")
                        f.write(chunk)
                        received += len(chunk)
                        if base_event and throttle.ready():
                            self._emit_progress(state="transferring", done=received, **base_event)
                complete = received >= filesize
            finally:
                if not complete:
                    try:
                        os.remove(tmp_path)  # jangan sisakan file separuh jadi
                    except OSError as _exc:
                        userdata.log_ignored("_receive_file_locked", _exc)
            if not complete:
                userdata.log(f"[WARN] File transfer from {addr[0]} was interrupted ({received}/{filesize} bytes), cancelled.")
                reason = "incomplete"
                if base_event:
                    self._emit_progress(state="failed", done=received, **base_event)
                    base_event = None
                return

            final_path = save_path
            claimed = False
            if entry["auto"] and not is_pp:
                final_path = _claim_unique_path(save_path)   # nama bisa terpakai selama transfer berjalan
                claimed = True
            if entry.get("is_voicenote") and not looks_like_voicenote(tmp_path):
                # Nama/ukuran dari jaringan tidak dipercaya: isinya harus WAV 16 kHz mono 16-bit yang utuh.
                try:
                    os.remove(tmp_path)
                except OSError as _exc:
                    userdata.log_ignored("_receive_file_locked", _exc)
                if claimed:
                    try:
                        os.remove(final_path)   # lepaskan nama yang tadi dipesan
                    except OSError as _exc:
                        userdata.log_ignored("_receive_file_locked", _exc)
                userdata.log(f"[WARN] Voice message from {addr[0]} is not a valid 16 kHz mono WAV, discarded.")
                reason = "invalid_voicenote"
                return
            if is_pp and not looks_like_image(tmp_path):
                # Ekstensi dari jaringan tidak dipercaya: isinya harus benar-benar gambar.
                try:
                    os.remove(tmp_path)
                except OSError as _exc:
                    userdata.log_ignored("_receive_file_locked", _exc)
                userdata.log(f"[WARN] Profile photo from {addr[0]} is not a JPEG/PNG/WEBP image, discarded.")
                reason = "invalid_image"
                return
            try:
                userdata.replace_file(tmp_path, final_path)
            except OSError:
                try:
                    os.remove(tmp_path)
                except OSError as _exc:
                    userdata.log_ignored("_receive_file_locked", _exc)
                if claimed:
                    try:
                        os.remove(final_path)   # lepaskan nama yang tadi dipesan
                    except OSError as _exc:
                        userdata.log_ignored("_receive_file_locked", _exc)
                raise
            save_path = final_path
            ok, reason = True, ""      # file sudah utuh di disk; sisanya hanya pemberitahuan ke UI
            if base_event:
                base_event["path"] = save_path
                self._emit_progress(state="done", done=filesize, **base_event)
                base_event = None

            callbacks = self.ctx.callbacks
            if is_pp:
                self._remove_stale_profile_files(sender_id, save_path)
                if pp_ver:
                    self.peers.set_field(sender_id, "pp_ver_have", pp_ver)
                    self.peers.save()
                if callbacks.on_pp_received:
                    callbacks.on_pp_received(sender_id, save_path)
            elif is_group:
                if callbacks.on_group_file:
                    callbacks.on_group_file(sender_id, group_id, save_path)
            else:
                if callbacks.on_file_received:
                    callbacks.on_file_received(sender_id, save_path)

        except Exception as e:
            userdata.log(f"[WARN] Failed to receive a file from {addr[0]}: {type(e).__name__}: {e}")
            if base_event:
                self._emit_progress(state="failed", done=0, **base_event)
        finally:
            conn.close()
            if result_to is not None:
                # Konfirmasi ke pengirim: berhasil/gagal. Tanpa ini pengirim hanya tahu data masuk buffer OS.
                self._send_result(result_to[0], addr[0], result_to[1], ok, reason)

    def _receive_folder(self, conn: socket.socket, opener, entry: dict, transfer_id: str, addr):
        """Terima isi folder: file demi file, struktur sub-folder dibuat ulang di bawah entry["path"]."""
        root = entry["path"]
        total, max_files = entry["size"], entry["count"]
        sender_id, is_group, group_id = entry["sender_id"], entry["is_group"], entry["group_id"]
        base_event = dict(
            transfer_id=transfer_id, direction="receive", name=entry.get("name") or os.path.basename(root),
            peer_id=sender_id, is_group=is_group, group_id=group_id, path=root, is_folder=True,
        )
        throttle = _Throttle()
        got_bytes = got_files = 0
        complete = False
        tmp_path = None
        conn.settimeout(60.0)
        self._emit_progress(state="transferring", done=0, total=total, **base_event)
        try:
            while True:
                rec = json.loads(opener.open(_recv_frame(conn, MAX_HEADER_FRAME)).decode("utf-8"))
                if not isinstance(rec, dict):
                    raise ValueError("catatan file bukan objek")
                if rec.get("end"):
                    complete = True
                    break
                got_files += 1
                if got_files > max_files:
                    raise ValueError("file count exceeds what was promised")
                size = int(rec["size"])
                if size < 0 or got_bytes + size > total:
                    raise ValueError("file size exceeds the promised total")
                dest = safe_relpath(root, rec["rel"])
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                tmp_path = f"{dest}.{uuid.uuid4().hex[:8]}.part"
                received = 0
                with open(tmp_path, "wb") as f:
                    while received < size:
                        chunk = opener.open(_recv_frame(conn, MAX_DATA_FRAME))
                        if received + len(chunk) > size:
                            raise ValueError("data exceeds the file size in its record")
                        f.write(chunk)
                        received += len(chunk)
                        if throttle.ready():
                            self._emit_progress(state="transferring", done=got_bytes + received,
                                                total=total, **base_event)
                final = _claim_unique_path(dest)
                try:
                    userdata.replace_file(tmp_path, final)
                except OSError:
                    try:
                        os.remove(final)
                    except OSError as _exc:
                        userdata.log_ignored("_receive_folder", _exc)
                    raise
                tmp_path = None
                got_bytes += size
        except Exception as e:
            userdata.log(f"[WARN] Receiving a folder from {addr[0]} failed ({got_files} files, {got_bytes} bytes): "
                  f"{type(e).__name__}: {e}")
            complete = False
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)   # jangan sisakan file separuh jadi
                except OSError as _exc:
                    userdata.log_ignored("_receive_folder", _exc)
        if not complete:
            try:
                os.rmdir(root)            # hanya berhasil kalau masih kosong
            except OSError as _exc:
                userdata.log_ignored("_receive_folder", _exc)
            self._emit_progress(state="failed", done=got_bytes, total=total, **base_event)
            return False
        # `total` final = byte yang benar-benar diterima (pengirim boleh melewati file yang berubah).
        self._emit_progress(state="done", done=got_bytes, total=got_bytes, **base_event)
        callbacks = self.ctx.callbacks
        if is_group:
            if callbacks.on_group_file:
                callbacks.on_group_file(sender_id, group_id, root)
        elif callbacks.on_file_received:
            callbacks.on_file_received(sender_id, root)
        return True

    # ------------------------------------------------------------------
    # PENGIRIMAN file
    def send_file(self, peer_id: str, filepath: str, is_pp: bool = False, transfer_id: str = None,
                  is_voicenote: bool = False) -> bool:
        """True hanya kalau file benar-benar terkirim (tawaran diterima & data selesai dikirim).
        Untuk file biasa, progres dilaporkan lewat on_file_progress dengan `transfer_id`
        yang diberikan (atau dibuat otomatis)."""
        tracker = None
        if not is_pp:
            try:
                size = os.path.getsize(filepath)
            except OSError as e:
                userdata.log(f"[WARN] The file could not be read: {e}")
                size = 0
            tracker = _SendTracker(self, transfer_id or uuid.uuid4().hex, filepath, size, 1, peer_id=peer_id)
        peer = self.peers.get(peer_id)
        ip = self.peers.reachable_ip(peer_id) if peer is not None else None
        if peer is None or ip is None:
            reason = "is unknown" if peer is None else "has no valid IP (blocked / its IP is used by another peer)"
            userdata.log(f"[WARN] Sending the file failed: peer {peer_id!r} {reason}.")
            if tracker:
                tracker.finish(0, "failed")
            return False
        return self._run_one(ip, filepath, tracker, 0, is_pp=is_pp, peer_id=peer_id,
                             is_voicenote=is_voicenote) == "done"

    def send_group_file(self, group_id: str, members_ids: list, filepath: str, transfer_id: str = None,
                        is_voicenote: bool = False):
        pairs, missing = self.peers.resolve_targets(members_ids, exclude_id=self.ctx.my_id)
        if missing:
            userdata.log(f"[WARN] {len(missing)} group member(s) have no known IP, skipped.")
        self._send_to_many(pairs, filepath, transfer_id, is_group=True, group_id=group_id,
                           is_voicenote=is_voicenote)

    def _pairs_for_ips(self, target_ips: list) -> list:
        """Daftar IP dari UI -> [(peer_id, ip)] untuk peer yang SAAT INI sah di IP itu. Pengiriman lalu
        memakai identitas (kunci milik peer_id), bukan 'siapa pun yang kebetulan di IP itu'."""
        pairs = []
        for ip in dict.fromkeys(target_ips):
            peer_id = self.peers.peer_for_ip(ip)
            if peer_id is None:
                userdata.log(f"[WARN] Destination {ip} skipped: no peer with a verified key at that IP.")
                continue
            pairs.append((peer_id, ip))
        return pairs

    def send_broadcast_file(self, target_ips: list, filepath: str, transfer_id: str = None,
                            is_voicenote: bool = False):
        self._send_to_many(self._pairs_for_ips(target_ips), filepath, transfer_id, is_voicenote=is_voicenote)

    def _send_to_many(self, pairs: list, filepath: str, transfer_id, **kwargs):
        """`pairs` = [(peer_id, ip)]."""
        targets = [(pid, ip) for pid, ip in pairs if ip != self.ctx.local_ip]
        try:
            size = os.path.getsize(filepath)
        except OSError as e:
            userdata.log(f"[WARN] The file could not be read: {e}")
            size = 0
        tracker = _SendTracker(self, transfer_id or uuid.uuid4().hex, filepath, size, len(targets),
                               is_group=kwargs.get("is_group", False), group_id=kwargs.get("group_id", ""))
        if not targets:
            tracker.fail_no_targets()
            return
        for idx, (pid, ip) in enumerate(targets):
            run_async(self._run_one, ip, filepath, tracker, idx, peer_id=pid, **kwargs)

    def _run_one(self, target_ip, filepath, tracker, idx, **kwargs) -> str:
        try:
            outcome = self._send_file_to_ip(target_ip, filepath, tracker=tracker, idx=idx, **kwargs)
        except Exception as e:
            userdata.log(f"[WARN] Sending a file to {target_ip} failed: {type(e).__name__}: {e}")
            outcome = "failed"
        if tracker:
            tracker.finish(idx, outcome)
        return outcome

    def _offer_and_wait(self, target_ip, offer_payload, transfer_id, peer_id) -> str:
        """Kirim tawaran lalu tunggu jawaban. Return "accepted" | "rejected" | "failed"."""
        entry = {"event": threading.Event(), "status": "pending", "ip": target_ip, "peer_id": peer_id}
        self.pending_offers[transfer_id] = entry
        try:
            if not _send_framed_tcp(target_ip, MESSAGE_PORT, offer_payload, peer_id=peer_id):
                userdata.log(f"[WARN] File offer to {target_ip} was not delivered (unreachable?).")
                return "failed"
            entry["event"].wait(timeout=configreader.file_approval_timeout)
        finally:
            self.pending_offers.pop(transfer_id, None)
        if entry["status"] == "rejected":
            return "rejected"
        if entry["status"] != "accepted":
            userdata.log(f"[WARN] File offer to {target_ip} was not answered in time.")
            return "failed"
        return "accepted"

    def _send_file_to_ip(self, target_ip, filepath, is_pp=False, is_group=False, group_id="",
                         tracker=None, idx=0, peer_id=None, is_voicenote=False) -> str:
        """Return "done" | "rejected" | "failed"."""
        if is_voicenote and not looks_like_voicenote(filepath):
            userdata.log("[WARN] Voice message not sent: the file is not a valid 16 kHz mono 16-bit WAV.")
            return "failed"
        filename = os.path.basename(filepath)
        filesize = os.path.getsize(filepath)
        transfer_id = uuid.uuid4().hex   # id kawat per tujuan (id untuk UI ada di tracker)

        offer_payload = {
            "type": "file_offer",
            "id": self.ctx.my_id,
            "name": filename,
            "size": filesize,
            "is_pp": is_pp,
            "transfer_id": transfer_id,
        }
        if is_voicenote:
            offer_payload["is_voicenote"] = True
        if is_group:
            offer_payload["is_group"] = True
            offer_payload["group_id"] = group_id

        # 1. Kirim tawaran, 2. tunggu jawaban penerima
        outcome = self._offer_and_wait(target_ip, offer_payload, transfer_id, peer_id)
        if outcome != "accepted":
            return outcome

        # 3. Kirim data file, 4. tunggu konfirmasi hasil akhir dari penerima
        header_dict = {"id": self.ctx.my_id, "name": filename, "size": filesize,
                       "is_pp": is_pp, "transfer_id": transfer_id}
        if is_pp:
            header_dict["pp_ver"] = my_pp_version()
        if is_voicenote:
            header_dict["is_voicenote"] = True
        if is_group:
            header_dict["is_group"] = True
            header_dict["group_id"] = group_id

        header = json.dumps(header_dict).encode("utf-8")
        try:
            if peer_id is not None:
                sealer = get_channel().file_sealer_for_peer(peer_id, target_ip)
            else:
                sealer = get_channel().file_sealer_for_ip(target_ip)
        except Exception as e:
            # Jangan pernah turun ke plaintext.
            userdata.log(f"[WARN] No encryption key available for {target_ip}, sending cancelled: {type(e).__name__}: {e}")
            return "failed"

        try:
            f = open(filepath, "rb")
        except OSError as e:
            userdata.log(f"[WARN] File {filename!r} could not be opened for sending: {e}")
            return "failed"
        self._register_result(transfer_id, target_ip, peer_id)
        try:
            with f:
                # Ukuran yang DIJANJIKAN di tawaran harus sama dengan isi file sekarang. Penerima membatasi
                # data sesuai tawaran, jadi file yang berubah selama menunggu persetujuan akan terpotong
                # atau gagal diam-diam di sisi penerima.
                if os.fstat(f.fileno()).st_size != filesize:
                    userdata.log(f"[WARN] File {filename!r} changed size since it was offered; sending cancelled.")
                    return "failed"
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    sock.settimeout(3.0)
                    sock.connect((target_ip, FILE_PORT))
                    # Batas diam per sendall: penerima yang berhenti membaca (jendela TCP penuh) tidak boleh
                    # membuat pengiriman menggantung selamanya. Penerima yang sehat selalu menghabiskan
                    # satu potongan jauh lebih cepat dari ini.
                    sock.settimeout(SEND_STALL_TIMEOUT)

                    sock.sendall(sealer.prefix)
                    sock.sendall(sealer.seal(header))   # seq 0

                    sent, remaining = 0, filesize
                    while remaining:                    # tidak pernah melebihi ukuran yang dijanjikan
                        chunk = f.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            raise OSError(f"{filename!r} shrank while it was being sent")
                        sock.sendall(sealer.seal(chunk))   # seq 1..N
                        remaining -= len(chunk)
                        sent += len(chunk)
                        if tracker:
                            tracker.progress(idx, sent)
                finally:
                    sock.close()
            return self._confirm_result(transfer_id, target_ip)
        finally:
            self._drop_result(transfer_id)

    def _confirm_result(self, transfer_id: str, target_ip: str) -> str:
        """Data sudah terkirim: "done" hanya kalau penerima mengonfirmasi file utuh tersimpan."""
        ok, reason = self._await_result(transfer_id)
        if ok:
            return "done"
        if ok is None:
            userdata.log(f"[WARN] No confirmation from {target_ip} for transfer {transfer_id} "
                  f"within {RESULT_TIMEOUT:.0f} seconds; treated as failed.")
        else:
            userdata.log(f"[WARN] Receiver {target_ip} reported that transfer {transfer_id} failed ({reason or 'no reason given'}).")
        return "failed"

    # ------------------------------------------------------------------
    # PENGIRIMAN folder (file demi file lewat satu koneksi)
    def send_folder(self, peer_id: str, folder: str, transfer_id: str = None) -> bool:
        """True hanya kalau folder diterima dan semua datanya terkirim. Progres lewat on_file_progress."""
        scan = scan_folder(folder)
        tracker = _SendTracker(self, transfer_id or uuid.uuid4().hex, folder, scan.total, 1,
                               peer_id=peer_id, is_folder=True)
        peer = self.peers.get(peer_id)
        ip = self.peers.reachable_ip(peer_id) if peer is not None else None
        if peer is None or ip is None or not scan.files or scan.too_many:
            userdata.log(f"[WARN] Sending the folder failed: peer {peer_id!r} is invalid, or the folder is empty / has too many files.")
            tracker.finish(0, "failed")
            return False
        return self._run_folder(ip, folder, scan, tracker, 0, peer_id=peer_id) == "done"

    def send_group_folder(self, group_id: str, members_ids: list, folder: str, transfer_id: str = None):
        pairs, missing = self.peers.resolve_targets(members_ids, exclude_id=self.ctx.my_id)
        if missing:
            userdata.log(f"[WARN] {len(missing)} group member(s) have no known IP, skipped.")
        run_async(self._send_folder_to_many, pairs, folder, transfer_id, is_group=True, group_id=group_id)

    def send_broadcast_folder(self, target_ips: list, folder: str, transfer_id: str = None):
        run_async(self._send_folder_to_many, self._pairs_for_ips(target_ips), folder, transfer_id)

    def _send_folder_to_many(self, pairs: list, folder: str, transfer_id, **kwargs):
        """`pairs` = [(peer_id, ip)]."""
        targets = [(pid, ip) for pid, ip in pairs if ip != self.ctx.local_ip]
        scan = scan_folder(folder)     # di thread pekerja: folder besar tidak menahan UI
        tracker = _SendTracker(self, transfer_id or uuid.uuid4().hex, folder, scan.total, max(1, len(targets)),
                               is_group=kwargs.get("is_group", False), group_id=kwargs.get("group_id", ""),
                               is_folder=True)
        if not targets or not scan.files or scan.too_many:
            tracker.fail_no_targets()
            return
        for idx, (pid, ip) in enumerate(targets):
            run_async(self._run_folder, ip, folder, scan, tracker, idx, peer_id=pid, **kwargs)

    def _run_folder(self, target_ip, folder, scan, tracker, idx, **kwargs) -> str:
        try:
            outcome = self._send_folder_to_ip(target_ip, folder, scan, tracker, idx, **kwargs)
        except Exception as e:
            userdata.log(f"[WARN] Sending a folder to {target_ip} failed: {type(e).__name__}: {e}")
            outcome = "failed"
        tracker.finish(idx, outcome)
        return outcome

    def _send_folder_to_ip(self, target_ip, folder, scan, tracker, idx, is_group=False, group_id="",
                           peer_id=None) -> str:
        """Return "done" | "rejected" | "failed"."""
        transfer_id = uuid.uuid4().hex
        name = tracker.name
        offer_payload = {"type": "file_offer", "id": self.ctx.my_id, "name": name, "size": scan.total,
                         "is_pp": False, "transfer_id": transfer_id,
                         "is_folder": True, "file_count": len(scan.files)}
        if is_group:
            offer_payload["is_group"] = True
            offer_payload["group_id"] = group_id
        outcome = self._offer_and_wait(target_ip, offer_payload, transfer_id, peer_id)
        if outcome != "accepted":
            return outcome

        header_dict = {"id": self.ctx.my_id, "name": name, "size": scan.total, "is_pp": False,
                       "transfer_id": transfer_id, "folder": True, "count": len(scan.files)}
        if is_group:
            header_dict["is_group"] = True
            header_dict["group_id"] = group_id
        try:
            if peer_id is not None:
                sealer = get_channel().file_sealer_for_peer(peer_id, target_ip)
            else:
                sealer = get_channel().file_sealer_for_ip(target_ip)
        except Exception as e:
            userdata.log(f"[WARN] No encryption key available for {target_ip}, sending cancelled: {type(e).__name__}: {e}")
            return "failed"

        self._register_result(transfer_id, target_ip, peer_id)
        try:
            return self._stream_folder(target_ip, folder, scan, tracker, idx, sealer, header_dict,
                                       name, transfer_id)
        finally:
            self._drop_result(transfer_id)

    def _stream_folder(self, target_ip, folder, scan, tracker, idx, sealer, header_dict, name,
                       transfer_id) -> str:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(3.0)
            sock.connect((target_ip, FILE_PORT))
            sock.settimeout(SEND_STALL_TIMEOUT)
            sock.sendall(sealer.prefix)
            sock.sendall(sealer.seal(json.dumps(header_dict).encode("utf-8")))   # seq 0

            sent = skipped = 0
            for full, rel, size in scan.files:
                try:
                    f = open(full, "rb")
                except OSError:
                    skipped += 1
                    continue
                with f:
                    # File yang berubah ukuran sejak dipindai dilewati: penerima membatasi total
                    # byte sesuai tawaran, dan mengirim potongan file akan merusaknya diam-diam.
                    if os.fstat(f.fileno()).st_size != size:
                        skipped += 1
                        continue
                    sock.sendall(sealer.seal(json.dumps({"rel": rel, "size": size}).encode("utf-8")))
                    remaining = size
                    while remaining:
                        chunk = f.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            raise OSError(f"{rel} shrank while it was being sent")
                        sock.sendall(sealer.seal(chunk))
                        remaining -= len(chunk)
                        sent += len(chunk)
                        tracker.progress(idx, sent)
            sock.sendall(sealer.seal(json.dumps({"end": True}).encode("utf-8")))
            if skipped:
                userdata.log(f"[WARN] Folder {name!r} to {target_ip}: {skipped} file(s) skipped (changed/unreadable).")
        finally:
            sock.close()
        return self._confirm_result(transfer_id, target_ip)
