from PySide6.QtCore import (
    QEasingCurve, QParallelAnimationGroup, QPoint, QPropertyAnimation, QSize, Qt, QTimer,
)
from PySide6.QtWidgets import (
    QFileDialog, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QSlider, QStackedWidget, QVBoxLayout, QWidget,
)

from appearance import loader as theme_loader, qfont, theme
from config import reader as configreader
from utils import icons as icons
from ui.pages.settings_widgets import (
    AUDIO_BOX_HEIGHT, AUDIO_BOX_WIDTH, AUDIO_POPUP_MIN_WIDTH,
    _AudioCombo, _begin_section, _hint_label, _switch_group, make_scroll_pane, page_title,
    restart_application, small_button, sync_switches,
)


class AppearanceTabMixin:
    def _build_appearance_page(self) -> QWidget:
        self._appearance_stack = QStackedWidget()

        scroll0, root0 = make_scroll_pane()
        root0.addWidget(page_title("Appearance"))

        self.sw_dark_theme, self.sw_remove_animation = _switch_group(
            root0, ["Dark Theme", "Remove animation"], spacing=2, vpad=6
        )
        self.sw_dark_theme.toggled.connect(self._toggle_dark_theme)
        self.sw_remove_animation.toggled.connect(self._toggle_remove_animation)

        theme_row = QHBoxLayout()
        theme_row.setSpacing(8)

        combo_style = (
            f"QAbstractItemView {{ background-color: {theme.popup.background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.dialog.input_border}; selection-background-color: {theme.settings_button.pressed};"
            f" selection-color: {theme.text.primary}; outline: none; }}"
        )
        self.combo_theme_preset = _AudioCombo()
        self.combo_theme_preset.setFixedSize(AUDIO_BOX_WIDTH, AUDIO_BOX_HEIGHT)
        self.combo_theme_preset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.combo_theme_preset.view().setStyleSheet(combo_style)
        self.combo_theme_preset.view().setMinimumWidth(AUDIO_POPUP_MIN_WIDTH)
        self.combo_theme_preset.setToolTip("Select an installed theme preset")
        self.combo_theme_preset.currentIndexChanged.connect(self._on_theme_preset_changed)
        theme_row.addWidget(self.combo_theme_preset)

        self.btn_import_theme = small_button("Import")
        self.btn_import_theme.setFixedHeight(AUDIO_BOX_HEIGHT)
        self.btn_import_theme.setToolTip("Import a theme JSON file shared by someone else")
        self.btn_import_theme.clicked.connect(self._import_theme_json)
        theme_row.addWidget(self.btn_import_theme)

        self.btn_appearance_advanced = small_button("Advanced")
        self.btn_appearance_advanced.setFixedHeight(AUDIO_BOX_HEIGHT)
        self.btn_appearance_advanced.setToolTip("Customize individual colors for Dark and White themes")
        self.btn_appearance_advanced.clicked.connect(self._open_appearance_advanced)
        theme_row.addWidget(self.btn_appearance_advanced)
        theme_row.addStretch(1)

        root0.addSpacing(8)
        root0.addLayout(theme_row)
        self._refresh_theme_presets()

        sec_zoom = _begin_section(root0, "Zoom level")
        zoom_row = QGridLayout()
        zoom_row.setColumnStretch(0, 1)
        current_zoom = configreader.get_zoom_level()
        self.slider_zoom = QSlider(Qt.Orientation.Horizontal)
        self.slider_zoom.setRange(0, len(configreader.ZOOM_LEVELS) - 1)
        self.slider_zoom.setSingleStep(1)
        self.slider_zoom.setPageStep(1)
        self.slider_zoom.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.slider_zoom.setTickInterval(1)
        self._zoom_timer = QTimer(self)
        self._zoom_timer.setSingleShot(True)
        self._zoom_timer.setInterval(250)
        self._zoom_timer.timeout.connect(self._commit_zoom_level)
        self.slider_zoom.setValue(configreader.ZOOM_LEVELS.index(current_zoom))
        self.slider_zoom.valueChanged.connect(self._on_zoom_changed)
        self.slider_zoom.sliderReleased.connect(self._commit_zoom_level)

        self.lbl_zoom = QLabel(f"{current_zoom}%")
        self.lbl_zoom.setFont(qfont("SemiBold", 10))
        self.lbl_zoom.setFixedWidth(48)
        self.lbl_zoom.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        zoom_row.addWidget(self.slider_zoom, 0, 0)
        zoom_row.addWidget(self.lbl_zoom, 0, 1)
        sec_zoom.addLayout(zoom_row)
        sec_zoom.addWidget(_hint_label(
            "Scales the entire interface (50% to 150%). Restart Ginkgo App to apply changes."
        ))
        self.btn_zoom_restart = small_button("Restart now")
        self.btn_zoom_restart.clicked.connect(self._restart_for_zoom)
        self.btn_zoom_restart.setVisible(current_zoom != configreader.applied_zoom_level)
        sec_zoom.addWidget(self.btn_zoom_restart, alignment=Qt.AlignmentFlag.AlignLeft)

        root0.addStretch(1)

        adv_page = QWidget()
        adv_page.setObjectName("appearanceAdvancedPage")
        adv_page.setStyleSheet(
            f"QWidget#appearanceAdvancedPage {{ background-color: {theme.window.background}; }}"
        )
        adv_lay = QVBoxLayout(adv_page)
        adv_lay.setContentsMargins(28, 40, 28, 18)
        adv_lay.setSpacing(10)

        adv_head = QHBoxLayout()
        adv_head.setContentsMargins(0, 0, 0, 0)
        adv_head.setSpacing(10)
        self.btn_appearance_back = QPushButton()
        _back = icons.icon("exit_setting", 22, tint=theme.text.primary)
        if _back is not None:
            self.btn_appearance_back.setIcon(_back)
            self.btn_appearance_back.setIconSize(QSize(22, 22))
        else:
            self.btn_appearance_back.setText("←")
        self.btn_appearance_back.setFixedSize(34, 34)
        self.btn_appearance_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_appearance_back.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                color: {theme.text.primary}; font-size: 16pt; font-weight: bold;
                border-radius: 17px;
            }}
            QPushButton:hover {{ background-color: {theme.settings_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.settings_button.pressed}; }}
        """)
        self.btn_appearance_back.clicked.connect(self._close_appearance_advanced)
        adv_head.addWidget(self.btn_appearance_back)
        adv_head.addWidget(page_title("Advanced"))
        adv_head.addStretch(1)
        adv_lay.addLayout(adv_head)

        self._theme_editor_container = adv_lay
        self.theme_editor = None
        self._adv_anim = None
        self._appearance_main_page = scroll0
        self._appearance_adv_page = adv_page

        self._appearance_stack.addWidget(scroll0)
        self._appearance_stack.addWidget(adv_page)
        self._appearance_stack.setCurrentIndex(0)
        return self._appearance_stack

    def _stop_appearance_anim(self):
        anim = getattr(self, "_adv_anim", None)
        if anim is not None:
            self._adv_anim = None
            try:
                anim.stop()
                anim.deleteLater()
            except RuntimeError:
                pass

    def _open_appearance_advanced(self):
        if getattr(self, "theme_editor", None) is None:
            from ui.pages.theme import ThemeUI
            self.theme_editor = ThemeUI(embedded=True)
            self.theme_editor.theme_saved.connect(self._refresh_theme_presets)
            self._theme_editor_container.addWidget(self.theme_editor, stretch=1)
        self.theme_editor.reload_from_disk()
        self._animate_appearance_advanced(entering=True)

    def _close_appearance_advanced(self):
        self._animate_appearance_advanced(entering=False)

    def _animate_appearance_advanced(self, entering: bool):
        self._stop_appearance_anim()
        stack = self._appearance_stack
        main_page = self._appearance_main_page
        adv_page = self._appearance_adv_page
        target_idx = 1 if entering else 0

        if bool(getattr(configreader, "remove_animations", False)) or not stack.isVisible():
            adv_page.setGraphicsEffect(None)
            adv_page.move(0, 0)
            stack.setCurrentIndex(target_idx)
            return

        rect = stack.rect()
        offset = max(36, min(72, rect.width() // 8))
        main_page.setGeometry(rect)
        main_page.show()
        adv_page.setGeometry(rect)
        adv_page.show()
        adv_page.raise_()

        effect = QGraphicsOpacityEffect(adv_page)
        adv_page.setGraphicsEffect(effect)

        pos_anim = QPropertyAnimation(adv_page, b"pos", self)
        pos_anim.setDuration(100)
        op_anim = QPropertyAnimation(effect, b"opacity", self)
        op_anim.setDuration(100)

        if entering:
            # Slide left into place + fade in
            adv_page.move(offset, 0)
            effect.setOpacity(0.0)
            pos_anim.setStartValue(QPoint(offset, 0))
            pos_anim.setEndValue(QPoint(0, 0))
            pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            op_anim.setStartValue(0.0)
            op_anim.setEndValue(1.0)
            op_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        else:
            # Slide right out + fade out
            adv_page.move(0, 0)
            effect.setOpacity(1.0)
            pos_anim.setStartValue(QPoint(0, 0))
            pos_anim.setEndValue(QPoint(offset, 0))
            pos_anim.setEasingCurve(QEasingCurve.Type.InCubic)
            op_anim.setStartValue(1.0)
            op_anim.setEndValue(0.0)
            op_anim.setEasingCurve(QEasingCurve.Type.InCubic)

        group = QParallelAnimationGroup(self)
        group.addAnimation(pos_anim)
        group.addAnimation(op_anim)

        def _done():
            if self._adv_anim is group:
                self._adv_anim = None
            adv_page.setGraphicsEffect(None)
            adv_page.move(0, 0)
            stack.setCurrentIndex(target_idx)
            group.deleteLater()

        group.finished.connect(_done)
        self._adv_anim = group
        group.start()

    def _refresh_theme_presets(self):
        combo = getattr(self, "combo_theme_preset", None)
        if combo is None:
            return
        doc = theme_loader.load_theme_document()
        active_id = doc.get("active_preset") or theme_loader.DEFAULT_PRESET_ID
        presets = theme_loader.list_theme_presets()
        combo.blockSignals(True)
        combo.clear()
        selected_idx = -1
        for pid, label in presets:
            combo.addItem(label, pid)
            if pid == active_id:
                selected_idx = combo.count() - 1
        if selected_idx < 0:
            custom_label = doc.get("name") or "Custom"
            if custom_label in ("Default", theme_loader.DEFAULT_PRESET_NAME):
                custom_label = "Custom"
            combo.addItem(custom_label, theme_loader.CUSTOM_PRESET_ID)
            selected_idx = combo.count() - 1
        combo.setCurrentIndex(selected_idx)
        combo.blockSignals(False)

    def _on_theme_preset_changed(self, _index: int):
        combo = getattr(self, "combo_theme_preset", None)
        if combo is None:
            return
        preset_id = combo.currentData()
        if not preset_id or preset_id == theme_loader.CUSTOM_PRESET_ID:
            return
        current_active = theme_loader.load_theme_document().get("active_preset")
        if preset_id == current_active:
            return
        try:
            doc = theme_loader.apply_theme_preset(preset_id)
        except Exception as exc:
            QMessageBox.critical(self, "Theme", f"Failed to apply the selected theme:\n{exc}")
            self._refresh_theme_presets()
            return
        if getattr(self, "theme_editor", None) is not None:
            self.theme_editor.reload_from_disk()
        self._refresh_theme_presets()
        name = doc.get("name") or combo.currentText()
        answer = QMessageBox.question(
            self,
            "Theme",
            f"Theme \"{name}\" has been saved to theme.json.\n\n"
            "The application must be restarted to apply it to the whole interface.\n\nRestart now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer == QMessageBox.StandardButton.Yes:
            restart_application()

    def _import_theme_json(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import theme JSON", "", "Theme JSON (*.json);;All files (*.*)"
        )
        if not path:
            return
        try:
            _preset_id, display_name = theme_loader.import_theme_file(path)
        except Exception as exc:
            QMessageBox.warning(self, "Import theme", f"Could not import theme file:\n{exc}")
            return
        self._refresh_theme_presets()
        if getattr(self, "theme_editor", None) is not None:
            self.theme_editor.reload_from_disk()
        answer = QMessageBox.question(
            self,
            "Import theme",
            f"Theme \"{display_name}\" was imported and saved to theme.json.\n\n"
            "The application must be restarted to apply it to the whole interface.\n\nRestart now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer == QMessageBox.StandardButton.Yes:
            restart_application()

    def _refresh_appearance_tab(self):
        if hasattr(self, "sw_dark_theme"):
            switches = [(self.sw_dark_theme, configreader.current_theme == "dark")]
            if hasattr(self, "sw_remove_animation"):
                switches.append((self.sw_remove_animation, bool(configreader.remove_animations)))
            sync_switches(switches)
        self._refresh_theme_presets()
        if hasattr(self, "slider_zoom"):
            zoom = configreader.get_zoom_level()
            self.slider_zoom.blockSignals(True)
            self.slider_zoom.setValue(configreader.ZOOM_LEVELS.index(zoom))
            self.slider_zoom.blockSignals(False)
            self.lbl_zoom.setText(f"{zoom}%")
            self.btn_zoom_restart.setVisible(zoom != configreader.applied_zoom_level)

    def _on_zoom_changed(self, index: int):
        idx = max(0, min(len(configreader.ZOOM_LEVELS) - 1, int(index)))
        percent = configreader.ZOOM_LEVELS[idx]
        self.lbl_zoom.setText(f"{percent}%")
        self.btn_zoom_restart.setVisible(percent != configreader.applied_zoom_level)
        timer = getattr(self, "_zoom_timer", None)
        if timer is not None:
            timer.start()
        else:
            self._commit_zoom_level()

    def _commit_zoom_level(self):
        timer = getattr(self, "_zoom_timer", None)
        if timer is not None:
            timer.stop()
        idx = max(0, min(len(configreader.ZOOM_LEVELS) - 1, int(self.slider_zoom.value())))
        percent = configreader.ZOOM_LEVELS[idx]
        if percent == configreader.get_zoom_level():
            return
        try:
            self._run_config_setter("appearance", "zoom_level", lambda: configreader.set_zoom_level(percent))
        except Exception as e:
            saved = configreader.get_zoom_level()
            self.slider_zoom.blockSignals(True)
            self.slider_zoom.setValue(configreader.ZOOM_LEVELS.index(saved))
            self.slider_zoom.blockSignals(False)
            self.lbl_zoom.setText(f"{saved}%")
            self.btn_zoom_restart.setVisible(saved != configreader.applied_zoom_level)
            QMessageBox.critical(self, "Error", f"Failed to save the zoom level:\n{e}")
            return
        self.btn_zoom_restart.setVisible(percent != configreader.applied_zoom_level)

    def _restart_for_zoom(self):
        restart_application()

    def _toggle_remove_animation(self, enabled: bool):
        enabled = bool(enabled)
        if enabled == bool(configreader.remove_animations):
            return
        try:
            self._run_config_setter(
                "appearance",
                "remove_animations",
                lambda: configreader.set_remove_animations(enabled),
            )
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the animation setting:\n{e}")
            self._refresh_appearance_tab()
            return
        if enabled and hasattr(self, "sw_remove_animation"):
            self.sw_remove_animation.setChecked(True)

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
