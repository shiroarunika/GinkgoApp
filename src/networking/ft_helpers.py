"""Helper, konstanta protokol, dan utilitas path/frame untuk FileTransferService."""
import os
import time

from config import reader as configreader
from data import userdata as userdata

from .cipher import TAG_LEN
from .sanitize import PP_EXTENSIONS, safe_filename
from .shared import (MAX_FILE_HEADER_SIZE, MESSAGE_PORT, PEER_PHOTO_DIR,
                     _recv_exact, _send_framed_tcp, get_channel, run_async)

CHUNK_SIZE = 65536
SEND_STALL_TIMEOUT = 30.0
PROGRESS_INTERVAL = 0.1
PP_REQUEST_COOLDOWN = 30.0
PP_SERVE_COOLDOWN = 30.0
PP_SERVE_WORKERS = 4
PP_PUSH_WORKERS = 8
MAX_CONCURRENT_RECEIVES = 16
# Batas waktu tawaran file: pengirim menunggu jawaban sebanyak ini (Settings > Data) dan menyebutkannya
# di paketnya; penerima mengikutinya. 3600 detik (1 jam) adalah batas atas.
MIN_APPROVAL_TIMEOUT = 5
MAX_APPROVAL_TIMEOUT = 3600
# Umur tawaran di sisi penerima: harus lebih lama dari batas atas di atas, kalau tidak tawaran
# yang masih sah bisa terbuang sebelum penerima sempat menjawab.
OFFER_TTL = float(MAX_APPROVAL_TIMEOUT + 60)
TRANSFER_TTL = 600.0
MAX_OFFERS_PER_SENDER = 20
MAX_OFFERS_TOTAL = 200
RESULT_TIMEOUT = 30.0
RESULT_SEND_ATTEMPTS = 3
RESULT_RETRY_DELAY = 1.0
LISTEN_RETRY_MIN = 0.5
LISTEN_RETRY_MAX = 10.0
LISTEN_MAX_ACCEPT_ERRORS = 5

MAX_DATA_FRAME = CHUNK_SIZE + TAG_LEN
MAX_HEADER_FRAME = MAX_FILE_HEADER_SIZE + TAG_LEN


def auto_accept_safe_files_enabled() -> bool:
    """[transfer] auto_accept_safe_files (dibaca tiap dipakai)."""
    try:
        return configreader.config.getboolean("transfer", "auto_accept_safe_files", fallback=True)
    except Exception:
        return False


def recv_frame(conn, max_len: int) -> bytes:
    """Baca satu frame [4 byte panjang][ciphertext]. Raise ValueError bila tidak wajar."""
    frame_len = int.from_bytes(_recv_exact(conn, 4), "big")
    if frame_len <= TAG_LEN or frame_len > max_len:
        raise ValueError(f"unreasonable frame size ({frame_len} bytes)")
    return _recv_exact(conn, frame_len)


def claim_unique_path(path: str) -> str:
    """Pesan nama file unik secara atomik (O_CREAT | O_EXCL)."""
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


def claim_unique_dir(path: str) -> str:
    """Buat folder `path` (atau `path (n)`) secara atomik dan kembalikan namanya."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    candidate, n = path, 0
    while True:
        try:
            os.mkdir(candidate)
            return candidate
        except FileExistsError:
            n += 1
            candidate = f"{path} ({n})"


class Throttle:
    def __init__(self, interval: float = PROGRESS_INTERVAL):
        self._interval = interval
        self._last = 0.0

    def ready(self) -> bool:
        now = time.monotonic()
        if now - self._last >= self._interval:
            self._last = now
            return True
        return False


def default_save_path(sender_id, filename, is_pp: bool, is_voicenote: bool = False) -> str:
    name = safe_filename(filename)
    if is_voicenote:
        return os.path.join(userdata.VOICE_DIR, name)
    if is_pp:
        ext = os.path.splitext(name)[1].lower()
        if ext not in PP_EXTENSIONS:
            ext = ".jpg"
        return os.path.join(PEER_PHOTO_DIR, f"{userdata.file_stem_for_id(sender_id)}{ext}")
    return os.path.join(userdata.DOWNLOAD_DIR, name)


def remove_stale_profile_files(sender_id: str, keep_path: str):
    """Hapus foto lama peer yang berbeda ekstensi."""
    stem = userdata.file_stem_for_id(sender_id)
    keep = os.path.abspath(keep_path) if keep_path else None
    for ext in PP_EXTENSIONS:
        full = os.path.join(PEER_PHOTO_DIR, stem + ext)
        if keep and os.path.abspath(full) == keep:
            continue
        try:
            os.remove(full)
        except FileNotFoundError:
            pass
        except OSError as _exc:
            userdata.log_ignored("_remove_stale_profile_files", _exc)


def reply_ip(ip: str, payload: dict, peer_id=None):
    run_async(_send_framed_tcp, ip, MESSAGE_PORT, payload, 5.0, peer_id)


def clamp_approval_timeout(value, default=None):
    """Batas waktu tawaran (detik) yang aman dari `value`; `default` bila bukan angka yang masuk akal."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return default
    return max(MIN_APPROVAL_TIMEOUT, min(MAX_APPROVAL_TIMEOUT, seconds))


def get_file_sealer(target_ip: str, peer_id=None):
    """Ambil sealer terenkripsi untuk tujuan file/folder, atau None bila gagal."""
    try:
        if peer_id is not None:
            return get_channel().file_sealer_for_peer(peer_id, target_ip)
        return get_channel().file_sealer_for_ip(target_ip)
    except Exception as e:
        userdata.log(f"[WARN] No encryption key available for {target_ip}, sending cancelled: {type(e).__name__}: {e}")
        return None
