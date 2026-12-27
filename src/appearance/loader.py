import json
import os
import re

from data import userdata

from .schema import PALETTE_VERSION, SCHEMA, THEMES

OLD_V2_GROUPS = (
    "window", "border", "alert", "bubble_button", "reply_bar", "settings_button",
    "popup", "dialog", "dialog_button", "topbar", "header", "sidebar",
    "sidebar_button", "composer", "scrollbar", "highlight",
)

LEGACY_SECTIONS = [
    "win", "topframe", "textbox", "global", "main_windowed", "main_chat", "whitethemehere",
    "win_white", "topframe_white", "textbox_white", "global_white", "main_windowed_white", "main_chat_white",
]

DEFAULT_PRESET_ID = "__default__"
DEFAULT_PRESET_NAME = "Teal Nocturne (Default)"
CUSTOM_PRESET_ID = "__custom__"
BUILTIN_ICHO_MATCHA_ID = "__builtin_icho_matcha__"
BUILTIN_MAGNOLIA_ID = "__builtin_magnolia__"
BUILTIN_PEACH_DUSK_ID = "__builtin_peach_dusk__"
BUILTIN_NEGATIVE_SPACE_ID = "__builtin_negative_space__"

BUILTIN_PRESETS = {
    BUILTIN_ICHO_MATCHA_ID: {
        "name": "Ichō Matcha",
        "dark": {
            "surface": {
                "base": "#1B211A",
                "panel": "#212920",
                "card": "#273126",
                "header": "#2D392C",
                "overlay": "rgba(0, 0, 0, 0)",
            },
            "text": {
                "primary": "#ffffff",
                "secondary": "#dbdbdb",
                "muted": "#9BAA97",
                "disabled": "#5E6B5B",
            },
            "control": {
                "background": "#324031",
                "hover": "#3C4E3A",
                "pressed": "#151A14",
                "border": "#374635",
                "active_row": "#364734",
                "scroll_handle": "#3E503B",
                "scroll_hover": "#628141",
            },
            "accent": {
                "primary": "#628141",
                "primary_hover": "#8BAE66",
                "primary_pressed": "#4C6632",
                "highlight": "#EBD5AB",
                "on_accent": "#ffffff",
            },
            "bubble": {
                "mine": "#3D5231",
                "theirs": "#273126",
                "quote_background": "rgba(235, 213, 171, 30)",
                "quoted_highlight": "#4A6238",
            },
            "status": {
                "online": "#8BAE66",
                "offline": "#7C8B79",
                "unread": "#ef4444",
                "delivered": "#EBD5AB",
                "failed": "#f05252",
                "pending": "#dbdbdb",
                "danger": "#b4232a",
                "urgent": "#d97706",
            },
        },
        "white": {
            "surface": {
                "base": "#EDE2CC",
                "panel": "#F6EFE0",
                "card": "#FBF7EE",
                "header": "#FBF7EE",
                "overlay": "rgba(27, 33, 26, 0)",
            },
            "text": {
                "primary": "#1B211A",
                "secondary": "#384435",
                "muted": "#63705E",
                "disabled": "#9EA899",
            },
            "control": {
                "background": "#E6D9BE",
                "hover": "#DECBA8",
                "pressed": "#D2BC93",
                "border": "#D8C9AA",
                "active_row": "#E0D2B6",
                "scroll_handle": "#CBB891",
                "scroll_hover": "#8BAE66",
            },
            "accent": {
                "primary": "#628141",
                "primary_hover": "#4F6A34",
                "primary_pressed": "#3B5027",
                "highlight": "#628141",
                "on_accent": "#ffffff",
            },
            "bubble": {
                "mine": "#C2D4A8",
                "theirs": "#FBF7EE",
                "quote_background": "rgba(98, 129, 65, 26)",
                "quoted_highlight": "#AEC68E",
            },
            "status": {
                "online": "#628141",
                "offline": "#7C8B79",
                "unread": "#e03131",
                "delivered": "#628141",
                "failed": "#d93025",
                "pending": "#63705E",
                "danger": "#c92a2a",
                "urgent": "#ea580c",
            },
        },
    },
    BUILTIN_MAGNOLIA_ID: {
        "name": "Magnolia",
        "dark": {
            "surface": {
                "base": "#1A1016",
                "panel": "#23151E",
                "card": "#2C1B26",
                "header": "#34202D",
                "overlay": "rgba(0, 0, 0, 0)",
            },
            "text": {
                "primary": "#ffffff",
                "secondary": "#dbdbdb",
                "muted": "#B594A6",
                "disabled": "#6E5462",
            },
            "control": {
                "background": "#3A2433",
                "hover": "#4A2E41",
                "pressed": "#170E14",
                "border": "#442A3B",
                "active_row": "#452B3C",
                "scroll_handle": "#4D3043",
                "scroll_hover": "#BE5985",
            },
            "accent": {
                "primary": "#BE5985",
                "primary_hover": "#EC7FA9",
                "primary_pressed": "#9A4369",
                "highlight": "#FFB8E0",
                "on_accent": "#ffffff",
            },
            "bubble": {
                "mine": "#542841",
                "theirs": "#2C1B26",
                "quote_background": "rgba(255, 184, 224, 28)",
                "quoted_highlight": "#663150",
            },
            "status": {
                "online": "#4ADE80",
                "offline": "#8F7383",
                "unread": "#ef4444",
                "delivered": "#FFB8E0",
                "failed": "#f05252",
                "pending": "#dbdbdb",
                "danger": "#b4232a",
                "urgent": "#d97706",
            },
        },
        "white": {
            "surface": {
                "base": "#FFEDFA",
                "panel": "#FFF5FC",
                "card": "#ffffff",
                "header": "#ffffff",
                "overlay": "rgba(58, 22, 40, 0)",
            },
            "text": {
                "primary": "#3A1628",
                "secondary": "#66344C",
                "muted": "#926279",
                "disabled": "#C4A3B3",
            },
            "control": {
                "background": "#FCE0F1",
                "hover": "#F9CCE7",
                "pressed": "#FFB8E0",
                "border": "#F2CBE1",
                "active_row": "#FAD7EC",
                "scroll_handle": "#E8A8CB",
                "scroll_hover": "#EC7FA9",
            },
            "accent": {
                "primary": "#BE5985",
                "primary_hover": "#A74772",
                "primary_pressed": "#8A375C",
                "highlight": "#BE5985",
                "on_accent": "#ffffff",
            },
            "bubble": {
                "mine": "#F7C6E2",
                "theirs": "#ffffff",
                "quote_background": "rgba(236, 127, 169, 32)",
                "quoted_highlight": "#FFB8E0",
            },
            "status": {
                "online": "#2e9e44",
                "offline": "#9E7A8D",
                "unread": "#e03131",
                "delivered": "#BE5985",
                "failed": "#d93025",
                "pending": "#926279",
                "danger": "#c92a2a",
                "urgent": "#ea580c",
            },
        },
    },
    BUILTIN_PEACH_DUSK_ID: {
        "name": "Peach Dusk",
        "dark": {
            "surface": {
                "base": "#120B09",
                "panel": "#19100D",
                "card": "#211511",
                "header": "#281A15",
                "overlay": "rgba(0, 0, 0, 0)",
            },
            "text": {
                "primary": "#ffffff",
                "secondary": "#dbdbdb",
                "muted": "#A88D82",
                "disabled": "#634F47",
            },
            "control": {
                "background": "#2D1E18",
                "hover": "#3A271F",
                "pressed": "#100907",
                "border": "#36241D",
                "active_row": "#35231C",
                "scroll_handle": "#3D2921",
                "scroll_hover": "#8A3D29",
            },
            "accent": {
                "primary": "#8A3D29",
                "primary_hover": "#B5583D",
                "primary_pressed": "#6B2D1D",
                "highlight": "#F8BE97",
                "on_accent": "#ffffff",
            },
            "bubble": {
                "mine": "#422117",
                "theirs": "#211511",
                "quote_background": "rgba(248, 190, 151, 26)",
                "quoted_highlight": "#542B1E",
            },
            "status": {
                "online": "#4ADE80",
                "offline": "#876F66",
                "unread": "#ef4444",
                "delivered": "#F8BE97",
                "failed": "#f05252",
                "pending": "#dbdbdb",
                "danger": "#b4232a",
                "urgent": "#EB8D62",
            },
        },
        "white": {
            "surface": {
                "base": "#FFF0E2",
                "panel": "#FFF7F0",
                "card": "#ffffff",
                "header": "#ffffff",
                "overlay": "rgba(54, 24, 16, 0)",
            },
            "text": {
                "primary": "#361810",
                "secondary": "#613426",
                "muted": "#8E6151",
                "disabled": "#C2A295",
            },
            "control": {
                "background": "#FCE2CC",
                "hover": "#F9D1B1",
                "pressed": "#F8BE97",
                "border": "#F0CEB3",
                "active_row": "#FAD9BE",
                "scroll_handle": "#E5B390",
                "scroll_hover": "#EB8D62",
            },
            "accent": {
                "primary": "#8A3D29",
                "primary_hover": "#A14B34",
                "primary_pressed": "#6E2F1F",
                "highlight": "#8A3D29",
                "on_accent": "#ffffff",
            },
            "bubble": {
                "mine": "#F5C7A4",
                "theirs": "#ffffff",
                "quote_background": "rgba(235, 141, 98, 32)",
                "quoted_highlight": "#F8BE97",
            },
            "status": {
                "online": "#2e9e44",
                "offline": "#9E7A6C",
                "unread": "#e03131",
                "delivered": "#8A3D29",
                "failed": "#d93025",
                "pending": "#8E6151",
                "danger": "#c92a2a",
                "urgent": "#ea580c",
            },
        },
    },
    BUILTIN_NEGATIVE_SPACE_ID: {
        "name": "Negative Space",
        "dark": {
            "surface": {
                "base": "#181818",
                "panel": "#1F1F1F",
                "card": "#252526",
                "header": "#2B2B2B",
                "overlay": "rgba(0, 0, 0, 0)",
            },
            "text": {
                "primary": "#ffffff",
                "secondary": "#CCCCCC",
                "muted": "#8E8E8E",
                "disabled": "#5A5A5A",
            },
            "control": {
                "background": "#313131",
                "hover": "#3D3D3D",
                "pressed": "#141414",
                "border": "#383838",
                "active_row": "#373737",
                "scroll_handle": "#424242",
                "scroll_hover": "#5A5A5A",
            },
            "accent": {
                "primary": "#E5E5E5",
                "primary_hover": "#ffffff",
                "primary_pressed": "#C8C8C8",
                "highlight": "#E5E5E5",
                "on_accent": "#141414",
            },
            "bubble": {
                "mine": "#333333",
                "theirs": "#252526",
                "quote_background": "rgba(255, 255, 255, 22)",
                "quoted_highlight": "#424242",
            },
            "status": {
                "online": "#E5E5E5",
                "offline": "#6E6E6E",
                "unread": "#ffffff",
                "delivered": "#D4D4D4",
                "failed": "#B8B8B8",
                "pending": "#8E8E8E",
                "danger": "#CCCCCC",
                "urgent": "#B8B8B8",
            },
        },
        "white": {
            "surface": {
                "base": "#F0F0F0",
                "panel": "#F8F8F8",
                "card": "#ffffff",
                "header": "#ffffff",
                "overlay": "rgba(0, 0, 0, 0)",
            },
            "text": {
                "primary": "#1F1F1F",
                "secondary": "#474747",
                "muted": "#757575",
                "disabled": "#B0B0B0",
            },
            "control": {
                "background": "#E6E6E6",
                "hover": "#DADADA",
                "pressed": "#CCCCCC",
                "border": "#DCDCDC",
                "active_row": "#E2E2E2",
                "scroll_handle": "#C4C4C4",
                "scroll_hover": "#9E9E9E",
            },
            "accent": {
                "primary": "#1F1F1F",
                "primary_hover": "#383838",
                "primary_pressed": "#000000",
                "highlight": "#1F1F1F",
                "on_accent": "#ffffff",
            },
            "bubble": {
                "mine": "#DCDCDC",
                "theirs": "#ffffff",
                "quote_background": "rgba(0, 0, 0, 18)",
                "quoted_highlight": "#CCCCCC",
            },
            "status": {
                "online": "#1F1F1F",
                "offline": "#9E9E9E",
                "unread": "#1F1F1F",
                "delivered": "#474747",
                "failed": "#333333",
                "pending": "#757575",
                "danger": "#2B2B2B",
                "urgent": "#4A4A4A",
            },
        },
    },
}

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_RGBA_RE = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*(?:,\s*(\d{1,3}(?:\.\d+)?%?)\s*)?\)$",
    re.I,
)


def section_name(theme_name: str, group: str) -> str:
    return f"{theme_name}.{group}"


def is_valid_color_value(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    if _HEX_RE.match(s):
        return True
    m = _RGBA_RE.match(s)
    if m:
        r, g, b = (int(m.group(i)) for i in (1, 2, 3))
        if max(r, g, b) > 255:
            return False
        if m.group(4):
            raw = m.group(4)
            if raw.endswith("%"):
                v = float(raw[:-1])
                return 0.0 <= v <= 100.0
            if "." in raw:
                v = float(raw)
                return 0.0 <= v <= 255.0
            return 0 <= int(raw) <= 255
        return True
    return False


def default_palette(theme_name: str) -> dict:
    out = {}
    for group, (_title, entries) in SCHEMA.items():
        out[group] = {
            key: (white if theme_name == "white" else dark)
            for key, dark, white, _legacy, _doc in entries
        }
    return out


def default_theme_document() -> dict:
    return {
        "name": DEFAULT_PRESET_NAME,
        "palette_version": PALETTE_VERSION,
        "active_preset": DEFAULT_PRESET_ID,
        "dark": default_palette("dark"),
        "white": default_palette("white"),
    }


def _normalize_palette(raw_palette: dict | None, theme_name: str) -> dict:
    base = default_palette(theme_name)
    if not isinstance(raw_palette, dict):
        return base
    for group, defaults in base.items():
        grp_in = raw_palette.get(group)
        if not isinstance(grp_in, dict):
            continue
        for key in defaults:
            val = grp_in.get(key)
            if isinstance(val, str) and val.strip():
                defaults[key] = val.strip()
    return base


def _read_config_palette(config, theme_name: str) -> dict:
    out = {}
    for group, (_title, entries) in SCHEMA.items():
        sec = section_name(theme_name, group)
        values = {}
        for key, dark, white, _legacy, _doc in entries:
            value = config.get(sec, key, fallback=None) if config.has_section(sec) else None
            if not (value or "").strip():
                value = white if theme_name == "white" else dark
            values[key] = value.strip()
        out[group] = values
    return out


def has_config_theme_sections(config) -> bool:
    if any(config.has_section(section_name(t, g)) for t in THEMES for g in SCHEMA):
        return True
    if any(config.has_section(section_name(t, g)) for t in THEMES for g in OLD_V2_GROUPS):
        return True
    if any(config.has_section(sec) for sec in LEGACY_SECTIONS):
        return True
    if config.has_section("theme") and config.has_option("theme", "palette_version"):
        return True
    return False


def strip_config_theme_sections(config) -> bool:
    changed = False
    for sec in LEGACY_SECTIONS:
        if config.has_section(sec):
            config.remove_section(sec)
            changed = True
    for t in THEMES:
        for old_g in OLD_V2_GROUPS:
            sec = section_name(t, old_g)
            if config.has_section(sec):
                config.remove_section(sec)
                changed = True
        for group in SCHEMA:
            sec = section_name(t, group)
            if config.has_section(sec):
                config.remove_section(sec)
                changed = True
    if config.has_section("theme") and config.has_option("theme", "palette_version"):
        config.remove_option("theme", "palette_version")
        changed = True
    return changed


def _extract_document_from_config(config) -> dict:
    try:
        ver = int(config.get("theme", "palette_version", fallback="1"))
    except ValueError:
        ver = 1

    doc = default_theme_document()
    if ver >= PALETTE_VERSION:
        doc["dark"] = _read_config_palette(config, "dark")
        doc["white"] = _read_config_palette(config, "white")
        is_def = (doc["dark"] == default_palette("dark") and doc["white"] == default_palette("white"))
        doc["active_preset"] = DEFAULT_PRESET_ID if is_def else CUSTOM_PRESET_ID
        doc["name"] = DEFAULT_PRESET_NAME if is_def else "Custom"
        return doc

    # Older palette version: keep user's overlay alpha if present, reset colors to v3 defaults
    for t in THEMES:
        old_dlg = section_name(t, "dialog")
        if config.has_section(old_dlg) and config.has_option(old_dlg, "overlay"):
            ov = config.get(old_dlg, "overlay").strip()
            if ov:
                doc[t]["surface"]["overlay"] = ov
    return doc


def save_theme_document(doc: dict, path: str | None = None) -> None:
    target = path or userdata.THEME_FILE
    clean = {
        "name": str(doc.get("name") or "Custom").strip() or "Custom",
        "palette_version": PALETTE_VERSION,
        "active_preset": str(doc.get("active_preset") or CUSTOM_PRESET_ID),
        "dark": _normalize_palette(doc.get("dark"), "dark"),
        "white": _normalize_palette(doc.get("white"), "white"),
    }
    text = json.dumps(clean, indent=2, ensure_ascii=False) + "\n"
    userdata.atomic_write_text(target, text)


def load_theme_document(path: str | None = None) -> dict:
    target = path or userdata.THEME_FILE
    try:
        with open(target, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return default_theme_document()
    if not isinstance(raw, dict):
        return default_theme_document()
    return {
        "name": str(raw.get("name") or "Custom").strip() or "Custom",
        "palette_version": int(raw.get("palette_version") or PALETTE_VERSION),
        "active_preset": str(raw.get("active_preset") or DEFAULT_PRESET_ID),
        "dark": _normalize_palette(raw.get("dark"), "dark"),
        "white": _normalize_palette(raw.get("white"), "white"),
    }


def ensure_theme_file(config) -> dict:
    """Ensure theme.json exists (migrating from config.conf if needed) and clean config.conf."""
    theme_path = userdata.THEME_FILE
    if not os.path.isfile(theme_path):
        doc = _extract_document_from_config(config) if has_config_theme_sections(config) else default_theme_document()
        try:
            save_theme_document(doc, theme_path)
        except OSError as exc:
            userdata.log(f"[WARN] Failed to write theme.json: {exc}")
            return doc
        if strip_config_theme_sections(config):
            from config import reader as configreader
            try:
                configreader.save_config()
            except OSError as exc:
                userdata.log(f"[WARN] Failed to clean migrated theme sections from config.conf: {exc}")
        return doc

    doc = load_theme_document(theme_path)
    if has_config_theme_sections(config) and strip_config_theme_sections(config):
        from config import reader as configreader
        try:
            configreader.save_config()
        except OSError as exc:
            userdata.log(f"[WARN] Failed to clean legacy theme sections from config.conf: {exc}")
    return doc


def read_palette(theme_name: str, doc: dict | None = None) -> dict:
    data = doc if isinstance(doc, dict) else load_theme_document()
    return _normalize_palette(data.get(theme_name), theme_name)


def list_theme_presets() -> list[tuple[str, str]]:
    """Return list of (preset_id, display_name) for the Appearance dropdown."""
    presets: list[tuple[str, str]] = [(DEFAULT_PRESET_ID, DEFAULT_PRESET_NAME)]
    for pid, spec in BUILTIN_PRESETS.items():
        presets.append((pid, spec["name"]))
    themes_dir = userdata.THEMES_DIR
    try:
        os.makedirs(themes_dir, exist_ok=True)
        names = sorted(
            f for f in os.listdir(themes_dir)
            if f.lower().endswith(".json") and os.path.isfile(os.path.join(themes_dir, f))
        )
    except OSError:
        names = []
    for fname in names:
        fpath = os.path.join(themes_dir, fname)
        label = os.path.splitext(fname)[0]
        try:
            with open(fpath, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict) and isinstance(raw.get("name"), str) and raw["name"].strip():
                label = raw["name"].strip()
        except (OSError, ValueError):
            continue
        presets.append((fname, label))
    return presets


def apply_theme_preset(preset_id: str) -> dict:
    if preset_id == DEFAULT_PRESET_ID:
        doc = default_theme_document()
        save_theme_document(doc)
        return doc
    if preset_id in BUILTIN_PRESETS:
        spec = BUILTIN_PRESETS[preset_id]
        doc = {
            "name": spec["name"],
            "palette_version": PALETTE_VERSION,
            "active_preset": preset_id,
            "dark": _normalize_palette(spec.get("dark"), "dark"),
            "white": _normalize_palette(spec.get("white"), "white"),
        }
        save_theme_document(doc)
        return doc
    fpath = os.path.join(userdata.THEMES_DIR, os.path.basename(preset_id))
    if not os.path.isfile(fpath):
        raise FileNotFoundError(f"Theme file not found: {preset_id}")
    doc = load_theme_document(fpath)
    doc["active_preset"] = os.path.basename(preset_id)
    save_theme_document(doc)
    return doc


def _slugify_theme_filename(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", (name or "").strip()).strip("._-")
    if not slug or slug.lower() in ("default", "custom", "theme"):
        slug = "imported_theme"
    return slug[:60]


def import_theme_file(source_path: str) -> tuple[str, str]:
    """Validate an external theme JSON file, copy it to themes/, activate it, and return (preset_id, name)."""
    with open(source_path, encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("Theme JSON must be a JSON object.")

    has_dark = isinstance(raw.get("dark"), dict)
    has_white = isinstance(raw.get("white"), dict)
    if not has_dark and not has_white:
        raise ValueError("Theme JSON must contain a 'dark' or 'white' color section.")

    invalid_keys = []
    for mode in THEMES:
        sec = raw.get(mode)
        if sec is None:
            continue
        if not isinstance(sec, dict):
            raise ValueError(f"Section '{mode}' must be a JSON object.")
        for group, (_title, entries) in SCHEMA.items():
            grp = sec.get(group)
            if grp is None:
                continue
            if not isinstance(grp, dict):
                raise ValueError(f"Section '{mode}.{group}' must be a JSON object.")
            valid_keys = {k for k, *_ in entries}
            for k, v in grp.items():
                if k in valid_keys and (not isinstance(v, str) or not is_valid_color_value(v)):
                    invalid_keys.append(f"{mode}.{group}.{k}")
    if invalid_keys:
        preview = ", ".join(invalid_keys[:8]) + ("..." if len(invalid_keys) > 8 else "")
        raise ValueError(f"Invalid color value(s): {preview}")

    fallback_name = os.path.splitext(os.path.basename(source_path))[0]
    raw_name = raw.get("name") if isinstance(raw.get("name"), str) else ""
    display_name = raw_name.strip() or fallback_name or "Imported Theme"
    if display_name.lower() in ("default", "theme"):
        display_name = fallback_name if fallback_name.lower() not in ("default", "theme") else "Imported Theme"

    os.makedirs(userdata.THEMES_DIR, exist_ok=True)
    base_slug = _slugify_theme_filename(display_name)
    fname = f"{base_slug}.json"
    dest = os.path.join(userdata.THEMES_DIR, fname)

    doc = {
        "name": display_name,
        "palette_version": PALETTE_VERSION,
        "active_preset": fname,
        "dark": _normalize_palette(raw.get("dark"), "dark"),
        "white": _normalize_palette(raw.get("white"), "white"),
    }
    save_theme_document(doc, dest)
    save_theme_document(doc, userdata.THEME_FILE)
    return fname, display_name
