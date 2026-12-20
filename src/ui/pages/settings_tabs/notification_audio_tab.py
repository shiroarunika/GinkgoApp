"""Notification and Audio settings tab mixins."""
import os

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QGridLayout, QLabel, QMessageBox, QSlider, QVBoxLayout, QWidget,
)

from appearance import qfont, theme
from config import reader as configreader
from data import userdata as userdata
from ui.pages.settings_widgets import (
    AUDIO_BOX_HEIGHT, AUDIO_BOX_WIDTH, AUDIO_POPUP_MIN_WIDTH, SOUND_ROLE_CUSTOM,
    _AudioCombo, _SoundCombo, _begin_section, _hint_label, _switch_group,
    make_scroll_pane, page_title, small_button, sync_switches,
)
from utils import notif_helper, notif_sound


class NotificationAudioTabMixin:
    def _build_notification_page(self) -> QWidget:
        scroll, root = make_scroll_pane()
        root.addWidget(page_title("Notification"))

        (self.sw_notif_sound, self.sw_call_ringtone, self.sw_notif, self.sw_show_context) = _switch_group(
            root,
            [
                "Notification sound",
                "Call ringtone",
                "Show Windows notification",
                "Show context on notification",
            ],
            spacing=2,
            vpad=6,
        )
        self.sw_notif_sound.toggled.connect(self._set_notification_sound)
        self.sw_call_ringtone.toggled.connect(self._set_call_ringtone)
        self.sw_notif.toggled.connect(self._toggle_notification)
        self.sw_show_context.toggled.connect(self._set_show_context)
        self.sw_notif_sound.setToolTip(
            "Play a sound with every new message notification. Turning this off silences message notifications."
        )
        self.sw_call_ringtone.setToolTip("Play a looping ringtone when an incoming call arrives.")

        sec_sound = _begin_section(root, "Sound")
        self._build_notification_sound_row(sec_sound)

        root.addStretch(1)
        return scroll

    def _build_audio_page(self) -> QWidget:
        scroll, root = make_scroll_pane()
        root.addWidget(page_title("Audio"))

        audio_ok = self._build_audio_sections(root, add_divider=False)

        sec_vol = _begin_section(root, "Microphone volume")
        self._mic_vol_timer = QTimer(self)
        self._mic_vol_timer.setSingleShot(True)
        self._mic_vol_timer.setInterval(250)
        self._mic_vol_timer.timeout.connect(self._commit_mic_volume)
        self.slider_mic_vol, self.lbl_mic_vol = self._make_volume_row(
            sec_vol,
            configreader.get_mic_volume(),
            self._on_mic_volume_changed,
            "Adjusts microphone input gain for voice calls and voice messages.",
            on_released=self._commit_mic_volume,
        )

        sec_spk = _begin_section(root, "Speaker volume")
        self._spk_vol_timer = QTimer(self)
        self._spk_vol_timer.setSingleShot(True)
        self._spk_vol_timer.setInterval(250)
        self._spk_vol_timer.timeout.connect(self._commit_speaker_volume)
        self.slider_speaker_vol, self.lbl_speaker_vol = self._make_volume_row(
            sec_spk,
            configreader.get_speaker_volume(),
            self._on_speaker_volume_changed,
            "Adjusts speaker output volume for voice calls and voice messages",
            on_released=self._commit_speaker_volume,
        )
        if not audio_ok:
            self.slider_mic_vol.setEnabled(False)
            self.slider_speaker_vol.setEnabled(False)

        root.addStretch(1)
        return scroll

    @staticmethod
    def _make_volume_row(section: QVBoxLayout, initial: int, on_changed, hint: str, on_released=None):
        row = QGridLayout()
        row.setColumnStretch(0, 1)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(0, 200)
        slider.setSingleStep(5)
        slider.setPageStep(10)
        slider.setValue(initial)
        slider.valueChanged.connect(on_changed)
        if on_released is not None:
            slider.sliderReleased.connect(on_released)

        lbl = QLabel(f"{initial}%")
        lbl.setFont(qfont("SemiBold", 10))
        lbl.setFixedWidth(48)
        lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(slider, 0, 0)
        row.addWidget(lbl, 0, 1)
        section.addLayout(row)
        section.addWidget(_hint_label(hint))
        return slider, lbl

    def _refresh_notification_tab(self):
        sync_switches([
            (self.sw_notif_sound, configreader.get_notification_sound_enabled()),
            (self.sw_call_ringtone, configreader.get_call_ringtone_enabled()),
            (self.sw_notif, configreader.get_notification_enabled()),
            (self.sw_show_context, configreader.get_show_notification_context()),
        ])
        self._refresh_sound_combo("message")
        self._refresh_sound_combo("ringtone")

    def _refresh_audio_tab(self):
        for slider, lbl, val in (
            (self.slider_mic_vol, self.lbl_mic_vol, configreader.get_mic_volume()),
            (self.slider_speaker_vol, self.lbl_speaker_vol, configreader.get_speaker_volume()),
        ):
            slider.blockSignals(True)
            slider.setValue(val)
            slider.blockSignals(False)
            lbl.setText(f"{val}%")
        for kind in getattr(self, "_audio_rows", {}):
            self._refresh_audio_row(kind)

    # ------------------------------------------------------------------
    # Notification handlers
    def _toggle_notification(self, enabled: bool):
        try:
            self._run_config_setter("notification", "windows_notification_enabled",
                                    lambda: configreader.set_notification_enabled(enabled))
            configreader.notification_enabled = enabled
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the notification settings:\n{e}")

    def _set_show_context(self, enabled: bool):
        self._save_flag("notification", "show_context", enabled)

    def _set_notification_sound(self, enabled: bool):
        try:
            self._run_config_setter("notification", "sound_enabled",
                                    lambda: configreader.set_notification_sound_enabled(enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the notification sound setting:\n{e}")

    def _set_call_ringtone(self, enabled: bool):
        try:
            self._run_config_setter("notification", "call_ringtone_enabled",
                                    lambda: configreader.set_call_ringtone_enabled(enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the call ringtone setting:\n{e}")

    def _sound_backend(self, kind: str):
        if kind == "ringtone":
            return (
                self._ringtone_player,
                configreader.get_call_ringtone_choice,
                configreader.set_call_ringtone_choice,
            )
        return (
            self._sound_player,
            configreader.get_notification_sound_choice,
            configreader.set_notification_sound_choice,
        )

    def _build_notification_sound_row(self, section: QVBoxLayout):
        try:
            from ui import sound_player
            self._sound_module = sound_player
            self._sound_player = sound_player.ensure_player()
            self._ringtone_player = sound_player.ensure_ringtone_player()
        except Exception as e:
            userdata.log(f"[WARN] The custom notification sound player is unavailable: {e}")
            self._sound_module = None
            self._sound_player = None
            self._ringtone_player = None

        self._sound_combos = {}
        self._sound_import_btns = {}
        combo_style = (
            f"QAbstractItemView {{ background-color: {theme.popup.background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.dialog.input_border}; selection-background-color: {theme.settings_button.pressed};"
            f" selection-color: {theme.text.primary}; outline: none; }}"
        )

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(2, 1)

        rows = (
            ("message", "Message:", "New"),
            ("ringtone", "Call ringtone:", "New"),
        )
        for r_idx, (kind, label_text, btn_text) in enumerate(rows):
            lbl = QLabel(label_text)
            lbl.setFont(qfont("Regular", 9))
            combo = _SoundCombo()
            combo.setFixedSize(AUDIO_BOX_WIDTH, AUDIO_BOX_HEIGHT)
            combo.setCursor(Qt.CursorShape.PointingHandCursor)
            combo.view().setStyleSheet(combo_style)
            combo.view().setMinimumWidth(AUDIO_POPUP_MIN_WIDTH)
            combo.activated.connect(lambda _i, k=kind: self._on_sound_chosen(k))
            combo.delete_requested.connect(lambda name, k=kind: self._on_sound_delete(k, name))

            btn = small_button(btn_text)
            btn.setFixedHeight(AUDIO_BOX_HEIGHT)
            btn.clicked.connect(lambda _c=False, k=kind: self._import_sound(k))
            row_player = self._ringtone_player if kind == "ringtone" else self._sound_player
            if row_player is None:
                btn.setEnabled(False)
                btn.setToolTip("Audio is not available in this build.")

            grid.addWidget(lbl, r_idx, 0)
            grid.addWidget(combo, r_idx, 1)
            grid.addWidget(btn, r_idx, 2, alignment=Qt.AlignmentFlag.AlignLeft)
            self._sound_combos[kind] = combo
            self._sound_import_btns[kind] = btn

        self.combo_sound = self._sound_combos["message"]
        self.btn_import_sound = self._sound_import_btns["message"]
        section.addLayout(grid)

        section.addWidget(_hint_label(
            "Imported sounds are stored separately in notification_sounds (Message, max 5 s) and "
            "call_ringtone (Call ringtone). Click the \u2715 next to an imported sound to delete it."
        ))
        self._refresh_sound_combo("message")
        self._refresh_sound_combo("ringtone")

    def _refresh_sound_combo(self, kind: str = "message"):
        combo = self._sound_combos[kind]
        _player, get_choice, _set_choice = self._sound_backend(kind)
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("Windows default", notif_sound.WINDOWS_DEFAULT)
        for name in notif_sound.list_sounds(kind):
            combo.addItem(name, name)
            combo.setItemData(combo.count() - 1, True, SOUND_ROLE_CUSTOM)
        index = combo.findData(get_choice())
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)
        combo.setToolTip(combo.currentText())
        combo.update()

    def _preview_current_sound(self, kind: str = "message"):
        player, _get_choice, _set_choice = self._sound_backend(kind)
        path = notif_sound.current_sound(kind)
        if player is not None:
            player.preload(path)
        if path is None:
            if player is not None:
                player.stop()
            notif_helper.play_windows_default_sound()
        elif player is not None:
            player.preview(path)

    def _on_sound_chosen(self, kind: str = "message"):
        combo = self._sound_combos[kind]
        _player, _get_choice, set_choice = self._sound_backend(kind)
        name = combo.currentData() or notif_sound.WINDOWS_DEFAULT
        try:
            set_choice(name)
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the sound setting:\n{e}")
            self._refresh_sound_combo(kind)
            return
        combo.setToolTip(combo.currentText())
        self._preview_current_sound(kind)

    def _set_sound_controls_enabled(self, enabled: bool):
        for combo in getattr(self, "_sound_combos", {}).values():
            combo.setEnabled(enabled)
        for kind, btn in getattr(self, "_sound_import_btns", {}).items():
            row_player = self._ringtone_player if kind == "ringtone" else self._sound_player
            btn.setEnabled(enabled and row_player is not None)

    def _on_sound_delete(self, kind: str, name: str):
        if getattr(self, "_sound_op_busy", False):
            return
        self._sound_op_busy = True
        self._set_sound_controls_enabled(False)
        try:
            player, _get_choice, _set_choice = self._sound_backend(kind)
            if player is not None:
                player.stop()
                player.preload(None)
            try:
                notif_sound.delete_sound(name, kind=kind)
            except OSError as e:
                userdata.log_exception("Deleting a notification sound failed", e)
                QMessageBox.critical(self, "Notification sound", f"The sound could not be deleted:\n{e}")
            if player is not None:
                player.preload_current()
            self._refresh_sound_combo(kind)
        finally:
            self._sound_op_busy = False
            self._set_sound_controls_enabled(True)

    def _import_sound(self, kind: str = "message"):
        if getattr(self, "_sound_op_busy", False):
            return
        self._sound_op_busy = True
        self._set_sound_controls_enabled(False)
        try:
            start = os.path.join(os.path.expanduser("~"), "Music")
            if not os.path.isdir(start):
                start = os.path.expanduser("~")
            dialog_title = "Import call ringtone" if kind == "ringtone" else "Import notification sound"
            path, _ = QFileDialog.getOpenFileName(
                self, dialog_title, start, notif_sound.file_dialog_filter()
            )
            if not path:
                return
            problem = notif_sound.check_source(path, kind=kind)
            duration = 0
            if problem is None and self._sound_module is not None:
                QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                try:
                    duration = self._sound_module.probe_duration_ms(path)
                finally:
                    QApplication.restoreOverrideCursor()
                problem = notif_sound.check_duration(duration, kind=kind)
            if problem:
                QMessageBox.warning(self, dialog_title, problem)
                return
            _player, _get_choice, set_choice = self._sound_backend(kind)
            try:
                name = notif_sound.import_sound(path, kind=kind)
                set_choice(name)
            except (ValueError, OSError) as e:
                userdata.log_exception("Importing a sound failed", e)
                QMessageBox.critical(self, dialog_title, f"The sound could not be imported:\n{e}")
                self._refresh_sound_combo(kind)
                return
            except Exception as e:
                QMessageBox.critical(self, "Error", f"The sound was imported, but the choice could not be saved:\n{e}")
                self._refresh_sound_combo(kind)
                return
            self._refresh_sound_combo(kind)
            self._preview_current_sound(kind)
            if notif_sound.will_be_trimmed(duration, kind=kind):
                QMessageBox.information(
                    self, dialog_title,
                    f"This sound is {duration / 1000:.1f} seconds long. Only the first "
                    f"{notif_sound.MAX_PLAY_MS // 1000} seconds will be played."
                )
        finally:
            self._sound_op_busy = False
            self._set_sound_controls_enabled(True)

    # ------------------------------------------------------------------
    # Audio handlers
    def _build_audio_sections(self, root: QVBoxLayout, add_divider: bool = True) -> bool:
        self._audio_rows = {}
        try:
            from ui.chat import voice
        except ImportError:
            sec_audio = _begin_section(root, "Audio devices", add_divider=add_divider)
            sec_audio.addWidget(_hint_label("Audio is not available in this build, so voice messages are disabled."))
            return False
        sec_audio = _begin_section(root, "Audio devices", add_divider=add_divider)
        audio_grid = QGridLayout()
        audio_grid.setHorizontalSpacing(12)
        audio_grid.setVerticalSpacing(6)
        audio_grid.setColumnStretch(1, 1)
        list_style = (
            f"QAbstractItemView {{ background-color: {theme.popup.background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.dialog.input_border}; selection-background-color: {theme.settings_button.pressed};"
            f" selection-color: {theme.text.primary}; outline: none; }}"
        )
        for row_idx, (kind, title) in enumerate((("input", "Mic:"), ("output", "Sound:"))):
            lbl = QLabel(title)
            lbl.setFont(qfont("Regular", 9))
            combo = _AudioCombo()
            combo.setFixedSize(AUDIO_BOX_WIDTH, AUDIO_BOX_HEIGHT)
            combo.setCursor(Qt.CursorShape.PointingHandCursor)
            combo.view().setStyleSheet(list_style)
            combo.view().setMinimumWidth(AUDIO_POPUP_MIN_WIDTH)
            combo.activated.connect(lambda _i, k=kind: self._on_audio_device_chosen(k))
            audio_grid.addWidget(lbl, row_idx, 0)
            audio_grid.addWidget(combo, row_idx, 1, alignment=Qt.AlignmentFlag.AlignLeft)
            self._audio_rows[kind] = combo
        sec_audio.addLayout(audio_grid)
        self._media_devices = voice.make_device_watcher(self)
        self._media_devices.audioInputsChanged.connect(lambda: self._refresh_audio_row("input"))
        self._media_devices.audioOutputsChanged.connect(lambda: self._refresh_audio_row("output"))
        return True

    def _refresh_audio_row(self, kind: str):
        from ui.chat import voice
        combo = self._audio_rows[kind]
        default = voice.default_device(kind)
        default_name = default.description() if not default.isNull() else "none found"
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(f"System Default ({default_name})", "")
        for dev in voice.list_devices(kind):
            combo.addItem(dev.description(), voice.device_id_hex(dev))
        index = combo.findData(configreader.get_audio_device(kind))
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)
        combo.setToolTip(combo.currentText())
        combo.update()

    def _on_audio_device_chosen(self, kind: str):
        combo = self._audio_rows[kind]
        try:
            configreader.set_audio_device(kind, combo.currentData() or "")
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the audio device:\n{e}")
        self._refresh_audio_row(kind)

    def _on_mic_volume_changed(self, value: int):
        self.lbl_mic_vol.setText(f"{value}%")
        timer = getattr(self, "_mic_vol_timer", None)
        if timer is not None:
            timer.start()
        else:
            self._commit_mic_volume()

    def _commit_mic_volume(self):
        timer = getattr(self, "_mic_vol_timer", None)
        if timer is not None:
            timer.stop()
        value = int(self.slider_mic_vol.value())
        if value == configreader.get_mic_volume():
            return
        try:
            self._run_config_setter("audio", "mic_volume", lambda: configreader.set_mic_volume(value))
        except Exception as e:
            saved = configreader.get_mic_volume()
            self.slider_mic_vol.blockSignals(True)
            self.slider_mic_vol.setValue(saved)
            self.slider_mic_vol.blockSignals(False)
            self.lbl_mic_vol.setText(f"{saved}%")
            userdata.log_exception("Saving mic volume failed", e)

    def _on_speaker_volume_changed(self, value: int):
        self.lbl_speaker_vol.setText(f"{value}%")
        timer = getattr(self, "_spk_vol_timer", None)
        if timer is not None:
            timer.start()
        else:
            self._commit_speaker_volume()

    def _commit_speaker_volume(self):
        timer = getattr(self, "_spk_vol_timer", None)
        if timer is not None:
            timer.stop()
        value = int(self.slider_speaker_vol.value())
        if value == configreader.get_speaker_volume():
            return
        try:
            self._run_config_setter("audio", "speaker_volume", lambda: configreader.set_speaker_volume(value))
        except Exception as e:
            saved = configreader.get_speaker_volume()
            self.slider_speaker_vol.blockSignals(True)
            self.slider_speaker_vol.setValue(saved)
            self.slider_speaker_vol.blockSignals(False)
            self.lbl_speaker_vol.setText(f"{saved}%")
            userdata.log_exception("Saving speaker volume failed", e)
