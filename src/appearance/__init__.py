"""Application theme, split by responsibility:

    schema.py  - ALL colors, grouped by function (window, text, button, composer, scrollbar, ...)
                 with their dark/white defaults and the equivalent old config names
    loader.py  - reads config.conf ([dark.<group>] / [white.<group>]), migrates an old config, builds the config text
    theme.py   - the `theme` object:  theme.<group>.<key>  (e.g. theme.settings_button.hover)
    styles.py  - shared QSS (scrollbar, page components)
    fonts.py / paths.py - Roboto font and resource_path

config.conf is the source of colors; the defaults in schema.py are only a fallback when a key is missing."""
from appearance import styles as _styles
from appearance.fonts import FONT_NAME, load_app_fonts, qfont  # noqa: F401
from appearance.paths import resource_path  # noqa: F401
from appearance.styles import qcolor_text  # noqa: F401
from appearance.theme import theme  # noqa: F401


def scrollbar_stylesheet() -> str:
    return _styles.scrollbar(theme)
