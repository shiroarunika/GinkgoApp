import math
import os
import re

MAX_ID_LEN = 64
MAX_NAME_LEN = 100
MAX_PREVIEW_LEN = 200
MAX_GROUP_MEMBERS = 256
MAX_TEXT_LEN = 32_768
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
MAX_IMAGE_PREVIEW_CHARS = 24 * 1024

AUTO_ACCEPT_EXTENSIONS = frozenset({
    *IMAGE_EXTENSIONS,
    ".pdf", ".txt", ".csv", ".md", ".log", ".json",
    ".docx", ".xlsx", ".pptx",
    ".zip", ".7z", ".rar",
})
PP_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")

VOICE_SAMPLE_RATE = 16_000
VOICENOTE_SAMPLE_RATE = 8_000
VOICENOTE_ALLOWED_RATES = (VOICENOTE_SAMPLE_RATE, VOICE_SAMPLE_RATE)
VOICE_HEADER_BYTES = 44
VOICE_MAX_SECONDS = 300
VOICE_MAX_BYTES = VOICE_HEADER_BYTES + VOICE_MAX_SECONDS * VOICE_SAMPLE_RATE * 2

_GROUP_ID_RE = re.compile(r"GROUP-[0-9A-Za-z]{1,32}")

_INVALID_FILENAME_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_INVISIBLE_CHARS = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul",
                     *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
MAX_FILENAME_LEN = 120


def clean_str(value, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    return value[:max_len]


def clean_image_preview(value) -> str:
    if isinstance(value, str) and len(value) <= MAX_IMAGE_PREVIEW_CHARS and value.isascii():
        return value
    return ""


def clean_group_id(value) -> str:
    if isinstance(value, str) and _GROUP_ID_RE.fullmatch(value):
        return value
    return ""


def clean_id_list(value, max_items: int):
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
    if not isinstance(value, str):
        return None
    return value[:max_len]


def clean_finite_float(value, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def safe_filename(name, default: str = "unknown_file") -> str:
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
    if msg_id:
        payload["msg_id"] = msg_id
    clean = sanitize_reply_to(reply_to)
    if clean:
        payload["reply_to"] = clean
    return payload


def find_peer_photo(peer_id):
    from data import userdata as userdata
    stem = userdata.file_stem_for_id(peer_id)
    for ext in PP_EXTENSIONS:
        candidate = os.path.join(userdata.PEER_PHOTO_DIR, stem + ext)
        if os.path.isfile(candidate):
            return candidate
    return None


def parse_voicenote_bytes(raw: bytes):
    size = len(raw)
    if size < VOICE_HEADER_BYTES or size > VOICE_MAX_BYTES:
        return None
    head = raw[:VOICE_HEADER_BYTES]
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


def _parse_voicenote_header(path: str):
    from core import vault_media as vault_media
    if vault_media.is_encrypted_file(path):
        return vault_media.cached_voicenote_meta(path, parse_voicenote_bytes)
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
    parsed = _parse_voicenote_header(path)
    return parsed[0] if parsed is not None else VOICENOTE_SAMPLE_RATE


def voicenote_duration_ms(path: str) -> int:
    parsed = _parse_voicenote_header(path)
    if parsed is None:
        return -1
    rate, data_len = parsed
    return data_len * 1000 // (rate * 2)


def looks_like_voicenote(path: str) -> bool:
    return voicenote_duration_ms(path) >= 0


EXECUTABLE_EXTENSIONS = frozenset({
    ".exe", ".msi", ".msp", ".mst", ".msix", ".appx", ".application", ".appref-ms",
    ".bat", ".cmd", ".com", ".scr", ".pif", ".ps1", ".psm1", ".psd1",
    ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".wsc", ".sct",
    ".hta", ".lnk", ".cpl", ".msc", ".reg", ".dll", ".sys", ".jar", ".sh",
})


def is_executable_name(name: str) -> bool:
    if not name:
        return False
    return os.path.splitext(str(name).strip())[1].lower() in EXECUTABLE_EXTENSIONS


def has_executable_magic(head: bytes) -> bool:
    if not head or len(head) < 2:
        return False
    if head[:2] == b"MZ":
        return True
    if head[:4] == b"\x7fELF":
        return True
    return False


def is_executable_file(path: str) -> bool:
    if not path or os.path.isdir(path):
        return False
    if is_executable_name(path):
        return True
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
        return has_executable_magic(head)
    except OSError:
        return False


def looks_like_image_bytes(raw: bytes) -> bool:
    head = raw[:12]
    return (head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG\r\n\x1a\n")
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"))


def looks_like_image(path: str) -> bool:
    from core import vault_media as vault_media
    if vault_media.is_encrypted_file(path):
        try:
            return looks_like_image_bytes(vault_media.read_bytes(path))
        except Exception:
            return False
    try:
        with open(path, "rb") as f:
            head = f.read(12)
    except OSError:
        return False
    return looks_like_image_bytes(head)
