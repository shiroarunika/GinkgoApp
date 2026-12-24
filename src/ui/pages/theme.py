"""Theme page: switch the active theme (dark / white) and freely edit any color.
All changes are written straight to config.conf ([dark.<group>] / [white.<group>]); the new colors
are used across the whole interface after the app is restarted."""
import re

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QButtonGroup, QColorDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from config import reader as configreader
from utils import icons as icons
from appearance import loader
from appearance.schema import SCHEMA
from ui.chat.widgets import clear_scrollbar_background
from ui.pages.settings_widgets import _centered_page_box, _divider, _hint_label, _section_title, restart_application
from appearance import qfont, scrollbar_stylesheet, theme

_RGBA = re.compile(r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*(?:,\s*(\d{1,3}(?:\.\d+)?%?)\s*)?\)$", re.I)


def parse_color(text: str):
    """QColor from '#rrggbb', a color name, or rgb()/rgba() (alpha 0-255, 0.0-1.0, or %). None if invalid."""
    text = (text or "").strip()
    if not text:
        return None
    m = _RGBA.match(text)
    if m:
        r, g, b = (int(m.group(i)) for i in (1, 2, 3))
        if max(r, g, b) > 255:
            return None
        a = 255
        if m.group(4):
            raw = m.group(4)
            if raw.endswith("%"):
                a = round(float(raw[:-1]) * 2.55)
            elif "." in raw:
                fv = float(raw)
                a = round(fv * 255) if 0.0 <= fv <= 1.0 else int(round(fv))
            else:
                a = int(raw)
            if not 0 <= a <= 255:
                return None
        return QColor(r, g, b, a)
    if QColor.isValidColorName(text):
        return QColor(text)
    return None


def format_color(c: QColor) -> str:
    """Write back in the config.conf format: #rrggbb, or rgba(r, g, b, a) if transparent."""
    if c.alpha() == 255:
        return c.name()
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {c.alpha()})"


class _ColorRow(QWidget):
    changed = Signal(str, str, str)      # group, key, new text

    def __init__(self, group: str, key: str, doc: str, value: str, default: str, parent=None):
        super().__init__(parent)
        self.group, self.key, self.default = group, key, default
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 2, 0, 2)
        row.setSpacing(8)

        labels = QVBoxLayout()
        labels.setSpacing(0)
        name = QLabel(key)
        name.setFont(qfont("SemiBold", 9))
        labels.addWidget(name)
        if doc:
            d = QLabel(doc)
            d.setFont(qfont("Regular", 8))
            d.setStyleSheet(f"color: {theme.text.secondary};")
            d.setWordWrap(True)
            labels.addWidget(d)
        row.addLayout(labels, stretch=1)

        self.swatch = QPushButton()
        self.swatch.setFixedSize(34, 24)
        self.swatch.setCursor(Qt.CursorShape.PointingHandCursor)
        self.swatch.setToolTip("Pick a color")
        self.swatch.clicked.connect(self._pick)
        row.addWidget(self.swatch)

        self.edit = QLineEdit(value)
        self.edit.setFixedWidth(170)
        self.edit.setToolTip("#rrggbb  or  rgba(r, g, b, alpha 0-255)")
        self.edit.textEdited.connect(self._typed)
        row.addWidget(self.edit)
        self._refresh_swatch()

    def text(self) -> str:
        return self.edit.text().strip()

    def is_valid(self) -> bool:
        return parse_color(self.text()) is not None

    def set_text(self, value: str):
        self.edit.setText(value)
        self._refresh_swatch()
        self.changed.emit(self.group, self.key, value)

    def _refresh_swatch(self):
        c = parse_color(self.text())
        if c is None:
            self.swatch.setStyleSheet(f"QPushButton {{ background: transparent; border: 1px dashed #ff4444;"
                                      f" border-radius: 4px; }}")
            self.edit.setStyleSheet("QLineEdit { border: 1px solid #ff4444; }")
        else:
            self.swatch.setStyleSheet(f"QPushButton {{ background-color: {self.text()};"
                                      f" border: 1px solid {theme.border.default}; border-radius: 4px; }}")
            self.edit.setStyleSheet("")

    def _typed(self, text: str):
        self._refresh_swatch()
        self.changed.emit(self.group, self.key, text.strip())

    def _pick(self):
        initial = parse_color(self.text()) or QColor("#808080")
        chosen = QColorDialog.getColor(initial, self, f"{self.group}.{self.key}",
                                       QColorDialog.ColorDialogOption.ShowAlphaChannel)
        if chosen.isValid():
            self.set_text(format_color(chosen))


class ThemeUI(QWidget):
    """Theme page / embedded Advanced color editor."""

    def __init__(self, parent=None, embedded: bool = False):
        super().__init__(parent)
        self._embedded = bool(embedded)
        self.setStyleSheet(theme.stylesheet_for("settings_page"))
        self._edit_mode = configreader.current_theme if configreader.current_theme in ("dark", "white") else "dark"
        self._pending = {"dark": {}, "white": {}}      # {mode: {(group, key): text}} not saved yet
        self._rows = {}
        self._populated = False
        self._build()

    # ------------------------------------------------------------------
    def _build(self):
        if self._embedded:
            root = QVBoxLayout(self)
            root.setContentsMargins(0, 0, 0, 0)
            root.setSpacing(8)
        else:
            root = _centered_page_box(self)
            root.setContentsMargins(20, 14, 20, 14)
            root.setSpacing(8)

            head = QHBoxLayout()
            self.btn_back = QPushButton()
            back_icon = icons.icon("exit_setting", 22, tint=theme.text.primary)
            if back_icon is not None:
                self.btn_back.setIcon(back_icon)
                self.btn_back.setIconSize(QSize(22, 22))
            else:
                self.btn_back.setText("←")
            self.btn_back.setFixedSize(32, 32)
            self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_back.setStyleSheet(
                f"QPushButton {{ background: transparent; border: none; color: {theme.text.primary};"
                f" font-size: 16pt; font-weight: bold; }}"
                f"QPushButton:hover {{ background-color: {theme.settings_button.pressed}; border-radius: 16px; }}")
            head.addWidget(self.btn_back)
            title = QLabel("Theme")
            title.setFont(qfont("Bold", 14))
            head.addWidget(title)
            head.addStretch(1)
            root.addLayout(head)
            root.addWidget(_divider())

            # --- Active theme ---
            root.addWidget(_section_title("Active theme"))
            row = QHBoxLayout()
            self._active_group = QButtonGroup(self)
            self._active_buttons = {}
            for mode in ("dark", "white"):
                b = QPushButton(mode.capitalize())
                b.setCheckable(True)
                b.setChecked(configreader.current_theme == mode)
                self._active_group.addButton(b)
                self._active_buttons[mode] = b
                b.clicked.connect(lambda checked=False, m=mode: self._set_active(m))
                row.addWidget(b)
            row.addStretch(1)
            root.addLayout(row)

        # --- Palette being edited ---
        root.addWidget(_section_title("Edit colors of"))
        row = QHBoxLayout()
        self._edit_group = QButtonGroup(self)
        self._edit_buttons = {}
        for mode in ("dark", "white"):
            b = QPushButton(mode.capitalize())
            b.setCheckable(True)
            b.setChecked(mode == self._edit_mode)
            self._edit_group.addButton(b)
            self._edit_buttons[mode] = b
            b.clicked.connect(lambda checked=False, m=mode: self._switch_edit(m))
            row.addWidget(b)
        row.addStretch(1)
        self.btn_reset = QPushButton("Reset to defaults")
        self.btn_reset.clicked.connect(self._reset_defaults)
        row.addWidget(self.btn_reset)
        self.btn_save = QPushButton("Save")
        self.btn_save.clicked.connect(self._save)
        row.addWidget(self.btn_save)
        root.addLayout(row)
        root.addWidget(_hint_label("Changes are written to config.conf. Restart the app to apply them everywhere."))

        # --- Color list ---
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }" + scrollbar_stylesheet())
        self._scroll.viewport().setStyleSheet("background: transparent;")
        clear_scrollbar_background(self._scroll)
        root.addWidget(self._scroll, stretch=1)

    def ensure_populated(self):
        if not self._populated:
            self._populated = True
            self._populate()

    def showEvent(self, event):
        super().showEvent(event)
        self.ensure_populated()

    def _populate(self):
        mode = self._edit_mode
        current = loader.read_palette(configreader.config, mode)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 4, 8, 4)
        lay.setSpacing(0)
        self._rows = {}
        for group, (gtitle, entries) in SCHEMA.items():
            head = QLabel(f"{gtitle}   [{mode}.{group}]")
            head.setFont(qfont("SemiBold", 10))
            head.setContentsMargins(0, 12, 0, 4)
            lay.addWidget(head)
            for key, dark, white, _legacy, doc in entries:
                value = self._pending[mode].get((group, key), current[group][key])
                default = white if mode == "white" else dark
                r = _ColorRow(group, key, doc, value, default)
                r.changed.connect(self._on_changed)
                lay.addWidget(r)
                self._rows[(group, key)] = r
        lay.addStretch(1)
        self._scroll.setWidget(body)

    # ------------------------------------------------------------------
    def _on_changed(self, group: str, key: str, text: str):
        self._pending[self._edit_mode][(group, key)] = text

    def _switch_edit(self, mode: str):
        if mode == self._edit_mode:
            return
        self._edit_mode = mode
        self._populate()

    def _reset_defaults(self):
        mode = self._edit_mode
        if QMessageBox.question(self, "Reset colors",
                                f"Reset all {mode} colors to the built-in defaults?\n"
                                "(Nothing is written until you press Save.)") != QMessageBox.StandardButton.Yes:
            return
        for r in self._rows.values():
            r.set_text(r.default)

    def _save(self):
        bad = [f"{self._edit_mode}.{g}.{k}" for (g, k), r in self._rows.items() if not r.is_valid()]
        for mode, edits in self._pending.items():
            for (group, key), text in edits.items():
                if parse_color(text) is None:
                    label = f"{mode}.{group}.{key}"
                    if label not in bad:
                        bad.append(label)
        if bad:
            QMessageBox.warning(self, "Invalid color",
                                "These values are not valid colors, so nothing was saved:\n\n"
                                + "\n".join(bad[:15]) + ("\n..." if len(bad) > 15 else ""))
            return
        cfg = configreader.config
        with configreader._config_lock:
            prev_sections = set(cfg.sections())
            prev_values = []
            for mode, edits in self._pending.items():
                for (group, key), text in edits.items():
                    sec = loader.section_name(mode, group)
                    old_val = cfg.get(sec, key, fallback=None)
                    prev_values.append((sec, key, old_val))
                    if not cfg.has_section(sec):
                        cfg.add_section(sec)
                    parsed = parse_color(text)
                    cfg.set(sec, key, format_color(parsed) if parsed is not None else text)
        try:
            configreader.save_config()
        except Exception as e:
            with configreader._config_lock:
                for sec, key, old_val in reversed(prev_values):
                    if old_val is not None:
                        cfg.set(sec, key, old_val)
                    elif cfg.has_section(sec):
                        cfg.remove_option(sec, key)
                for sec in list(cfg.sections()):
                    if sec not in prev_sections and not cfg.options(sec):
                        cfg.remove_section(sec)
            QMessageBox.critical(self, "Error", f"Failed to save config.conf:\n{e}")
            return
        had_changes = any(self._pending.values())
        self._pending = {"dark": {}, "white": {}}
        if had_changes and self._ask_restart("The colors were saved to config.conf."):
            restart_application()

    def _set_active(self, mode: str):
        if mode == configreader.current_theme:
            return
        cfg = configreader.config
        with configreader._config_lock:
            had_section = cfg.has_section("theme")
            prev = cfg.get("theme", "current_theme", fallback=None)
            if not had_section:
                cfg.add_section("theme")
            cfg.set("theme", "current_theme", mode)
        try:
            configreader.save_config()
        except Exception as e:
            with configreader._config_lock:
                if prev is not None:
                    cfg.set("theme", "current_theme", prev)
                elif had_section:
                    cfg.remove_option("theme", "current_theme")
                else:
                    cfg.remove_section("theme")
            QMessageBox.critical(self, "Error", f"Failed to save the theme:\n{e}")
            btn = self._active_buttons.get(configreader.current_theme)
            if btn is not None:
                btn.setChecked(True)
            return
        configreader.current_theme = mode
        if self._ask_restart(f"The theme is set to: {mode.capitalize()}."):
            restart_application()

    def _ask_restart(self, first_line: str) -> bool:
        answer = QMessageBox.question(
            self, "Theme",
            first_line + "\n\nThe application must be restarted to apply it to the whole interface.\n\nRestart now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes)
        return answer == QMessageBox.StandardButton.Yes
