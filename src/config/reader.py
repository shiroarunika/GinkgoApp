from configparser import ConfigParser
import io
import os
import sys
import ctypes
import threading
import time

from core.paths import resource_path
from data import userdata, profile_settings

def load_custom_font(filename):
    font_path = resource_path(f'assets/fonts/{filename}')
    if not hasattr(ctypes, 'windll'):
        return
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

userdata.remove_stale_tmp()


def _read_text_best_effort(path: str) -> str:
    with open(path, 'rb') as f:
        raw = f.read()
    for enc in ('utf-8-sig', 'cp1252'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def _new_parser() -> ConfigParser:
    return ConfigParser(interpolation=None)


def _parse_ini(path: str) -> ConfigParser:
    parser = _new_parser()
    parser.read_string(_read_text_best_effort(path))
    return parser


def _ini_to_text(parser: ConfigParser) -> str:
    buf = io.StringIO()
    parser.write(buf)
    return buf.getvalue()


from core import vault as vault

_secrets_file = vault.SECRETS_FILE
_secrets_lock = threading.Lock()


def _parse_text(text: str) -> ConfigParser:
    parser = _new_parser()
    parser.read_string(text)
    return parser


SECRETS_RETRY_SECONDS = 10.0
SECRETS_RETRY_INTERVAL = 0.5


class SecretsUnavailableError(OSError):
    pass

def _read_secrets_file():
    deadline = time.monotonic() + SECRETS_RETRY_SECONDS
    while True:
        try:
            data, _legacy = vault.read_file(_secrets_file, allow_plaintext=False, domain="identity")
            return data
        except FileNotFoundError:
            return None
        except vault.VaultUnavailable:
            raise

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
    try:
        data = _read_secrets_file()
        if data is not None:
            return _parse_text(data.decode('utf-8'))
    except (SecretsUnavailableError, vault.VaultUnavailable):
        raise

    except Exception as e:
        raise SecretsUnavailableError("Cannot read secrets.dat. The existing identity was preserved.") from e
    return _new_parser()


def _write_secrets(parser: ConfigParser):
    vault.write_file(_secrets_file, _ini_to_text(parser).encode('utf-8'), domain="identity")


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


file = userdata.CONFIG_FILE
_default_config_file = resource_path('config/config.conf')
if not os.path.exists(_default_config_file):
    for _fallback in ('config.conf', 'supportcode/config.conf'):
        _candidate = resource_path(_fallback)
        if os.path.exists(_candidate):
            _default_config_file = _candidate
            break
_config_lock = threading.Lock()


def _save_settings(parser):
    portable, local = profile_settings.split(parser)
    userdata.atomic_write_text(userdata.DEVICE_FILE, local)
    userdata.atomic_write_text(file, portable)


def _load_config() -> ConfigParser:
    defaults = _read_text_best_effort(_default_config_file)
    parser = profile_settings.read(file, userdata.DEVICE_FILE, defaults)
    if not os.path.exists(file) or not os.path.exists(userdata.DEVICE_FILE):
        _save_settings(parser)
    return parser


config = _load_config()


def save_config():
    with _config_lock:
        _save_settings(config)


def update_network_ports(disc, msg, file_port):
    if not config.has_section('network'):
        config.add_section('network')

    config.set('network', 'discovery_port', str(disc))
    config.set('network', 'message_port', str(msg))
    config.set('network', 'file_port', str(file_port))

    save_config()

try:
    current_theme = config.get('theme', 'current_theme')
except Exception:
    current_theme = 'dark'

import socket as _socket

username = config.get('rootacc', 'username', fallback='').strip() or _socket.gethostname()


def _is_within_dir(path: str, base_dir: str) -> bool:
    try:
        p = os.path.normcase(os.path.abspath(path))
        b = os.path.normcase(os.path.abspath(base_dir))
        return os.path.commonpath([p, b]) == b
    except ValueError:
        return False


def _find_existing_my_default_avatar() -> str:
    try:
        names = os.listdir(userdata.MY_PROFILE_DIR)
    except OSError:
        return ''
    candidates = [
        os.path.join(userdata.MY_PROFILE_DIR, n)
        for n in names
        if n.startswith('my_default_') and n.lower().endswith('.jpg')
    ]
    candidates = [p for p in candidates if os.path.isfile(p)]
    if not candidates:
        return ''
    candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return candidates[0]


def has_custom_pp() -> bool:
    stored = config.get('rootacc', 'pp_path', fallback='').strip()
    if not stored or stored.startswith("\\\\") or stored.startswith("//"):
        return False
    if not _is_within_dir(stored, userdata.MY_PROFILE_DIR):
        return False
    if os.path.basename(stored).startswith('my_default_'):
        return False
    return os.path.isfile(stored)


def _resolve_my_pp_path() -> str:
    default = _find_existing_my_default_avatar() or resource_path('assets/icons/icon_logo.png')
    stored = config.get('rootacc', 'pp_path', fallback='').strip()
    if not stored:
        return default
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
        from core import vault_media as vault_media
        with open(stored, 'rb') as fh:
            vault_media.write_encrypted(target, fh.read())
        config.set('rootacc', 'pp_path', target)
        save_config()
        return target
    except Exception as e:
        userdata.log(f"[WARN] The profile photo could not be moved to the data folder: {type(e).__name__}: {e}")
        return default


my_pp_path = _resolve_my_pp_path()

import uuid as _uuid_module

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

_failed = vault.reencrypt_legacy_files()
if _failed:
    userdata.log(f"[WARN] {_failed} old file(s) could not be re-encrypted yet.")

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
    global my_uuid, ed25519_private_key, x25519_private_key
    if not my_uuid:
        my_uuid = _migrated_uuid or _uuid_module.uuid4().hex
        _set_secret('uuid', my_uuid)
    if not ed25519_private_key:
        ed25519_private_key = _load_or_create_identity_key()
    if not x25519_private_key:
        x25519_private_key = _load_or_create_x25519_key()

discovery_portu1 = config['network']['discovery_port']
message_portu1 = config['network']['message_port']
file_portu1 = config['network']['file_port']


try:
    max_auto_download_mb = config.getint('transfer', 'max_auto_download_mb')
except Exception:
    max_auto_download_mb = 10

try:
    file_approval_timeout = config.getint('transfer', 'file_approval_timeout')
except Exception:
    file_approval_timeout = 60


def set_transfer_limits(max_dl_mb: int, timeout_seconds: int):
    global max_auto_download_mb, file_approval_timeout
    if not config.has_section('transfer'):
        config.add_section('transfer')
    config.set('transfer', 'max_auto_download_mb', str(int(max_dl_mb)))
    config.set('transfer', 'file_approval_timeout', str(int(timeout_seconds)))
    save_config()
    max_auto_download_mb = int(max_dl_mb)
    file_approval_timeout = int(timeout_seconds)


AUTO_RESUME_MODES = ("off", "brief", "always")
DEFAULT_AUTO_RESUME_MODE = "always"


def get_auto_resume_mode() -> str:
    try:
        mode = config.get('transfer', 'auto_resume_mode', fallback=DEFAULT_AUTO_RESUME_MODE).strip().lower()
    except Exception:
        return DEFAULT_AUTO_RESUME_MODE
    return mode if mode in AUTO_RESUME_MODES else DEFAULT_AUTO_RESUME_MODE


def set_auto_resume_mode(mode: str):
    global auto_resume_mode
    if mode not in AUTO_RESUME_MODES:
        raise ValueError(f"invalid auto resume mode: {mode!r}")
    with _config_lock:
        if not config.has_section('transfer'):
            config.add_section('transfer')
        config.set('transfer', 'auto_resume_mode', mode)
    save_config()
    auto_resume_mode = mode


def auto_resume_brief_enabled() -> bool:
    return get_auto_resume_mode() in ("brief", "always")


def auto_resume_long_enabled() -> bool:
    return get_auto_resume_mode() == "always"


auto_resume_mode = get_auto_resume_mode()


HISTORY_RETENTION_DAYS = {"7d": 7, "30d": 30, "1y": 365, "never": None}

def get_history_retention() -> str:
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


def get_allow_ip_roaming() -> bool:
    try:
        return config.getboolean('security', 'allow_ip_roaming', fallback=True)
    except Exception:
        return False

def set_allow_ip_roaming(enabled: bool):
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



def get_close_to_tray() -> bool:
    try:
        return config.getboolean('app', 'close_to_tray', fallback=True)
    except Exception:
        return True

def set_close_to_tray(enabled: bool):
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



def get_audio_device(kind: str) -> str:
    try:
        return config.get('audio', f'{kind}_device', fallback='').strip()
    except Exception:
        return ''

def set_audio_device(kind: str, device_id: str):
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



def get_notification_enabled() -> bool:
    try:
        return config.getboolean('notification', 'windows_notification_enabled')
    except Exception:
        return True

def set_notification_enabled(enabled: bool):
    global notification_enabled
    with _config_lock:
        if not config.has_section('notification'):
            config.add_section('notification')
        config.set('notification', 'windows_notification_enabled', str(enabled).lower())
    save_config()
    notification_enabled = bool(enabled)

notification_enabled = get_notification_enabled()


SOUND_CHOICE_WINDOWS = "windows"


def get_notification_sound_enabled() -> bool:
    try:
        return config.getboolean('notification', 'sound_enabled', fallback=True)
    except Exception:
        return True


def set_notification_sound_enabled(enabled: bool):
    _set_notification_option('sound_enabled', str(bool(enabled)).lower())


def get_notification_sound_choice() -> str:
    try:
        value = config.get('notification', 'sound_choice', fallback=SOUND_CHOICE_WINDOWS).strip()
    except Exception:
        return SOUND_CHOICE_WINDOWS
    return value or SOUND_CHOICE_WINDOWS


def set_notification_sound_choice(choice: str):
    _set_notification_option('sound_choice', (choice or SOUND_CHOICE_WINDOWS).strip() or SOUND_CHOICE_WINDOWS)


def get_call_ringtone_enabled() -> bool:
    try:
        return config.getboolean('notification', 'call_ringtone_enabled', fallback=True)
    except Exception:
        return True


def set_call_ringtone_enabled(enabled: bool):
    _set_notification_option('call_ringtone_enabled', str(bool(enabled)).lower())


def get_call_ringtone_choice() -> str:
    try:
        value = config.get('notification', 'call_ringtone_choice', fallback=SOUND_CHOICE_WINDOWS).strip()
    except Exception:
        return SOUND_CHOICE_WINDOWS
    return value or SOUND_CHOICE_WINDOWS


def set_call_ringtone_choice(choice: str):
    _set_notification_option('call_ringtone_choice', (choice or SOUND_CHOICE_WINDOWS).strip() or SOUND_CHOICE_WINDOWS)


def _set_notification_option(key: str, value: str):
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
    try:
        return config.getboolean('notification', 'show_context', fallback=False)
    except Exception:
        return False


def get_typing_indicator_enabled() -> bool:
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


def get_group_invite_mode() -> str:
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


UNC_PASTE_MODES = ("off", "ask", "always")

def get_unc_paste_mode() -> str:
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


def get_unc_advanced_detection() -> bool:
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


def get_remove_animations() -> bool:
    try:
        return config.getboolean('appearance', 'remove_animations', fallback=False)
    except Exception:
        return False


def set_remove_animations(enabled: bool):
    global remove_animations
    val = bool(enabled)
    with _config_lock:
        if not config.has_section('appearance'):
            config.add_section('appearance')
        config.set('appearance', 'remove_animations', 'true' if val else 'false')
    save_config()
    remove_animations = val


remove_animations = get_remove_animations()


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


def get_allow_broadcast_discovery() -> bool:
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
    try:
        return config.getboolean('security', 'ignore_key_change', fallback=False)
    except Exception:
        return False


def set_ignore_key_change(enabled: bool):
    if not config.has_section('security'):
        config.add_section('security')
    config.set('security', 'ignore_key_change', 'true' if enabled else 'false')
    save_config()


def get_id_change_mode() -> str:
    try:
        raw = config.get('security', 'id_change_mode', fallback='').strip().lower()
        if raw in ('notify', 'ask', 'verify'):
            return raw
    except Exception:
        pass
    if get_ignore_key_change():
        return 'notify'
    if get_forward_secrecy_enabled() and not get_allow_ip_roaming():
        return 'verify'
    return 'ask'


def set_id_change_mode(mode: str):
    val = (mode or 'ask').strip().lower()
    if val not in ('notify', 'ask', 'verify'):
        val = 'ask'
    if not config.has_section('security'):
        config.add_section('security')
    config.set('security', 'id_change_mode', val)
    save_config()


def get_open_unc_confirmation() -> bool:
    try:
        return config.getboolean('security', 'open_unc_confirmation', fallback=False)
    except Exception:
        return False


def set_open_unc_confirmation(enabled: bool):
    if not config.has_section('security'):
        config.add_section('security')
    config.set('security', 'open_unc_confirmation', 'true' if enabled else 'false')
    save_config()


def get_block_screen_capture() -> bool:
    try:
        return config.getboolean('security', 'block_screen_capture', fallback=False)
    except Exception:
        return False


def set_block_screen_capture(enabled: bool):
    if not config.has_section('security'):
        config.add_section('security')
    config.set('security', 'block_screen_capture', 'true' if enabled else 'false')
    save_config()


def get_preferred_ip() -> str:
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


SCREEN_SHARE_RESOLUTIONS = (1080, 720, 480)
SCREEN_SHARE_FPS_OPTIONS = (60, 30, 15)
SCREEN_SHARE_BITRATE_OPTIONS = (2, 4, 8, 12)
DEFAULT_SCREEN_SHARE_RESOLUTION = 1080
DEFAULT_SCREEN_SHARE_FPS = 30
DEFAULT_SCREEN_SHARE_BITRATE_MBPS = 8


def get_screen_share_settings() -> dict:
    try:
        res = config.getint('screen_share', 'resolution', fallback=DEFAULT_SCREEN_SHARE_RESOLUTION)
    except Exception:
        res = DEFAULT_SCREEN_SHARE_RESOLUTION
    if res not in SCREEN_SHARE_RESOLUTIONS:
        res = DEFAULT_SCREEN_SHARE_RESOLUTION

    try:
        fps = config.getint('screen_share', 'fps', fallback=DEFAULT_SCREEN_SHARE_FPS)
    except Exception:
        fps = DEFAULT_SCREEN_SHARE_FPS
    if fps not in SCREEN_SHARE_FPS_OPTIONS:
        fps = DEFAULT_SCREEN_SHARE_FPS

    try:
        bitrate_mbps = config.getint('screen_share', 'bitrate_mbps', fallback=DEFAULT_SCREEN_SHARE_BITRATE_MBPS)
    except Exception:
        bitrate_mbps = DEFAULT_SCREEN_SHARE_BITRATE_MBPS
    if bitrate_mbps not in SCREEN_SHARE_BITRATE_OPTIONS:
        bitrate_mbps = DEFAULT_SCREEN_SHARE_BITRATE_MBPS

    try:
        true_color = config.getboolean('screen_share', 'true_color', fallback=False)
    except Exception:
        true_color = False
    if true_color and res != 1080:
        true_color = False

    try:
        share_audio = config.getboolean('screen_share', 'share_audio', fallback=True)
    except Exception:
        share_audio = True

    return {
        'resolution': res,
        'fps': fps,
        'bitrate_mbps': bitrate_mbps,
        'true_color': true_color,
        'share_audio': share_audio,
    }


def set_screen_share_settings(
    resolution: int,
    fps: int,
    bitrate_mbps: int,
    true_color: bool,
    share_audio: bool,
):
    res = int(resolution) if int(resolution) in SCREEN_SHARE_RESOLUTIONS else DEFAULT_SCREEN_SHARE_RESOLUTION
    fps_val = int(fps) if int(fps) in SCREEN_SHARE_FPS_OPTIONS else DEFAULT_SCREEN_SHARE_FPS
    br_val = int(bitrate_mbps) if int(bitrate_mbps) in SCREEN_SHARE_BITRATE_OPTIONS else DEFAULT_SCREEN_SHARE_BITRATE_MBPS
    tc_val = bool(true_color) and (res == 1080)
    aud_val = bool(share_audio)

    with _config_lock:
        if not config.has_section('screen_share'):
            config.add_section('screen_share')
        config.set('screen_share', 'resolution', str(res))
        config.set('screen_share', 'fps', str(fps_val))
        config.set('screen_share', 'bitrate_mbps', str(br_val))
        config.set('screen_share', 'true_color', 'true' if tc_val else 'false')
        config.set('screen_share', 'share_audio', 'true' if aud_val else 'false')
    save_config()


def get_added_addons() -> list[str]:
    try:
        raw = config.get('addons', 'added', fallback='')
    except Exception:
        return []
    seen = set()
    result = []
    for part in raw.split(','):
        aid = part.strip().lower()
        if aid and aid not in seen:
            seen.add(aid)
            result.append(aid)
    return result


def set_added_addons(addon_ids: list[str]):
    seen = set()
    clean = []
    for item in addon_ids:
        aid = str(item or '').strip().lower()
        if aid and aid not in seen:
            seen.add(aid)
            clean.append(aid)
    with _config_lock:
        had_sec = config.has_section('addons')
        prev = config.get('addons', 'added', fallback=None)
        if not had_sec:
            config.add_section('addons')
        config.set('addons', 'added', ','.join(clean))
    try:
        save_config()
    except Exception:
        with _config_lock:
            if prev is not None:
                config.set('addons', 'added', prev)
            elif had_sec and config.has_section('addons'):
                config.remove_option('addons', 'added')
            elif not had_sec and config.has_section('addons') and not config.options('addons'):
                config.remove_section('addons')
        raise



def is_addon_added(addon_id: str) -> bool:
    aid = str(addon_id or '').strip().lower()
    return bool(aid) and aid in get_added_addons()


def get_addon_enabled(addon_id: str) -> bool:
    aid = str(addon_id or '').strip().lower()
    if not aid:
        return False
    try:
        return config.getboolean('addons', f'{aid}_enabled', fallback=False)
    except Exception:
        return False


def set_addon_enabled(addon_id: str, enabled: bool):
    aid = str(addon_id or '').strip().lower()
    if not aid:
        raise ValueError("addon_id cannot be empty")
    key = f'{aid}_enabled'
    with _config_lock:
        had_sec = config.has_section('addons')
        prev = config.get('addons', key, fallback=None)
        if not had_sec:
            config.add_section('addons')
        config.set('addons', key, 'true' if enabled else 'false')
    try:
        save_config()
    except Exception:
        with _config_lock:
            if prev is not None:
                config.set('addons', key, prev)
            elif had_sec and config.has_section('addons'):
                config.remove_option('addons', key)
            elif not had_sec and config.has_section('addons') and not config.options('addons'):
                config.remove_section('addons')
        raise



def add_addon(addon_id: str):
    aid = str(addon_id or '').strip().lower()
    if not aid:
        raise ValueError("addon_id cannot be empty")
    current = get_added_addons()
    if aid not in current:
        current.append(aid)
    key = f'{aid}_enabled'
    with _config_lock:
        had_sec = config.has_section('addons')
        prev_added = config.get('addons', 'added', fallback=None)
        prev_enabled = config.get('addons', key, fallback=None)
        if not had_sec:
            config.add_section('addons')
        config.set('addons', 'added', ','.join(current))
        config.set('addons', key, 'true')
    try:
        save_config()
    except Exception:
        with _config_lock:
            if prev_added is not None:
                config.set('addons', 'added', prev_added)
            elif config.has_section('addons'):
                config.remove_option('addons', 'added')
            if prev_enabled is not None:
                config.set('addons', key, prev_enabled)
            elif config.has_section('addons'):
                config.remove_option('addons', key)
            if not had_sec and config.has_section('addons') and not config.options('addons'):
                config.remove_section('addons')
        raise


def remove_addon(addon_id: str):
    aid = str(addon_id or '').strip().lower()
    if not aid:
        return
    current = [x for x in get_added_addons() if x != aid]
    key = f'{aid}_enabled'
    with _config_lock:
        had_sec = config.has_section('addons')
        prev_added = config.get('addons', 'added', fallback=None)
        prev_enabled = config.get('addons', key, fallback=None)
        if not had_sec:
            config.add_section('addons')
        config.set('addons', 'added', ','.join(current))
        config.set('addons', key, 'false')
    try:
        save_config()
    except Exception:
        with _config_lock:
            if prev_added is not None:
                config.set('addons', 'added', prev_added)
            elif config.has_section('addons'):
                config.remove_option('addons', 'added')
            if prev_enabled is not None:
                config.set('addons', key, prev_enabled)
            elif config.has_section('addons'):
                config.remove_option('addons', key)
            if not had_sec and config.has_section('addons') and not config.options('addons'):
                config.remove_section('addons')
        raise


# ---- Advanced settings (stored in device.conf) ----

def _get_adv_bool(key: str, default: bool = False) -> bool:
    try:
        return config.getboolean('advanced', key, fallback=default)
    except Exception:
        return default


def _set_adv_val(key: str, value: str):
    with _config_lock:
        had_sec = config.has_section('advanced')
        prev = config.get('advanced', key, fallback=None)
        if not had_sec:
            config.add_section('advanced')
        config.set('advanced', key, str(value))
    try:
        save_config()
    except Exception:
        with _config_lock:
            if prev is not None:
                config.set('advanced', key, prev)
            elif had_sec and config.has_section('advanced'):
                config.remove_option('advanced', key)
            elif not had_sec and config.has_section('advanced') and not config.options('advanced'):
                config.remove_section('advanced')
        raise


def get_strict_ram_usage() -> bool:
    return _get_adv_bool('strict_ram_usage', False)


def set_strict_ram_usage(enabled: bool):
    _set_adv_val('strict_ram_usage', 'true' if enabled else 'false')


def get_force_tpm() -> bool:
    return _get_adv_bool('force_tpm', False)


def set_force_tpm(enabled: bool):
    _set_adv_val('force_tpm', 'true' if enabled else 'false')


def get_force_gva1s() -> bool:
    return _get_adv_bool('force_gva1s', False)


def set_force_gva1s(enabled: bool):
    _set_adv_val('force_gva1s', 'true' if enabled else 'false')


def get_disable_file_encryption() -> bool:
    return _get_adv_bool('disable_file_encryption', False)


def set_disable_file_encryption(enabled: bool):
    _set_adv_val('disable_file_encryption', 'true' if enabled else 'false')


def get_disable_vault_service() -> bool:
    if userdata.BOUND_BUILD:
        return False
    return _get_adv_bool('disable_vault_service', False)


def set_disable_vault_service(enabled: bool):
    if userdata.BOUND_BUILD:
        raise PermissionError("GinkgoVaultService cannot be disabled in signed Release builds.")
    _set_adv_val('disable_vault_service', 'true' if enabled else 'false')


def get_force_disable_ephemeral_key() -> bool:
    return _get_adv_bool('force_disable_ephemeral_key', False)


def set_force_disable_ephemeral_key(enabled: bool):
    _set_adv_val('force_disable_ephemeral_key', 'true' if enabled else 'false')


def get_bound_adapter() -> tuple[str, str]:
    try:
        name = config.get('advanced', 'bound_adapter_name', fallback='').strip()
        ip = config.get('advanced', 'bound_adapter_ip', fallback='').strip()
        return name, ip
    except Exception:
        return '', ''


def set_bound_adapter(name: str, ip: str):
    n = str(name or '').strip()
    a = str(ip or '').strip()
    with _config_lock:
        if not config.has_section('advanced'):
            config.add_section('advanced')
        config.set('advanced', 'bound_adapter_name', n)
        config.set('advanced', 'bound_adapter_ip', a)
        if a:
            if not config.has_section('network'):
                config.add_section('network')
            config.set('network', 'preferred_ip', a)
    save_config()


def get_clear_inactive_chat() -> bool:
    return _get_adv_bool('clear_inactive_chat', False)


def set_clear_inactive_chat(enabled: bool):
    _set_adv_val('clear_inactive_chat', 'true' if enabled else 'false')


def get_clear_inactive_grace_sec() -> int:
    try:
        val = int(config.get('advanced', 'clear_inactive_grace_sec', fallback='30'))
        return max(0, min(600, val))
    except Exception:
        return 30


def set_clear_inactive_grace_sec(seconds: int):
    val = max(0, min(600, int(seconds)))
    _set_adv_val('clear_inactive_grace_sec', str(val))


def get_block_executable_files() -> bool:
    return _get_adv_bool('block_executable_files', False)


def set_block_executable_files(enabled: bool):
    _set_adv_val('block_executable_files', 'true' if enabled else 'false')


DELETED_MSG_RETENTION_DAYS = (0, 7, 14, 30)


def get_deleted_msg_retention_days() -> int:
    try:
        val = int(config.get('advanced', 'deleted_msg_retention_days', fallback='0'))
        return val if val in DELETED_MSG_RETENTION_DAYS else 0
    except Exception:
        return 0


def set_deleted_msg_retention_days(days: int):
    val = int(days)
    if val not in DELETED_MSG_RETENTION_DAYS:
        raise ValueError(f"Invalid deleted_msg_retention_days: {days!r}")
    _set_adv_val('deleted_msg_retention_days', str(val))


