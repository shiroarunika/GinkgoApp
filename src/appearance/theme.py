"""The single `theme` object. Used by function name:  theme.<group>.<key>

    theme.window.background      theme.text.primary         theme.settings_button.hover
    theme.composer.send_background   theme.scrollbar.handle   theme.bubble.mine ...

Full list of groups and keys: see schema.py (and the [dark.<group>] sections in config.conf)."""
import os
import shutil
from types import SimpleNamespace

from config import reader as configreader

from . import loader
from .schema import SCHEMA
from data import userdata as userdata


def _ensure_new_config_format():
    """An old config (topframe/global/main_windowed/... sections) is converted ONCE to the new format;
    the old copy is saved as <config>.before-theme-migration."""
    cfg = configreader.config
    if loader.has_new_sections(cfg):
        if loader.upgrade_palette_v2(cfg):
            try:
                configreader.save_config()
            except OSError as e:
                userdata.log(f"[WARN] Failed to save the upgraded theme config: {e}")
        return
    backup = configreader.file + ".before-theme-migration"
    try:
        if os.path.exists(configreader.file) and not os.path.exists(backup):
            shutil.copy2(configreader.file, backup)
    except OSError as _exc:
        userdata.log_ignored("_ensure_new_config_format", _exc)
    if loader.migrate_config(cfg):
        try:
            configreader.save_config()
        except OSError as e:
            userdata.log(f"[WARN] Failed to save the migrated theme config: {e}")


class Theme:
    def __init__(self):
        _ensure_new_config_format()
        self.name = getattr(configreader, "current_theme", "dark")
        palette = loader.read_palette(configreader.config, self.name)
        for group in SCHEMA:
            setattr(self, group, SimpleNamespace(**palette[group]))

    def bubble_colors(self, is_me: bool):
        """(bubble background, bubble text color)."""
        return (self.bubble.mine if is_me else self.bubble.theirs), self.bubble.text

    def stylesheet_for(self, component: str) -> str:
        from . import styles
        return styles.component(self, component)


theme = Theme()
