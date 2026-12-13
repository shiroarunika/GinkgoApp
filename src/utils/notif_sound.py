"""Pustaka suara notifikasi & call ringtone custom (tanpa Qt, jadi bisa diuji di luar Windows).

- "message"  : %APPDATA%\\GinkgoApp\\notification_sounds (maks 5 detik putar / 7 detik impor).
- "ringtone" : %APPDATA%\\GinkgoApp\\call_ringtone (tanpa batas durasi).

Pilihan disimpan di config.conf ([notification] sound_choice dan call_ringtone_choice).
"""
import os
import time

from config import reader as configreader
from data import userdata

WINDOWS_DEFAULT = configreader.SOUND_CHOICE_WINDOWS
ALLOWED_EXTENSIONS = (".wav", ".mp3", ".m4a", ".aac", ".wma", ".ogg", ".opus")
MAX_FILE_BYTES = 5 * 1024 * 1024
RINGTONE_MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_PLAY_MS = 5000
MAX_IMPORT_MS = 7000
MAX_NAME_CHARS = 100

_KIND_RINGTONE = "ringtone"
_warned_missing = set()


def _spec(kind: str = "message") -> dict:
    if kind == _KIND_RINGTONE:
        return {
            "dir": userdata.CALL_RINGTONE_DIR,
            "max_bytes": RINGTONE_MAX_FILE_BYTES,
            "max_play_ms": None,
            "max_import_ms": None,
            "get_choice": configreader.get_call_ringtone_choice,
            "set_choice": configreader.set_call_ringtone_choice,
        }
    return {
        "dir": userdata.NOTIF_SOUND_DIR,
        "max_bytes": MAX_FILE_BYTES,
        "max_play_ms": MAX_PLAY_MS,
        "max_import_ms": MAX_IMPORT_MS,
        "get_choice": configreader.get_notification_sound_choice,
        "set_choice": configreader.set_notification_sound_choice,
    }


def sound_dir(kind: str = "message") -> str:
    d = _spec(kind)["dir"]
    os.makedirs(d, exist_ok=True)
    return d


def file_dialog_filter() -> str:
    return "Audio files (" + " ".join("*" + e for e in ALLOWED_EXTENSIONS) + ")"


def _extension(name: str) -> str:
    return os.path.splitext(name)[1].lower()


def list_sounds(kind: str = "message") -> list:
    """Nama file suara yang sudah diimpor, urut abjad (tanpa membedakan huruf besar/kecil)."""
    folder = _spec(kind)["dir"]
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    found = [n for n in names
             if _extension(n) in ALLOWED_EXTENSIONS and os.path.isfile(os.path.join(folder, n))]
    return sorted(found, key=str.lower)


def sound_path(name: str, kind: str = "message"):
    """Path lengkap file suara bernama `name`, atau None kalau tidak valid / tidak ada."""
    if not name or os.path.basename(name) != name or name in (".", ".."):
        return None
    if _extension(name) not in ALLOWED_EXTENSIONS:
        return None
    path = os.path.join(_spec(kind)["dir"], name)
    return path if os.path.isfile(path) else None


def current_sound(kind: str = "message"):
    """Path file suara custom yang dipilih, atau None = pakai suara bawaan Windows."""
    choice = _spec(kind)["get_choice"]()
    if choice == WINDOWS_DEFAULT:
        return None
    path = sound_path(choice, kind=kind)
    warn_key = (kind, choice)
    if path is None and warn_key not in _warned_missing:
        _warned_missing.add(warn_key)
        userdata.log(f"[WARN] The selected {kind} sound is missing or invalid ({choice!r}); "
                     "using the Windows default sound instead.")
    return path


def check_source(path: str, kind: str = "message"):
    """Pemeriksaan file sebelum diimpor yang tidak butuh pemutar. None = lolos."""
    name = os.path.basename(path or "")
    if not name or not os.path.isfile(path):
        return "The file could not be found."
    ext = _extension(name)
    if ext not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(e[1:] for e in ALLOWED_EXTENSIONS)
        return f"\"{ext or name}\" files are not supported. Allowed formats: {allowed}."
    try:
        size = os.path.getsize(path)
    except OSError as e:
        return f"The file could not be read: {e}"
    if size <= 0:
        return "The file is empty."
    max_bytes = _spec(kind)["max_bytes"]
    if size > max_bytes:
        return (f"The file is {size / (1024 * 1024):.1f} MB. The maximum is "
                f"{max_bytes // (1024 * 1024)} MB.")
    return None


def check_duration(duration_ms, kind: str = "message"):
    """Menilai durasi hasil baca pemutar. None = lolos."""
    if not duration_ms or duration_ms <= 0:
        return "The file could not be read as audio."
    max_import_ms = _spec(kind)["max_import_ms"]
    if max_import_ms is not None and duration_ms > max_import_ms:
        return (f"The sound is {duration_ms / 1000:.1f} seconds long. "
                f"The maximum is {max_import_ms // 1000} seconds.")
    return None


def will_be_trimmed(duration_ms, kind: str = "message") -> bool:
    max_play_ms = _spec(kind)["max_play_ms"]
    return bool(max_play_ms) and bool(duration_ms) and duration_ms > max_play_ms


def _clean_name(name: str) -> str:
    stem, ext = os.path.splitext(os.path.basename(name))
    stem = "".join(c for c in stem if c >= " " and c not in '<>:"/\\|?*').strip(" .")
    return (stem[:MAX_NAME_CHARS].rstrip(" .") or "sound") + ext.lower()


def import_sound(src_path: str, kind: str = "message") -> str:
    """Salin `src_path` ke folder suara dan kembalikan nama file salinannya."""
    problem = check_source(src_path, kind=kind)
    if problem:
        raise ValueError(problem)
    target = userdata.unique_path(os.path.join(sound_dir(kind=kind), _clean_name(src_path)))
    userdata.atomic_copy(src_path, target)
    return os.path.basename(target)


def delete_sound(name: str, kind: str = "message") -> bool:
    """Hapus salinan suara. Kalau itu yang sedang dipilih, kembalikan ke Windows default."""
    spec = _spec(kind)
    path = sound_path(name, kind=kind)
    removed = False
    if path is not None:
        for attempt in range(4):
            try:
                os.remove(path)
                removed = True
                break
            except FileNotFoundError:
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.1)
    if spec["get_choice"]() == name:
        spec["set_choice"](WINDOWS_DEFAULT)
    _warned_missing.discard((kind, name))
    return removed
