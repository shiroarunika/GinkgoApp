"""Pembersihan data yang datang dari jaringan (tidak boleh dipercaya begitu saja)."""
import math
import os
import re

MAX_ID_LEN = 64
MAX_NAME_LEN = 100
MAX_PREVIEW_LEN = 200
MAX_GROUP_MEMBERS = 256
MAX_TEXT_LEN = 32_768          # panjang maksimum satu pesan teks (penerima memotong, composer menolak)
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
MAX_IMAGE_PREVIEW_CHARS = 24 * 1024  # JPEG kecil dalam base64, dikirim bersama tawaran gambar

# Ekstensi yang boleh diterima OTOMATIS (di bawah batas ukuran auto-download). Selain ini,
# penerima harus menekan Terima. Sengaja allowlist: jenis yang bisa dijalankan atau yang memicu
# koneksi jaringan saat folder dibuka (.exe .lnk .url .scf .library-ms .hta ...) tidak pernah
# masuk otomatis. Dokumen berkemampuan makro (.docm .xlsm) juga tidak termasuk.
AUTO_ACCEPT_EXTENSIONS = frozenset({
    *IMAGE_EXTENSIONS,
    ".pdf", ".txt", ".csv", ".md", ".log", ".json",
    ".docx", ".xlsx", ".pptx",
    ".zip", ".7z", ".rar",
})
PP_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")     # foto profil: hanya ini

# Pesan suara: WAV PCM 16-bit mono (128 kbps = 8 kHz untuk rekaman baru; 16 kHz tetap diterima
# untuk kompatibilitas rekaman lama) dengan header kanonis 44 byte, maksimum 5 menit.
VOICE_SAMPLE_RATE = 16_000              # dipakai oleh Voice Call (jangan diubah)
VOICENOTE_SAMPLE_RATE = 8_000           # 8 kHz * 16-bit mono = 128 kbps untuk Voice Note baru
VOICENOTE_ALLOWED_RATES = (VOICENOTE_SAMPLE_RATE, VOICE_SAMPLE_RATE)
VOICE_HEADER_BYTES = 44
VOICE_MAX_SECONDS = 300
VOICE_MAX_BYTES = VOICE_HEADER_BYTES + VOICE_MAX_SECONDS * VOICE_SAMPLE_RATE * 2

# id grup dibuat UI sebagai "GROUP-<hex>". Awalan ini juga yang dipakai UI untuk
# membedakan jenis chat, jadi id yang tidak berawalan GROUP- (mis. BCAST-... atau
# BROADCAST-ALL) tidak boleh lolos sebagai grup.
_GROUP_ID_RE = re.compile(r"GROUP-[0-9A-Za-z]{1,32}")

_INVALID_FILENAME_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
# Karakter pembalik arah teks (U+202E dkk) dan karakter lebar-nol: membuat 'foto\u202egpj.exe'
# tampil sebagai 'fotoexe.jpg'.
_INVISIBLE_CHARS = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul",
                     *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
MAX_FILENAME_LEN = 120   # tersisa ruang untuk folder, ' (n)' dan '.part' di bawah batas 260 karakter Windows


def clean_str(value, max_len: int) -> str:
    """Pastikan value berupa string dan tidak melebihi max_len."""
    if not isinstance(value, str):
        return ""
    return value[:max_len]


def clean_image_preview(value) -> str:
    if isinstance(value, str) and len(value) <= MAX_IMAGE_PREVIEW_CHARS and value.isascii():
        return value
    return ""


def clean_group_id(value) -> str:
    """id grup yang valid, atau "" kalau bukan string berformat GROUP-xxxx."""
    if isinstance(value, str) and _GROUP_ID_RE.fullmatch(value):
        return value
    return ""


def clean_id_list(value, max_items: int):
    """Daftar id peer unik (urutan dipertahankan). None kalau bukan list, terlalu
    panjang, kosong, atau ada elemen yang bukan string id yang wajar."""
    if not isinstance(value, (list, tuple)) or len(value) > max_items:
        return None
    out = []
    for item in value:
        if not isinstance(item, str) or not item or len(item) > MAX_ID_LEN:
            return None
        if item not in out:
            out.append(item)
    return out or None


def clean_text(value, max_len: int = MAX_TEXT_LEN):
    """Isi pesan teks dari jaringan: str yang dipotong ke max_len, atau None kalau bukan str."""
    if not isinstance(value, str):
        return None
    return value[:max_len]


def clean_finite_float(value, default: float = 0.0) -> float:
    """Konversi input jaringan ke float finite; tolak bool/NaN/Inf/tipe tak valid."""
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def safe_filename(name, default: str = "unknown_file") -> str:
    """Ambil HANYA nama file dari input jaringan (buang folder seperti '../../x',
    karakter terlarang dan karakter pembalik arah, nama perangkat Windows seperti CON/NUL,
    dan nama yang terlalu panjang), supaya pengirim tidak bisa menulis di luar folder
    downloads atau ke perangkat khusus."""
    name = clean_str(name, 1024).replace("\\", "/").rsplit("/", 1)[-1]
    name = _INVISIBLE_CHARS.sub("", name)
    name = _INVALID_FILENAME_CHARS.sub("_", name).strip().rstrip(". ")
    if not name:
        return default
    base = name.split(".", 1)[0].rstrip()
    if base.lower() in _WINDOWS_RESERVED:
        name = f"_{name}"
    if len(name) > MAX_FILENAME_LEN:
        stem, ext = os.path.splitext(name)
        ext = ext[:16]
        name = stem[:MAX_FILENAME_LEN - len(ext)].rstrip(". ") + ext
    return name or default


def sanitize_reply_to(raw):
    """
    Bersihkan data reply_to yang datang dari jaringan. Return dict dengan
    kunci tetap (msg_id, sender_id, sender_name, preview, plus forwarded bila
    pesan adalah forward), atau None kalau data tidak valid / kosong.
    """
    if not isinstance(raw, dict):
        return None
    clean = {
        "msg_id": clean_str(raw.get("msg_id"), MAX_ID_LEN),
        "sender_id": clean_str(raw.get("sender_id"), MAX_ID_LEN),
        "sender_name": clean_str(raw.get("sender_name"), MAX_NAME_LEN),
        "preview": clean_str(raw.get("preview"), MAX_PREVIEW_LEN),
    }
    if raw.get("forwarded"):
        clean["forwarded"] = True
    if not clean["msg_id"] and not clean["preview"] and not clean.get("forwarded"):
        return None
    return clean


def attach_reply_fields(payload: dict, msg_id, reply_to) -> dict:
    """Tambahkan msg_id dan reply_to ke payload kalau ada. Peer versi lama
    mengabaikan kunci tambahan ini, jadi tetap kompatibel."""
    if msg_id:
        payload["msg_id"] = msg_id
    clean = sanitize_reply_to(reply_to)
    if clean:
        payload["reply_to"] = clean
    return payload


def find_peer_photo(peer_id):
    """Path foto profil peer di folder peer_photos, atau None. Dicocokkan PERSIS lewat
    nama file turunan id peer x ekstensi yang diizinkan (tanpa startswith / listdir),
    jadi id peer lain yang berawalan sama tidak bisa 'meminjam' foto ini."""
    from data import userdata as userdata
    stem = userdata.file_stem_for_id(peer_id)
    for ext in PP_EXTENSIONS:
        candidate = os.path.join(userdata.PEER_PHOTO_DIR, stem + ext)
        if os.path.isfile(candidate):
            return candidate
    return None


def _parse_voicenote_header(path: str):
    """-> (sample_rate, data_len) bila WAV PCM 16-bit mono sah (8 kHz / 16 kHz), atau None."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(VOICE_HEADER_BYTES)
    except OSError:
        return None
    if len(head) < VOICE_HEADER_BYTES or size > VOICE_MAX_BYTES:
        return None
    if head[0:4] != b"RIFF" or head[8:12] != b"WAVE" or head[12:16] != b"fmt " or head[36:40] != b"data":
        return None
    fmt_len = int.from_bytes(head[16:20], "little")
    audio_fmt = int.from_bytes(head[20:22], "little")
    channels = int.from_bytes(head[22:24], "little")
    rate = int.from_bytes(head[24:28], "little")
    byte_rate = int.from_bytes(head[28:32], "little")
    align = int.from_bytes(head[32:34], "little")
    bits = int.from_bytes(head[34:36], "little")
    data_len = int.from_bytes(head[40:44], "little")
    if (fmt_len != 16 or audio_fmt != 1 or channels != 1 or rate not in VOICENOTE_ALLOWED_RATES
            or byte_rate != rate * 2 or align != 2 or bits != 16):
        return None
    if data_len <= 0 or data_len % 2 or VOICE_HEADER_BYTES + data_len != size:
        return None
    if data_len > VOICE_MAX_SECONDS * rate * 2:
        return None
    return rate, data_len


def voicenote_sample_rate(path: str) -> int:
    """Sample rate (Hz) dari pesan suara yang sah, atau VOICENOTE_SAMPLE_RATE sebagai fallback."""
    parsed = _parse_voicenote_header(path)
    return parsed[0] if parsed is not None else VOICENOTE_SAMPLE_RATE


def voicenote_duration_ms(path: str) -> int:
    """Durasi (ms) pesan suara, atau -1 kalau file BUKAN pesan suara yang sah: harus WAV PCM 16-bit
    mono 8 kHz (128 kbps) atau 16 kHz berheader kanonis 44 byte, maksimum 5 menit."""
    parsed = _parse_voicenote_header(path)
    if parsed is None:
        return -1
    rate, data_len = parsed
    return data_len * 1000 // (rate * 2)


def looks_like_voicenote(path: str) -> bool:
    return voicenote_duration_ms(path) >= 0


def looks_like_image(path: str) -> bool:
    """Cek tanda awal file (JPEG / PNG / WEBP). Nama ekstensi dari jaringan tidak cukup."""
    try:
        with open(path, "rb") as f:
            head = f.read(12)
    except OSError:
        return False
    return (head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG\r\n\x1a\n")
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"))
