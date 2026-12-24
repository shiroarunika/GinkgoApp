"""General settings tab mixin."""
import os
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QFileDialog, QGridLayout, QLabel, QMessageBox, QSlider, QWidget,
)

from appearance import qfont
from config import reader as configreader
from core import explorer_menu as explorer_menu
from core import startup as startup
from data import userdata as userdata
from ui.pages.settings_widgets import (
    _begin_section, _hint_label, _switch_group, make_scroll_pane, page_title, restart_application,
    small_button, sync_switches,
)


class GeneralTabMixin:
    def _build_general_page(self) -> QWidget:
        scroll, root = make_scroll_pane()
        root.addWidget(page_title("General"))

        (self.sw_explorer, self.sw_unc_advanced, self.sw_unc_new_window,
         self.sw_unc_device_name, self.sw_close_tray, self.sw_autostart) = _switch_group(
            root,
            [
                "Show copy folder link in explorer",
                "Advanced UNC link detection algorithm",
                "Open UNC on new window",
                "Use device name for UNC",
                "Close app to system tray",
                "Launch application at startup",
            ],
            spacing=2,
            vpad=6,
        )
        self.sw_explorer.toggled.connect(self._set_explorer_menu)
        self.sw_unc_advanced.toggled.connect(self._set_unc_advanced)
        self.sw_unc_new_window.toggled.connect(
            lambda enabled: self._save_flag("app", "open_unc_new_window", enabled)
        )
        self.sw_unc_device_name.toggled.connect(
            lambda enabled: self._save_flag("paste", "unc_use_device_name", enabled)
        )
        self.sw_close_tray.toggled.connect(self._set_close_to_tray)
        self.sw_autostart.toggled.connect(self._set_autostart)

        self.sw_unc_advanced.setToolTip(
            "When you paste text that starts with \\\\ (or \"\\\\), find the real network path even if folder names "
            "contain spaces, and paste it as a link. Checks the network for up to 0.4 s, only on private IPs, "
            "short host names and Ginkgo peers."
        )
        self.sw_unc_new_window.setToolTip(
            "Open network folders in a new File Explorer window. Turn off to reuse an open window when available."
        )
        self.sw_unc_device_name.setToolTip(
            "Use this computer's device name instead of its IP address when creating UNC links (e.g. \\\\PC-NAME\\share)."
        )
        if not startup.supported():
            self.sw_autostart.setEnabled(False)
            self.sw_autostart.setToolTip("Only available on Windows.")
        if not explorer_menu.supported():
            self.sw_explorer.setEnabled(False)
            self.sw_explorer.setToolTip("Only available on Windows.")
        else:
            self.sw_explorer.setToolTip(
                "Adds \"Copy folder link\" / \"Copy file link\" to the right-click menu. On Windows 11 it is under "
                "\"Show more options\" (or Shift + right-click)."
            )

        sec_zoom = _begin_section(root, "Zoom level")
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

        sec_unc = _begin_section(root, "Paste folder path")
        unc_note = QLabel(
            "When you paste a local folder path (like E:\\folder\\sub) that is inside a shared folder, "
            "convert it to a network (UNC) link:"
        )
        unc_note.setWordWrap(True)
        sec_unc.addWidget(unc_note)
        self.unc_group = QButtonGroup(self)
        self.unc_group.setExclusive(True)
        self.unc_buttons = {}
        for mode, label in (
            ("off", "Off (paste as is)"),
            ("ask", "Ask me first (\"UNC found, paste UNC?\")"),
            ("always", "Always on (convert automatically without asking)"),
        ):
            chk = QCheckBox(label)
            chk.setChecked(configreader.unc_paste_mode == mode)
            chk.clicked.connect(lambda _=False, m=mode: self._set_unc_mode(m))
            self.unc_group.addButton(chk)
            self.unc_buttons[mode] = chk
            sec_unc.addWidget(chk)

        sec_qr = _begin_section(root, "Quick reply")
        qr_note = QLabel(
            "Choose when to open the floating quick-reply window for personal messages:"
        )
        qr_note.setWordWrap(True)
        sec_qr.addWidget(qr_note)
        self.quick_reply_group = QButtonGroup(self)
        self.quick_reply_group.setExclusive(True)
        self.quick_reply_buttons = {}
        for mode, label in (
            ("off", "Off"),
            ("always", "Always show quick reply"),
            ("urgent", "Show quick reply on urgent message"),
            ("toast", "Open quick-reply on windows toast"),
        ):
            chk = QCheckBox(label)
            chk.setChecked(configreader.quick_reply_mode == mode)
            chk.clicked.connect(lambda _=False, m=mode: self._set_quick_reply_mode(m))
            self.quick_reply_group.addButton(chk)
            self.quick_reply_buttons[mode] = chk
            sec_qr.addWidget(chk)

        sec_logs = _begin_section(root, "Export log")
        sec_logs.addWidget(_hint_label(
            "Errors, warnings and key events are recorded in logs/ginkgo.log inside the Ginkgo App data folder. "
            "Export them into one file to share for troubleshooting. The log never contains message text, "
            "passwords or encryption keys, but it can contain IP addresses, peer names and file names."
        ))
        self.btn_export_log = small_button("Export Log")
        self.btn_export_log.clicked.connect(self._export_log)
        sec_logs.addWidget(self.btn_export_log, alignment=Qt.AlignmentFlag.AlignLeft)

        root.addStretch(1)
        return scroll

    def _refresh_general_tab(self):
        sync_switches([
            (self.sw_explorer, explorer_menu.is_enabled()),
            (self.sw_unc_advanced, configreader.get_unc_advanced_detection()),
            (self.sw_unc_new_window, configreader.get_open_unc_new_window()),
            (self.sw_unc_device_name, configreader.get_unc_use_device_name()),
            (self.sw_close_tray, configreader.get_close_to_tray()),
            (self.sw_autostart, startup.is_enabled()),
        ])
        for m, chk in self.unc_buttons.items():
            chk.setChecked(m == configreader.get_unc_paste_mode())
        for m, chk in self.quick_reply_buttons.items():
            chk.setChecked(m == configreader.get_quick_reply_mode())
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

    def _set_close_to_tray(self, enabled: bool):
        try:
            self._run_config_setter("app", "close_to_tray", lambda: configreader.set_close_to_tray(enabled))
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the setting:\n{e}")

    def _set_autostart(self, enabled: bool):
        try:
            startup.set_enabled(enabled)
        except Exception as e:
            userdata.log_exception("Changing the start-at-login setting failed", e)
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to change the startup setting:\n{e}")

    def _set_explorer_menu(self, enabled: bool):
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        err = None
        note = None
        try:
            note = explorer_menu.set_enabled(enabled)
        except Exception as e:
            err = e
        finally:
            QApplication.restoreOverrideCursor()
        if err is not None:
            userdata.log_exception("Changing the Explorer menu setting failed", err)
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to change the Explorer menu setting:\n{err}")
            return
        if note:
            QMessageBox.information(self, "Explorer menu", note)

    def _set_unc_advanced(self, enabled: bool):
        try:
            self._run_config_setter("paste", "unc_advanced",
                                    lambda: configreader.set_unc_advanced_detection(enabled))
            configreader.unc_advanced_detection = enabled
        except Exception as e:
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the paste setting:\n{e}")

    def _set_unc_mode(self, mode: str):
        if mode == configreader.get_unc_paste_mode():
            return
        try:
            self._run_config_setter("paste", "unc_mode", lambda: configreader.set_unc_paste_mode(mode))
            configreader.unc_paste_mode = mode
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the paste setting:\n{e}")
        for m, chk in self.unc_buttons.items():
            chk.blockSignals(True)
            chk.setChecked(m == configreader.unc_paste_mode)
            chk.blockSignals(False)

    def _set_quick_reply_mode(self, mode: str):
        if mode == configreader.get_quick_reply_mode():
            return
        try:
            self._run_config_setter("quick_reply", "mode",
                                    lambda: configreader.set_quick_reply_mode(mode))
            configreader.quick_reply_mode = mode
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the quick reply setting:\n{e}")
        for m, chk in self.quick_reply_buttons.items():
            chk.blockSignals(True)
            chk.setChecked(m == configreader.quick_reply_mode)
            chk.blockSignals(False)

    def _export_log(self):
        from core import crashlog
        suggested = os.path.join(
            os.path.expanduser("~"), "Documents", f"ginkgo-log-{time.strftime('%Y%m%d-%H%M%S')}.log"
        )
        if not os.path.isdir(os.path.dirname(suggested)):
            suggested = os.path.join(os.path.expanduser("~"), os.path.basename(suggested))
        path, _ = QFileDialog.getSaveFileName(self, "Export log", suggested, "Log files (*.log *.txt);;All files (*)")
        if not path:
            return
        try:
            crashlog.export_log(path)
        except Exception as e:
            userdata.log_exception("Exporting the log failed", e)
            QMessageBox.critical(self, "Export Log", f"The log could not be exported:\n{e}")
            return
        QMessageBox.information(self, "Export Log", f"The log was saved to:\n{path}")
