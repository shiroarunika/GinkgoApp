"""Roboto font (loaded through QFontDatabase).

All .ttf/.otf files in the fonts/ folder are loaded (file names are free: Bold.ttf, Roboto-Bold.ttf, etc.).
After loading, each face is recorded as (family, style, weight, italic) straight from what
Qt registered. qfont() chooses by WEIGHT instead of guessing the family name: static Roboto files
use different names (e.g. "Roboto" + style "Bold", but "Roboto Medium" + style "Regular"),
so a guess like "Roboto Bold" silently fails and falls back to the system font.

A summary of the load result (failed files, registered families, missing weights) is written to the app log,
because a build without a console does not show print().
"""
import os

from PySide6.QtGui import QFont, QFontDatabase

from .paths import resource_path

FONT_NAME = "Roboto"
FONT_EXTENSIONS = (".ttf", ".otf")

# Weight names used by the code -> numeric Qt weight.
WEIGHTS = {
    "Thin": 100, "ExtraLight": 200, "Light": 300, "Regular": 400, "Medium": 500,
    "SemiBold": 600, "Bold": 700, "ExtraBold": 800, "Black": 900,
}

_fonts_loaded = False
_faces = []        # [(family, style, weight, italic)]
_choice_cache = {}


def _log(msg: str):
    try:
        from data import userdata as userdata
        userdata.log(msg)
    except Exception:
        print(msg)


def _register_faces(font_id: int, found: set):
    for family in QFontDatabase.applicationFontFamilies(font_id):
        for style in QFontDatabase.styles(family):
            try:
                face = (family, style, int(QFontDatabase.weight(family, style)),
                        bool(QFontDatabase.isItalic(family, style)) if hasattr(QFontDatabase, "isItalic")
                        else bool(QFontDatabase.italic(family, style)))
            except Exception as _exc:
                userdata.log_ignored("_register_faces", _exc)
                continue
            if face not in found:
                found.add(face)
                _faces.append(face)


def load_app_fonts(app=None) -> None:
    """Load all fonts in the fonts/ folder into QFontDatabase. Call ONCE at app start
    (after QApplication is created), before any widget is created. Never crashes: if the fonts
    are missing, Qt uses the system font."""
    global _fonts_loaded
    if _fonts_loaded:
        return
    _fonts_loaded = True

    fonts_dir = resource_path("assets/fonts")
    if not os.path.isdir(fonts_dir):
        _log(f"[WARN] Font folder not found: {fonts_dir}. Using the system font. "
             "(PyInstaller build: add --add-data \"fonts;fonts\".)")
        return

    files = sorted(n for n in os.listdir(fonts_dir) if n.lower().endswith(FONT_EXTENSIONS))
    failed, found = [], set()
    for name in files:
        font_id = QFontDatabase.addApplicationFont(os.path.join(fonts_dir, name))
        if font_id == -1:
            failed.append(name)
        else:
            _register_faces(font_id, found)

    families = sorted({f[0] for f in _faces})
    _log(f"[INFO] Fonts: {len(files) - len(failed)}/{len(files)} files loaded from {fonts_dir}; "
         f"registered families: {families}")
    if failed:
        _log(f"[WARN] Font files FAILED to load (corrupt or unsupported format): {failed}")
    if not files:
        _log(f"[WARN] Font folder is empty: {fonts_dir}")

    missing = [name for name, w in WEIGHTS.items() if not any(f[2] == w and not f[3] for f in _faces)]
    if missing and files:
        _log(f"[WARN] Weights not available (nearest weight is used): {missing}")


def _choose_face(weight: int, italic: bool):
    """The registered face that fits best: same italic first, then nearest weight."""
    key = (weight, italic)
    if key in _choice_cache:
        return _choice_cache[key]
    best = None
    if _faces:
        best = min(_faces, key=lambda f: (f[3] != italic, abs(f[2] - weight)))
    _choice_cache[key] = best
    return best


def qfont(weight_suffix: str = "Regular", size: int = 10, italic: bool = False) -> QFont:
    """Roboto QFont for weight `weight_suffix` ("Regular", "Bold", "SemiBold", "Light", etc.).
    An "Italic" suffix on the name ("BoldItalic", "Italic") automatically means italic."""
    name = weight_suffix
    if name.endswith("Italic"):
        italic = True
        name = name[:-len("Italic")] or "Regular"
    weight = WEIGHTS.get(name, 400)

    face = _choose_face(weight, italic)
    if face is not None:
        family, style = face[0], face[1]
        try:
            f = QFontDatabase.font(family, style, size)
            f.setItalic(italic)
            return f
        except Exception as _exc:
            userdata.log_ignored("qfont", _exc)
    # Custom fonts not loaded: ask for Roboto by weight; Qt picks the nearest system font.
    f = QFont(FONT_NAME, size)
    try:
        f.setWeight(QFont.Weight(weight))
    except Exception:
        f.setBold(weight >= 600)
    f.setItalic(italic)
    return f
