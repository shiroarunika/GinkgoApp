"""Appearance settings tab mixin (Dark Theme switch + Advanced color editor sub-canvas)."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QMessageBox, QPushButton, QStackedWidget, QVBoxLayout, QWidget

from appearance import qfont, theme
from config import reader as configreader
from ui.pages.settings_widgets import (
    _switch_group, make_scroll_pane, page_title, restart_application,
    small_button, sync_switches,
)


class AppearanceTabMixin:
    def _build_appearance_page(self) -> QWidget:
        self._appearance_stack = QStackedWidget()

        # --- Layer 0: Appearance main view (1 switch Dark Theme + 1 Pill button Advanced) ---
        scroll0, root0 = make_scroll_pane()
        root0.addWidget(page_title("Appearance"))

        (self.sw_dark_theme,) = _switch_group(root0, ["Dark Theme"], spacing=2, vpad=6)
        self.sw_dark_theme.toggled.connect(self._toggle_dark_theme)

        self.btn_appearance_advanced = QPushButton("Advanced")
        self.btn_appearance_advanced.setFixedHeight(36)
        self.btn_appearance_advanced.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_appearance_advanced.setFont(qfont("SemiBold", 9.5))
        self.btn_appearance_advanced.setToolTip("Customize individual colors for Dark and White themes")
        self.btn_appearance_advanced.setStyleSheet(
            f"QPushButton {{"
            f" background-color: {theme.settings_button.background};"
            f" color: {theme.text.primary};"
            f" border: 1px solid {theme.border.default};"
            f" border-radius: 18px;"
            f" padding: 0 22px;"
            f"}}"
            f"QPushButton:hover {{ background-color: {theme.settings_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.settings_button.pressed}; }}"
        )
        self.btn_appearance_advanced.clicked.connect(self._open_appearance_advanced)
        root0.addSpacing(8)
        root0.addWidget(self.btn_appearance_advanced, alignment=Qt.AlignmentFlag.AlignLeft)
        root0.addStretch(1)

        # --- Layer 1: Advanced color editor canvas ---
        adv_page = QWidget()
        adv_page.setObjectName("appearanceAdvancedPage")
        adv_page.setStyleSheet("QWidget#appearanceAdvancedPage { background: transparent; }")
        adv_lay = QVBoxLayout(adv_page)
        adv_lay.setContentsMargins(28, 20, 28, 18)
        adv_lay.setSpacing(10)

        adv_head = QHBoxLayout()
        adv_head.setContentsMargins(0, 0, 0, 0)
        adv_head.setSpacing(10)
        self.btn_appearance_back = small_button("← Back")
        self.btn_appearance_back.clicked.connect(lambda: self._appearance_stack.setCurrentIndex(0))
        adv_head.addWidget(self.btn_appearance_back)
        adv_head.addWidget(page_title("Advanced"))
        adv_head.addStretch(1)
        adv_lay.addLayout(adv_head)

        self._theme_editor_container = adv_lay
        self.theme_editor = None

        self._appearance_stack.addWidget(scroll0)
        self._appearance_stack.addWidget(adv_page)
        self._appearance_stack.setCurrentIndex(0)
        return self._appearance_stack

    def _open_appearance_advanced(self):
        if getattr(self, "theme_editor", None) is None:
            from ui.pages.theme import ThemeUI
            self.theme_editor = ThemeUI(embedded=True)
            self._theme_editor_container.addWidget(self.theme_editor, stretch=1)
        self.theme_editor.ensure_populated()
        self._appearance_stack.setCurrentIndex(1)

    def _refresh_appearance_tab(self):
        if hasattr(self, "sw_dark_theme"):
            sync_switches([(self.sw_dark_theme, configreader.current_theme == "dark")])

    def _toggle_dark_theme(self, enabled: bool):
        mode = "dark" if enabled else "white"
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
            self._refresh_appearance_tab()
            return
        configreader.current_theme = mode
        label = "Dark" if enabled else "Light (White)"
        answer = QMessageBox.question(
            self,
            "Appearance",
            f"The theme is set to: {label}.\n\n"
            "The application must be restarted to apply it to the whole interface.\n\nRestart now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer == QMessageBox.StandardButton.Yes:
            restart_application()
