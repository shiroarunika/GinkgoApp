"""Portable preferences and device-specific settings share one in-memory parser."""
from configparser import ConfigParser
from io import StringIO
import json
from pathlib import Path
import re

PORTABLE = {("app", "close_to_tray"), ("appearance", "remove_animations"),
            ("theme", "current_theme"), ("quick_reply", "mode"),
            ("notification", "windows_notification_enabled"), ("notification", "show_context")}


def parse(text):
    parser = ConfigParser(interpolation=None)
    parser.read_string(text.lstrip("\ufeff"))
    return parser


def dump(parser):
    buf = StringIO()
    parser.write(buf)
    return buf.getvalue()


def split(parser):
    portable, device = parse(""), parse("")
    device.defaults().update(parser.defaults())
    for section in parser.sections():
        for key, value in parser.items(section, raw=True):
            target = portable if ((section, key) in PORTABLE and
                                  re.fullmatch(r"[\w .-]{1,80}", value)) else device
            if not target.has_section(section):
                target.add_section(section)
            target.set(section, key, value)
    return dump(portable), dump(device)


def read(portable, device, defaults=""):
    result = parse(defaults)
    if Path(portable).is_file():
        safe, _ = split(parse(Path(portable).read_text(encoding="utf-8-sig")))
        result.read_string(safe)
    if Path(device).is_file():
        result.read_string(Path(device).read_text(encoding="utf-8-sig"))
    return result


def portable_theme(path):
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (ValueError, UnicodeError):
        return False
    if not isinstance(obj, dict) or set(obj) - {"name", "palette_version", "active_preset", "dark", "white"}:
        return False

    def safe(value):
        if isinstance(value, dict):
            return all(safe(k) and safe(v) for k, v in value.items())
        if isinstance(value, str):
            return not re.search(r"[A-Za-z]:[\\/]|\\\\|^/", value)
        return isinstance(value, (int, float))

    return safe(obj)
