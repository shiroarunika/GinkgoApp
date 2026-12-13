"""Reads colors from config.conf. Order: new [dark.<group>] sections -> OLD config -> schema defaults."""
from .schema import ALIAS_GROUPS, PALETTE_VERSION, SCHEMA, THEMES, V1_DEFAULTS


def section_name(theme_name: str, group: str) -> str:
    return f"{theme_name}.{group}"


def _legacy_value(config, theme_name: str, legacy):
    if legacy is None:
        return None
    section, key = legacy
    if theme_name == "white":
        sec_w, key_w = f"{section}_white", f"{key}_white"
        if config.has_option(sec_w, key_w):
            return config.get(sec_w, key_w)
        return None   # the old config has no _white block for this key -> white default
    return config.get(section, key) if config.has_option(section, key) else None


def read_palette(config, theme_name: str) -> dict:
    """{group: {key: color}} for theme `theme_name`."""
    out = {}
    for group, (_title, entries) in SCHEMA.items():
        sec = section_name(theme_name, group)
        values = {}
        for key, dark, white, legacy, _doc in entries:
            value = config.get(sec, key, fallback=None) if config.has_section(sec) else None
            if not (value or "").strip() and group in ALIAS_GROUPS:
                old_sec = section_name(theme_name, ALIAS_GROUPS[group])
                value = config.get(old_sec, key, fallback=None) if config.has_section(old_sec) else None
            if not (value or "").strip():
                value = _legacy_value(config, theme_name, legacy)
            if not (value or "").strip():
                value = white if theme_name == "white" else dark
            values[key] = value.strip()
        out[group] = values
    return out


def has_new_sections(config) -> bool:
    return any(config.has_section(section_name(t, g)) for t in THEMES for g in SCHEMA)


LEGACY_SECTIONS = [
    "win", "topframe", "textbox", "global", "main_windowed", "main_chat", "whitethemehere",
    "win_white", "topframe_white", "textbox_white", "global_white", "main_windowed_white", "main_chat_white",
]


def migrate_config(config) -> bool:
    """Convert an old config to the new format (all user values are kept).
    Returns True if the config changed and needs to be saved."""
    if has_new_sections(config):
        return False
    palettes = {t: read_palette(config, t) for t in THEMES}
    for theme_name in THEMES:
        for group, values in palettes[theme_name].items():
            sec = section_name(theme_name, group)
            config.add_section(sec)
            for key, value in values.items():
                config.set(sec, key, value)
    for sec in LEGACY_SECTIONS:
        if config.has_section(sec):
            config.remove_section(sec)
    if not config.has_section("theme"):
        config.add_section("theme")
    config.set("theme", "palette_version", str(PALETTE_VERSION))
    return True


def upgrade_palette_v2(config) -> bool:
    """Upgrade unmodified v1 palette defaults to v2 while preserving custom user colors."""
    try:
        ver = int(config.get("theme", "palette_version", fallback="1"))
    except ValueError:
        ver = 1
    if ver >= PALETTE_VERSION:
        return False
    if not config.has_section("theme"):
        config.add_section("theme")
    for theme_name in THEMES:
        for group, (_title, entries) in SCHEMA.items():
            sec = section_name(theme_name, group)
            if not config.has_section(sec):
                continue
            for key, dark, white, _legacy, _doc in entries:
                new_default = white if theme_name == "white" else dark
                cur = config.get(sec, key, fallback="").strip()
                old_default = V1_DEFAULTS.get((theme_name, group, key), "")
                if not cur or (old_default and cur.lower() == old_default.lower()):
                    config.set(sec, key, new_default)
    config.set("theme", "palette_version", str(PALETTE_VERSION))
    return True


def render_theme_text(palettes: dict) -> str:
    """config.conf text for the theme section (used to create the default config; includes function comments)."""
    lines = []
    for theme_name in THEMES:
        lines.append(f"# {'=' * 14} {theme_name.upper()} THEME {'=' * 14}\n")
        for group, (title, entries) in SCHEMA.items():
            lines.append(f"# {title}")
            lines.append(f"[{section_name(theme_name, group)}]")
            for key, _d, _w, _l, doc in entries:
                if doc:
                    lines.append(f"# {key}: {doc}")
                lines.append(f"{key} = {palettes[theme_name][group][key]}")
            lines.append("")
    return "\n".join(lines)
