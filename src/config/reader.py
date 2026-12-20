from configparser import ConfigParser
import io
import os
import sys
import ctypes
import threading
import time

from core.paths import resource_path
from data import userdata

def load_custom_font(filename):
    font_path = resource_path(f'assets/fonts/{filename}')
    if not hasattr(ctypes, 'windll'):
        return   # not Windows (e.g. testing on Linux): the font does not need to be registered
    if os.path.exists(font_path):
        ctypes.windll.gdi32.AddFontResourceExW(font_path, 0x10, 0)
    else:
        userdata.log(f"Warning: Font file not found at {font_path}")

font_files = [
    "Black.ttf", "BlackItalic.ttf",
    "Bold.ttf", "BoldItalic.ttf",
    "ExtraBold.ttf", "ExtraBoldItalic.ttf",
    "ExtraLight.ttf", "ExtraLightItalic.ttf",
    "Italic.ttf", "Light.ttf", "LightItalic.ttf",
    "Medium.ttf", "MediumItalic.ttf",
    "Regular.ttf",
    "SemiBold.ttf", "SemiBoldItalic.ttf",
    "Thin.ttf", "ThinItalic.ttf"
]

for font in font_files:
    load_custom_font(font)

FONT_NAME = "Roboto"

font_black             = f"{FONT_NAME} Black"
font_black_italic      = f"{FONT_NAME} Black"
font_bold              = f"{FONT_NAME} Bold"
font_bold_italic       = f"{FONT_NAME} Bold"
font_extrabold         = f"{FONT_NAME} ExtraBold"
font_extrabold_italic  = f"{FONT_NAME} ExtraBold"
font_extralight        = f"{FONT_NAME} ExtraLight"
font_extralight_italic = f"{FONT_NAME} ExtraLight"
font_italic            = FONT_NAME
font_light             = f"{FONT_NAME} Light"
font_light_italic      = f"{FONT_NAME} Light"
font_medium            = f"{FONT_NAME} Medium"
font_medium_italic     = f"{FONT_NAME} Medium"
font_regular           = FONT_NAME
font_semibold          = f"{FONT_NAME} SemiBold"
font_semibold_italic   = f"{FONT_NAME} SemiBold"
font_thin              = f"{FONT_NAME} Thin"
font_thin_italic       = f"{FONT_NAME} Thin"

# ----------------------------------------------------------------------
# ALL user data lives in userdata.DATA_DIR (%APPDATA%\GinkgoApp):
# config.conf, secrets.conf, peers.json, history/, profile/, peer_photos/, downloads/.
# Old copies in the install folder / working folder are copied ONCE (not overwritten,
# not deleted) by userdata.migrate_legacy.
_appdata = os.environ.get('APPDATA')
userdata.migrate_legacy(
    resource_base=resource_path(''),
    # old folder name: the old testbot still looks for secrets.conf here
    legacy_secrets_dirs=[os.path.join(_appdata, 'FwPyTools')] if _appdata and not os.environ.get('GINKGO_DATA_DIR') else [],
)
userdata.remove_stale_tmp()


def _read_text_best_effort(path: str) -> str:
    """Old files were written with the Windows default encoding (cp1252), new ones with UTF-8."""
    with open(path, 'rb') as f:
        raw = f.read()
    for enc in ('utf-8-sig', 'cp1252'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def _new_parser() -> ConfigParser:
    # interpolation=None: a '%' in a value (e.g. the name "Budi 100%" or a path containing %) is treated
    # as plain text. With the default interpolation, ConfigParser.set() raises ValueError.
    return ConfigParser(interpolation=None)


def _parse_ini(path: str) -> ConfigParser:
    """Read an INI file. Raises an exception if it cannot be read/parsed (the caller decides)."""
    parser = _new_parser()
    parser.read_string(_read_text_best_effort(path))
    return parser


def _ini_to_text(parser: ConfigParser) -> str:
    buf = io.StringIO()
    parser.write(buf)
    return buf.getvalue()


# --- SEPARATE SECRETS FILE (encrypted) ---
# Identity uuid and Ed25519 identity key. Stored in secrets.dat, ENCRYPTED with the data key
# (vault.py; the key is protected by Windows DPAPI), so it is NOT readable even if the folder is copied
# or config.conf is shared. No backup: if Windows is reinstalled, a new identity is created.
from core import vault as vault

_secrets_file = vault.SECRETS_FILE
_legacy_secrets_file = userdata.SECRETS_FILE            # secrets.conf (plain) from an old version
_legacy_secrets_backup = _legacy_secrets_file + '.bak'
_secrets_lock = threading.Lock()


def _parse_text(text: str) -> ConfigParser:
    parser = _new_parser()
    parser.read_string(text)
    return parser


def _wipe_legacy_secrets():
    """Delete the old secrets.conf and .bak (both copied and original FwPyTools plaintext)."""
    paths = [_legacy_secrets_file, _legacy_secrets_backup]
    if _appdata and not os.environ.get('GINKGO_DATA_DIR'):
        old_fw = os.path.join(_appdata, 'FwPyTools', 'secrets.conf')
        paths.extend([old_fw, old_fw + '.bak'])
    for path in paths:
        try:
            if os.path.exists(path):
                size = os.path.getsize(path)
                with open(path, 'r+b') as f:        # overwrite first so the contents do not remain in the file
                    f.write(b'\0' * size)
                    f.flush()
                    os.fsync(f.fileno())
                os.remove(path)
        except OSError as e:
            userdata.log(f"[WARN] Failed to delete old {os.path.basename(path)}: {type(e).__name__}: {e}")


SECRETS_RETRY_SECONDS = 10.0     # how long to keep trying to read a locked secrets.dat before giving up
SECRETS_RETRY_INTERVAL = 0.5


class SecretsUnavailableError(OSError):
    """secrets.dat EXISTS but cannot be read yet (e.g. locked by antivirus). The identity is NOT
    recreated and the file is NOT quarantined. The app should show a message and stop, then
    be run again once the file is free."""


def _read_secrets_file():
    """Contents of secrets.dat (bytes), or None if the file really does not exist. TEMPORARY read errors (OSError,
    including vault.VaultUnavailable) are retried up to SECRETS_RETRY_SECONDS; if it still fails,
    raise SecretsUnavailableError. A decryption error (VaultError) propagates to the caller as a
    corrupt file: that is not a temporary error."""
    deadline = time.monotonic() + SECRETS_RETRY_SECONDS
    while True:
        try:
            data, _legacy = vault.read_file(_secrets_file, allow_plaintext=False)
            return data
        except FileNotFoundError:
            return None
        except OSError as e:
            last = e
        if time.monotonic() >= deadline:
            break
        time.sleep(SECRETS_RETRY_INTERVAL)
    userdata.log(f"[ERROR] secrets.dat could not be read: {type(last).__name__}: {last}. "
                 "The identity was NOT recreated; run the app again once the file is free.")
    raise SecretsUnavailableError(
        "secrets.dat cannot be read right now (it may be locked by antivirus or another program). "
        "Your identity has not been changed. Close any program using the data folder, then restart the app."
    ) from last


def _load_secrets() -> ConfigParser:
    """Load secrets.dat. A file that is definitely corrupt (cannot be decrypted / not INI) is moved to
    '.corrupt-<time>' and never overwritten. TEMPORARY read errors are not treated as corruption: they are
    retried, then SecretsUnavailableError if it still fails, so the identity is not lost just
    because antivirus briefly locked the file. A new identity (uuid + key) is only created when there is
    neither a secrets.dat nor an old secrets.conf to migrate."""
    parser = None
    try:
        data = _read_secrets_file()
        if data is not None:
            parser = _parse_text(data.decode('utf-8'))
    except SecretsUnavailableError:
        raise
    except Exception as e:
        # Never log str(e) for configparser errors: it can include raw private key lines.
        moved = userdata.quarantine_corrupt(_secrets_file, type(e).__name__)
        userdata.add_notice(
            "secrets.dat could not be opened"
            + (f" (saved as {os.path.basename(moved)})" if moved else "")
            + ", so a NEW identity was created. Other peers will see you as a new peer.")
        data = None
    if data is not None:
        pass   # secrets.dat was read fine
    elif os.path.exists(_legacy_secrets_file) or os.path.exists(_legacy_secrets_backup):
        # Migration from the previous version (plain secrets.conf). Its contents are moved to secrets.dat
        # (encrypted), and only then is the plain file deleted.
        for candidate in (_legacy_secrets_file, _legacy_secrets_backup):
            if not os.path.exists(candidate):
                continue
            try:
                parser = _parse_ini(candidate)
                break
            except Exception as e:
                userdata.log(f"[WARN] Old {os.path.basename(candidate)} could not be read ({type(e).__name__}).")
        if parser is not None:
            if not parser.has_section('secrets'):
                parser.add_section('secrets')
            # The old history key is kept TEMPORARILY in secrets.dat until all old files
            # have been re-encrypted (see the end of the module); a process that dies midway is safe.
            old_key = parser.get('secrets', 'history_encryption_key', fallback='')
            parser.remove_option('secrets', 'history_encryption_key')
            if old_key:
                parser.set('secrets', 'legacy_history_key', old_key)
            _write_secrets(parser)
            _wipe_legacy_secrets()
            userdata.log("[INFO] Old secrets.conf was migrated to secrets.dat (encrypted).")
        else:
            userdata.add_notice("The old secrets.conf could not be read, so a NEW identity was created. "
                                "Other peers will see you as a new peer.")
    if parser is None:
        parser = _new_parser()
    return parser


def _write_secrets(parser: ConfigParser):
    vault.write_file(_secrets_file, _ini_to_text(parser).encode('utf-8'))


_secrets_config = _load_secrets()

def _save_secrets():
    _write_secrets(_secrets_config)

def set_secret(key: str, value: str):
    _set_secret(key, value)

def _get_secret(key: str, default: str = "") -> str:
    try:
        return _secrets_config.get('secrets', key)
    except Exception:
        return default

def _set_secret(key: str, value: str):
    with _secrets_lock:
        if not _secrets_config.has_section('secrets'):
            _secrets_config.add_section('secrets')
        _secrets_config.set('secrets', key, value)
        _save_secrets()

def _remove_secret(key: str):
    with _secrets_lock:
        if _secrets_config.has_section('secrets') and _secrets_config.remove_option('secrets', key):
            _save_secrets()


# --- USER CONFIG (config.conf in userdata) ---
# The default config.conf in the program folder is only used as the initial value and as a fallback.
file = userdata.CONFIG_FILE
# The default config.conf is at config/config.conf (fallback: program root or supportcode/config.conf).
_default_config_file = resource_path('config/config.conf')
if not os.path.exists(_default_config_file):
    for _fallback in ('config.conf', 'supportcode/config.conf'):
        _candidate = resource_path(_fallback)
        if os.path.exists(_candidate):
            _default_config_file = _candidate
            break
_config_lock = threading.Lock()


def _seed_config_from_default():
    userdata.atomic_copy(_default_config_file, file)


def _load_config() -> ConfigParser:
    if not os.path.exists(file):
        try:
            _seed_config_from_default()
        except OSError as e:
            userdata.log(f"[WARN] Failed to copy the default config: {type(e).__name__}: {e}")
            return _parse_ini(_default_config_file)   # keep running from the default (not saved)
    try:
        return _parse_ini(file)
    except Exception as e:
        moved = userdata.quarantine_corrupt(file, f'{type(e).__name__}: {e}')
        userdata.add_notice(
            "config.conf is corrupted, so the settings were reset to the defaults"
            + (f" (the old file was saved as {os.path.basename(moved)})" if moved else "") + ".")
        try:
            _seed_config_from_default()
        except OSError as _exc:
            userdata.log_ignored("_load_config", _exc)
        return _parse_ini(_default_config_file)


config = _load_config()


def save_config():
    """Save `config` to the user's config.conf atomically (safe against power loss)."""
    with _config_lock:
        userdata.atomic_write_text(file, _ini_to_text(config))


def update_network_ports(disc, msg, file_port):
    # Create the [network] section if it does not exist
    if not config.has_section('network'):
        config.add_section('network')

    config.set('network', 'discovery_port', str(disc))
    config.set('network', 'message_port', str(msg))
    config.set('network', 'file_port', str(file_port))

    save_config()

# --- THEME LOGIC (THEME ENGINE) ---
# 1. Check which theme is active
try:
    current_theme = config.get('theme', 'current_theme')
except Exception:
    current_theme = 'dark'  # Default if it is not in the file yet

# Theme colors are NOT read here: see the appearance/ package (schema.py + loader.py).
# config.conf stores the colors in the [dark.<group>] and [white.<group>] sections.

import socket as _socket

username = config.get('rootacc', 'username', fallback='').strip() or _socket.gethostname()


def _is_within_dir(path: str, base_dir: str) -> bool:
    try:
        p = os.path.normcase(os.path.abspath(path))
        b = os.path.normcase(os.path.abspath(base_dir))
        return os.path.commonpath([p, b]) == b
    except ValueError:
        return False


def _resolve_my_pp_path() -> str:
    """Our profile photo. Stored in userdata/profile; a photo in the old location (supportfile in the
    install folder) is copied there ONCE. UNC paths and arbitrary external paths are rejected to
    prevent outbound SMB auth leaks and arbitrary local file copies."""
    default = resource_path('assets/icons/icon_logo.png')
    stored = config.get('rootacc', 'pp_path', fallback='').strip()
    if not stored:
        return default
    # Reject UNC / network paths BEFORE touching the filesystem (prevents outbound SMB/NTLM leak).
    if stored.startswith("\\\\") or stored.startswith("//"):
        config.remove_option('rootacc', 'pp_path')
        try:
            save_config()
        except OSError as _exc:
            userdata.log_ignored("_resolve_my_pp_path", _exc)
        return default
    inside_profile = _is_within_dir(stored, userdata.MY_PROFILE_DIR)
    inside_install = _is_within_dir(stored, resource_path(''))
    if not inside_profile and not inside_install:
        config.remove_option('rootacc', 'pp_path')
        try:
            save_config()
        except OSError as _exc:
            userdata.log_ignored("_resolve_my_pp_path", _exc)
        return default
    if not os.path.isfile(stored):
        config.remove_option('rootacc', 'pp_path')
        try:
            save_config()
        except OSError as _exc:
            userdata.log_ignored("_resolve_my_pp_path", _exc)
        return default
    if inside_profile:
        return stored
    ext = os.path.splitext(stored)[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp'):
        ext = '.jpg'
    target = os.path.join(userdata.MY_PROFILE_DIR, 'my_profile' + ext)
    try:
        userdata.atomic_copy(stored, target)
        config.set('rootacc', 'pp_path', target)
        save_config()
        return target
    except OSError as e:
        userdata.log(f"[WARN] The profile photo could not be moved to the data folder: {type(e).__name__}: {e}")
        return default


my_pp_path = _resolve_my_pp_path()

import uuid as _uuid_module

# MIGRATION: if the uuid is still in an old config.conf (version from before
# secrets existed), move it to secrets.dat and remove it from
# config.conf - so the permanent identity does not change/get lost on
# upgrade, but still ends up in a safe location.
_migrated_uuid = None
if config.has_option('rootacc', 'uuid'):
    _migrated_uuid = config.get('rootacc', 'uuid')
    config.remove_option('rootacc', 'uuid')
    save_config()

_defer_secrets = os.environ.get("GINKGO_SETUP_MODE") == "1"

my_uuid = _get_secret('uuid')
if not my_uuid and not _defer_secrets:
    my_uuid = _migrated_uuid or _uuid_module.uuid4().hex
    _set_secret('uuid', my_uuid)

try:
    from cryptography.fernet import Fernet as _Fernet_check
    _fernet_available = True
except ImportError:
    _fernet_available = False

# --- LOCAL DATA ENCRYPTION ---
# All sensitive files (secrets.dat, peers.json, history, image cache) use the data key from
# vault.py, which is always on. Data from old versions (plain JSON, or encrypted with the old
# history key) is re-encrypted once here; the old history key is dropped once everything is done.
_legacy_history_key = _get_secret('legacy_history_key')
if _legacy_history_key:
    vault.set_legacy_key(_legacy_history_key)
_failed = vault.reencrypt_legacy_files()
if _legacy_history_key and _failed == 0:
    _remove_secret('legacy_history_key')
    vault.set_legacy_key('')
elif _failed:
    userdata.log(f"[WARN] {_failed} old file(s) could not be re-encrypted yet; the old key is kept.")

# --- ED25519 IDENTITY KEY (discovery authentication + TOFU; in the encrypted secrets.dat) ---
# Created ONCE per installation (not on every start). Only the private key is stored
# (32-byte seed, base64); the public key is derived from it in networking/shared.py.
# If 'cryptography' is not installed the value is "" and the network shows a warning
# at start (discovery runs without signatures) - it does not fail silently.
def _load_or_create_identity_key() -> str:
    stored = _get_secret('ed25519_private_key')
    if stored:
        return stored
    if not _fernet_available:
        return ""
    try:
        import base64 as _base64
        from cryptography.hazmat.primitives import serialization as _serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as _Ed25519PrivateKey
        raw = _Ed25519PrivateKey.generate().private_bytes(
            _serialization.Encoding.Raw,
            _serialization.PrivateFormat.Raw,
            _serialization.NoEncryption(),
        )
    except Exception as e:
        userdata.log(f"[WARN] Failed to create the Ed25519 identity key: {type(e).__name__}: {e}")
        return ""
    value = _base64.b64encode(raw).decode("ascii")
    _set_secret('ed25519_private_key', value)
    return value

ed25519_private_key = _get_secret('ed25519_private_key') if _defer_secrets else _load_or_create_identity_key()


def _load_or_create_x25519_key() -> str:
    """Independent static X25519 private key (32 bytes base64 in secrets.dat), NOT derived from Ed25519."""
    stored = _get_secret('x25519_private_key')
    if stored:
        return stored
    if not _fernet_available:
        return ""
    try:
        import base64 as _base64
        from cryptography.hazmat.primitives import serialization as _serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey as _X25519PrivateKey
        raw = _X25519PrivateKey.generate().private_bytes(
            _serialization.Encoding.Raw,
            _serialization.PrivateFormat.Raw,
            _serialization.NoEncryption(),
        )
    except Exception as e:
        userdata.log(f"[WARN] Failed to create the X25519 static key: {type(e).__name__}: {e}")
        return ""
    value = _base64.b64encode(raw).decode("ascii")
    _set_secret('x25519_private_key', value)
    return value


x25519_private_key = _get_secret('x25519_private_key') if _defer_secrets else _load_or_create_x25519_key()


def ensure_identity_secrets():
    """Create and persist uuid, Ed25519, and X25519 keys into secrets.dat if deferred during first-run setup."""
    global my_uuid, ed25519_private_key, x25519_private_key
    if not my_uuid:
        my_uuid = _migrated_uuid or _uuid_module.uuid4().hex
        _set_secret('uuid', my_uuid)
    if not ed25519_private_key:
        ed25519_private_key = _load_or_create_identity_key()
    if not x25519_private_key:
        x25519_private_key = _load_or_create_x25519_key()

# Port
discovery_portu1 = config['network']['discovery_port']
message_portu1 = config['network']['message_port']
file_portu1 = config['network']['file_port']


# Network encryption NO LONGER uses a manual key: the per-peer-pair key is computed automatically
# (X25519 from the Ed25519 identity, see networking/cipher.py). The old 'encryption_key' in
# secrets.conf is ignored.

# Transfer
try:
    max_auto_download_mb = config.getint('transfer', 'max_auto_download_mb')
except Exception:
    max_auto_download_mb = 10

try:
    file_approval_timeout = config.getint('transfer', 'file_approval_timeout')
except Exception:
    file_approval_timeout = 60


def set_transfer_limits(max_dl_mb: int, timeout_seconds: int):
    """Save the auto-download limit and the file offer timeout. Takes effect immediately, no restart."""
    global max_auto_download_mb, file_approval_timeout
    if not config.has_section('transfer'):
        config.add_section('transfer')
    config.set('transfer', 'max_auto_download_mb', str(int(max_dl_mb)))
    config.set('transfer', 'file_approval_timeout', str(int(timeout_seconds)))
    save_config()
    max_auto_download_mb = int(max_dl_mb)
    file_approval_timeout = int(timeout_seconds)


# --- MESSAGE HISTORY RETENTION ---
# Order = order of the slider points in Data Management. None = never deleted.
HISTORY_RETENTION_DAYS = {"7d": 7, "30d": 30, "1y": 365, "never": None}

def get_history_retention() -> str:
    """An unknown value is treated as "never", so a typo in the config does not delete anything."""
    try:
        mode = config.get('history', 'retention').strip().lower()
    except Exception:
        return "never"
    return mode if mode in HISTORY_RETENTION_DAYS else "never"

def set_history_retention(mode: str):
    global history_retention
    if mode not in HISTORY_RETENTION_DAYS:
        raise ValueError(f"invalid history retention: {mode!r}")
    if not config.has_section('history'):
        config.add_section('history')
    config.set('history', 'retention', mode)
    save_config()
    history_retention = mode

history_retention = get_history_retention()


# --- PEER IP CHANGES (ROAMING) ---
def get_allow_ip_roaming() -> bool:
    """Whether valid packets from a different IP are accepted. Not in the config = on (default);
    an unreadable value = off (the policy does not loosen because of a typo)."""
    try:
        return config.getboolean('security', 'allow_ip_roaming', fallback=True)
    except Exception:
        return False

def set_allow_ip_roaming(enabled: bool):
    """Save the choice. Takes effect immediately (networking reads it on every use). If saving
    fails, the in-memory value is restored and the exception is re-raised."""
    if not config.has_section('security'):
        config.add_section('security')
    previous = config.get('security', 'allow_ip_roaming', fallback=None)
    config.set('security', 'allow_ip_roaming', str(bool(enabled)).lower())
    try:
        save_config()
    except Exception:
        if previous is None:
            config.remove_option('security', 'allow_ip_roaming')
        else:
            config.set('security', 'allow_ip_roaming', previous)
        raise


# --- CLOSE BUTTON -> SYSTEM TRAY ---
def get_close_to_tray() -> bool:
    """True = tombol silang menyembunyikan jendela ke system tray; False = aplikasi langsung tertutup.
    Tidak ada di config = True (default)."""
    try:
        return config.getboolean('app', 'close_to_tray', fallback=True)
    except Exception:
        return True

def set_close_to_tray(enabled: bool):
    """Simpan pilihan. Berlaku langsung pada penutupan berikutnya (jendela utama membaca nilai ini
    setiap kali ditutup). Kalau gagal menyimpan, nilai di memori dikembalikan dan exception dilempar lagi."""
    if not config.has_section('app'):
        config.add_section('app')
    previous = config.get('app', 'close_to_tray', fallback=None)
    config.set('app', 'close_to_tray', str(bool(enabled)).lower())
    try:
        save_config()
    except Exception:
        if previous is None:
            config.remove_option('app', 'close_to_tray')
        else:
            config.set('app', 'close_to_tray', previous)
        raise


# --- AUDIO (voice notes) ---
def get_audio_device(kind: str) -> str:
    """Id (hex) of the audio device the user chose: kind "input" (microphone) or "output" (speaker).
    "" = follow the system default."""
    try:
        return config.get('audio', f'{kind}_device', fallback='').strip()
    except Exception:
        return ''

def set_audio_device(kind: str, device_id: str):
    """Save the device choice ("" = system default). Takes effect immediately (read on every record/play)."""
    if kind not in ('input', 'output'):
        raise ValueError(kind)
    if not config.has_section('audio'):
        config.add_section('audio')
    key = f'{kind}_device'
    previous = config.get('audio', key, fallback=None)
    config.set('audio', key, device_id or '')
    try:
        save_config()
    except Exception:
        if previous is None:
            config.remove_option('audio', key)
        else:
            config.set('audio', key, previous)
        raise


# --- NOTIFICATIONS ---
def get_notification_enabled() -> bool:
    try:
        return config.getboolean('notification', 'windows_notification_enabled')
    except Exception:
        return True  # default on if the setting does not exist yet

def set_notification_enabled(enabled: bool):
    global notification_enabled
    with _config_lock:
        if not config.has_section('notification'):
            config.add_section('notification')
        config.set('notification', 'windows_notification_enabled', str(enabled).lower())
    save_config()
    notification_enabled = bool(enabled)

notification_enabled = get_notification_enabled()


# --- NOTIFICATION SOUND ---
# Saklar suara (global) dan pilihan suara. Keduanya dibaca setiap notifikasi muncul, jadi perubahan
# langsung berlaku tanpa restart. Pilihan: "windows" (suara bawaan Windows, bawaan) atau nama file di
# folder suara notifikasi (lihat utils/notif_sound.py).
SOUND_CHOICE_WINDOWS = "windows"


def get_notification_sound_enabled() -> bool:
    """[notification] sound_enabled. Tidak ada di config atau tidak terbaca = True (bawaan: hidup)."""
    try:
        return config.getboolean('notification', 'sound_enabled', fallback=True)
    except Exception:
        return True


def set_notification_sound_enabled(enabled: bool):
    _set_notification_option('sound_enabled', str(bool(enabled)).lower())


def get_notification_sound_choice() -> str:
    """[notification] sound_choice: "windows" atau nama file suara custom. Kosong/tidak terbaca = "windows"."""
    try:
        value = config.get('notification', 'sound_choice', fallback=SOUND_CHOICE_WINDOWS).strip()
    except Exception:
        return SOUND_CHOICE_WINDOWS
    return value or SOUND_CHOICE_WINDOWS


def set_notification_sound_choice(choice: str):
    _set_notification_option('sound_choice', (choice or SOUND_CHOICE_WINDOWS).strip() or SOUND_CHOICE_WINDOWS)


def get_call_ringtone_enabled() -> bool:
    """[notification] call_ringtone_enabled. Tidak ada di config atau tidak terbaca = True (bawaan: hidup)."""
    try:
        return config.getboolean('notification', 'call_ringtone_enabled', fallback=True)
    except Exception:
        return True


def set_call_ringtone_enabled(enabled: bool):
    _set_notification_option('call_ringtone_enabled', str(bool(enabled)).lower())


def get_call_ringtone_choice() -> str:
    """[notification] call_ringtone_choice: "windows" atau nama file ringtone custom."""
    try:
        value = config.get('notification', 'call_ringtone_choice', fallback=SOUND_CHOICE_WINDOWS).strip()
    except Exception:
        return SOUND_CHOICE_WINDOWS
    return value or SOUND_CHOICE_WINDOWS


def set_call_ringtone_choice(choice: str):
    _set_notification_option('call_ringtone_choice', (choice or SOUND_CHOICE_WINDOWS).strip() or SOUND_CHOICE_WINDOWS)


def _set_notification_option(key: str, value: str):
    """Simpan satu nilai di [notification]; kalau gagal menyimpan, nilai di memori dikembalikan dan
    exception dilempar lagi."""
    if not config.has_section('notification'):
        config.add_section('notification')
    previous = config.get('notification', key, fallback=None)
    config.set('notification', key, value)
    try:
        save_config()
    except Exception:
        if previous is None:
            config.remove_option('notification', key)
        else:
            config.set('notification', key, previous)
        raise


def get_show_notification_context() -> bool:
    """[notification] show_context: True = Windows toasts show the message text (default, also when
    the setting is missing); False = every toast shows the generic text "Message" instead.
    Read on every use, so a change applies immediately. An unreadable value counts as False
    (the privacy-friendlier choice)."""
    try:
        return config.getboolean('notification', 'show_context', fallback=True)
    except Exception:
        return False


# --- TYPING INDICATOR ---
def get_typing_indicator_enabled() -> bool:
    """Whether we SEND the "typing" status to the chat partner (privacy). Default on."""
    try:
        return config.getboolean('privacy', 'send_typing_indicator')
    except Exception:
        return True

def set_typing_indicator_enabled(enabled: bool):
    global typing_indicator_enabled
    with _config_lock:
        if not config.has_section('privacy'):
            config.add_section('privacy')
        config.set('privacy', 'send_typing_indicator', str(enabled).lower())
    save_config()
    typing_indicator_enabled = bool(enabled)

typing_indicator_enabled = get_typing_indicator_enabled()


# --- GROUP INVITATIONS ---
def get_group_invite_mode() -> str:
    """"ask" = show an Accept/Decline popup before joining a group (default, safe),
    "auto" = join immediately."""
    try:
        mode = config.get('groups', 'invite_mode').strip().lower()
    except Exception:
        return "ask"
    return mode if mode in ("ask", "auto") else "ask"

def set_group_invite_mode(mode: str):
    global group_invite_mode
    if mode not in ("ask", "auto"):
        raise ValueError(f"invalid invite mode: {mode!r}")
    with _config_lock:
        if not config.has_section('groups'):
            config.add_section('groups')
        config.set('groups', 'invite_mode', mode)
    save_config()
    group_invite_mode = mode

group_invite_mode = get_group_invite_mode()


# --- PASTE FOLDER PATH -> UNC ---
UNC_PASTE_MODES = ("off", "ask", "always")

def get_unc_paste_mode() -> str:
    """"off" = not checked, "ask" = popup "UNC found, paste UNC?" (default),
    "always" = replaced with the UNC path immediately without asking."""
    try:
        mode = config.get('paste', 'unc_mode').strip().lower()
    except Exception:
        return "ask"
    return mode if mode in UNC_PASTE_MODES else "ask"

def set_unc_paste_mode(mode: str):
    global unc_paste_mode
    if mode not in UNC_PASTE_MODES:
        raise ValueError(f"invalid unc paste mode: {mode!r}")
    with _config_lock:
        if not config.has_section('paste'):
            config.add_section('paste')
        config.set('paste', 'unc_mode', mode)
    save_config()
    unc_paste_mode = mode

unc_paste_mode = get_unc_paste_mode()


# --- ADVANCED UNC LINK DETECTION (paste teks berawalan \\ -> cari path UNC-nya; lihat utils/unc_detect.py) ---
def get_unc_advanced_detection() -> bool:
    """Default mati: algoritma ini mengakses jaringan saat paste (maksimal 0,4 detik), jadi sengaja opt-in."""
    try:
        return config.get('paste', 'unc_advanced').strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        return False

def set_unc_advanced_detection(enabled: bool):
    global unc_advanced_detection
    with _config_lock:
        if not config.has_section('paste'):
            config.add_section('paste')
        config.set('paste', 'unc_advanced', 'true' if enabled else 'false')
    save_config()
    unc_advanced_detection = bool(enabled)

unc_advanced_detection = get_unc_advanced_detection()


def get_open_unc_new_window() -> bool:
    try:
        return config.getboolean('app', 'open_unc_new_window', fallback=True)
    except Exception:
        return True


def get_unc_use_device_name() -> bool:
    """True = gunakan nama perangkat (hostname) alih-alih alamat IP saat membuat link UNC."""
    try:
        return config.getboolean('paste', 'unc_use_device_name', fallback=False)
    except Exception:
        return False


def set_unc_use_device_name(enabled: bool):
    with _config_lock:
        if not config.has_section('paste'):
            config.add_section('paste')
        config.set('paste', 'unc_use_device_name', 'true' if enabled else 'false')
    save_config()


# --- UDP BROADCAST (Security: on/off; default True) ---
def get_udp_broadcast_enabled() -> bool:
    try:
        return config.getboolean('network', 'udp_broadcast_enabled', fallback=True)
    except Exception:
        return True

def set_udp_broadcast_enabled(enabled: bool):
    if not config.has_section('network'):
        config.add_section('network')
    config.set('network', 'udp_broadcast_enabled', 'true' if enabled else 'false')
    save_config()


# --- FORWARD SECRECY (Security: strict mode on/off; default False) ---
def get_forward_secrecy_enabled() -> bool:
    try:
        return config.getboolean('security', 'forward_secrecy', fallback=False)
    except Exception:
        return False


def set_forward_secrecy_enabled(enabled: bool):
    if not config.has_section('security'):
        config.add_section('security')
    config.set('security', 'forward_secrecy', 'true' if enabled else 'false')
    save_config()


# --- REMOVE STALE PEERS AFTER 30 DAYS (Privacy: default False) ---
def get_remove_stale_peers_30d() -> bool:
    try:
        return config.getboolean('privacy', 'remove_stale_peers_30d', fallback=False)
    except Exception:
        return False

def set_remove_stale_peers_30d(enabled: bool):
    if not config.has_section('privacy'):
        config.add_section('privacy')
    config.set('privacy', 'remove_stale_peers_30d', 'true' if enabled else 'false')
    save_config()


# --- MICROPHONE VOLUME (Audio: 0..200%, default 100) ---
def get_mic_volume() -> int:
    try:
        val = int(config.get('audio', 'mic_volume', fallback='100'))
    except Exception:
        val = 100
    return max(0, min(200, val))

def set_mic_volume(percent: int):
    val = max(0, min(200, int(percent)))
    if not config.has_section('audio'):
        config.add_section('audio')
    config.set('audio', 'mic_volume', str(val))
    save_config()


# --- SPEAKER VOLUME (Audio: 0..200%, default 100) ---
def get_speaker_volume() -> int:
    try:
        val = int(config.get('audio', 'speaker_volume', fallback='100'))
    except Exception:
        val = 100
    return max(0, min(200, val))

def set_speaker_volume(percent: int):
    val = max(0, min(200, int(percent)))
    if not config.has_section('audio'):
        config.add_section('audio')
    config.set('audio', 'speaker_volume', str(val))
    save_config()


# --- ZOOM LEVEL (General: Discord-style discrete steps, default 100%) ---
ZOOM_LEVELS = (50, 70, 80, 90, 100, 110, 125, 150)
applied_zoom_level = 100


def _snap_zoom_level(val: int) -> int:
    return min(ZOOM_LEVELS, key=lambda z: abs(z - val))


def get_zoom_level() -> int:
    try:
        val = int(config.get('appearance', 'zoom_level', fallback='100'))
    except Exception:
        val = 100
    return _snap_zoom_level(val)


def set_zoom_level(percent: int):
    val = _snap_zoom_level(int(percent))
    if not config.has_section('appearance'):
        config.add_section('appearance')
    config.set('appearance', 'zoom_level', str(val))
    save_config()


# --- QUICK REPLY ---
QUICK_REPLY_MODES = ("off", "always", "urgent", "toast")
DEFAULT_QUICK_REPLY_MODE = "urgent"


def get_quick_reply_mode() -> str:
    try:
        mode = config.get('quick_reply', 'mode').strip().lower()
    except Exception:
        return DEFAULT_QUICK_REPLY_MODE
    return mode if mode in QUICK_REPLY_MODES else DEFAULT_QUICK_REPLY_MODE


def set_quick_reply_mode(mode: str):
    global quick_reply_mode
    if mode not in QUICK_REPLY_MODES:
        raise ValueError(f"invalid quick reply mode: {mode!r}")
    with _config_lock:
        if not config.has_section('quick_reply'):
            config.add_section('quick_reply')
        config.set('quick_reply', 'mode', mode)
    save_config()
    quick_reply_mode = mode


quick_reply_mode = get_quick_reply_mode()


# --- SETUP / SECURITY / NETWORK EXTENSIONS ---
def get_allow_broadcast_discovery() -> bool:
    """True = reply to UDP broadcast discovery from other peers; False = hidden from broadcast search."""
    try:
        return config.getboolean('security', 'allow_broadcast_discovery', fallback=True)
    except Exception:
        return True


def set_allow_broadcast_discovery(enabled: bool):
    if not config.has_section('security'):
        config.add_section('security')
    config.set('security', 'allow_broadcast_discovery', 'true' if enabled else 'false')
    save_config()


def get_ignore_key_change() -> bool:
    """True (Low security preset) = auto-accept Ed25519 key changes without security warning."""
    try:
        return config.getboolean('security', 'ignore_key_change', fallback=False)
    except Exception:
        return False


def set_ignore_key_change(enabled: bool):
    if not config.has_section('security'):
        config.add_section('security')
    config.set('security', 'ignore_key_change', 'true' if enabled else 'false')
    save_config()


def get_open_unc_confirmation() -> bool:
    """True = show confirmation dialog before opening UNC network paths (\\server\\share)."""
    try:
        return config.getboolean('security', 'open_unc_confirmation', fallback=False)
    except Exception:
        return False


def set_open_unc_confirmation(enabled: bool):
    if not config.has_section('security'):
        config.add_section('security')
    config.set('security', 'open_unc_confirmation', 'true' if enabled else 'false')
    save_config()


def get_preferred_ip() -> str:
    """Preferred primary local IPv4 address (empty = automatic)."""
    try:
        return config.get('network', 'preferred_ip', fallback='').strip()
    except Exception:
        return ''


def set_preferred_ip(ip: str):
    if not config.has_section('network'):
        config.add_section('network')
    config.set('network', 'preferred_ip', (ip or '').strip())
    save_config()


def set_username(name: str):
    global username
    clean = (name or '').strip()
    if not clean:
        return
    if not config.has_section('rootacc'):
        config.add_section('rootacc')
    config.set('rootacc', 'username', clean)
    username = clean
    save_config()


def set_theme(theme_name: str):
    global current_theme
    val = 'white' if (theme_name or '').strip().lower() == 'white' else 'dark'
    if not config.has_section('theme'):
        config.add_section('theme')
    config.set('theme', 'current_theme', val)
    current_theme = val
    save_config()
