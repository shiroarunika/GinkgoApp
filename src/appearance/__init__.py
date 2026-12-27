from appearance import styles as _styles
from appearance.fonts import FONT_NAME, load_app_fonts, qfont  # noqa: F401
from appearance.paths import resource_path  # noqa: F401
from appearance.styles import qcolor_text  # noqa: F401
from appearance.theme import theme  # noqa: F401


def scrollbar_stylesheet() -> str:
    return _styles.scrollbar(theme)
