import os
import sys
import subprocess
import time

from PySide6.QtWidgets import (
    QWidget, QLabel, QPushButton, QLineEdit, QCheckBox, QFrame, QScrollArea,
    QVBoxLayout, QHBoxLayout, QGridLayout, QMessageBox, QApplication, QButtonGroup, QComboBox,
    QFileDialog, QSizePolicy,
)
from PySide6.QtCore import Qt, QSize, QRect, QRectF, QPointF
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF

from config import reader as configreader
from core import explorer_menu as explorer_menu
from core import startup as startup
from data import userdata as userdata
from utils import icons as icons
from networking import ip_reply_presence_enabled
from appearance import scrollbar_stylesheet, theme, qfont
from ui.components.toggle_switch import ToggleSwitch


def restart_application() -> bool:
    """
    Jalankan ulang aplikasi dengan perintah yang sama, lalu tutup yang sekarang.

    Proses baru dijalankan lebih dulu; setelah itu semua jendela ditutup supaya
    LANMessenger.stop() melepas port jaringan. Proses baru butuh beberapa detik
    untuk mengimpor modul sebelum membuka port, jadi tidak bentrok dengan yang lama.
    Return False (aplikasi tetap berjalan) kalau proses baru gagal dijalankan.
    """
    if getattr(sys, "frozen", False):          # hasil bungkus .exe: argv[0] sudah berupa exe
        command = [sys.executable] + sys.argv[1:]
    else:
        command = [sys.executable] + sys.argv
    # Proses baru menunggu proses ini melepas kunci satu-instance (lihat single_instance.py)
    command.append("--restarted")

    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    try:
        subprocess.Popen(command, cwd=os.getcwd(), **kwargs)
    except OSError as exc:
        QMessageBox.critical(None, "Error", f"Failed to restart the application:\n{exc}\n\nPlease close and reopen it manually.")
        return False

    app = QApplication.instance()
    if app is not None:
        app.closeAllWindows()
        app.quit()
    return True


# ------------------------------------------------------------------
def _section_title(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("role", "section_title")
    lbl.setFont(qfont("SemiBold", 10))
    return lbl


def _hint_label(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("role", "hint")
    lbl.setFont(qfont("Italic", 8, italic=True))
    lbl.setWordWrap(True)
    return lbl


def _divider() -> QFrame:
    f = QFrame()
    f.setProperty("role", "divider")
    f.setFrameShape(QFrame.Shape.HLine)
    return f


def _centered_page_box(container: QWidget) -> QVBoxLayout:
    """Kontainer terpusat selebar 3/5 dari lebar kontainer saat ini."""
    row = QHBoxLayout(container)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(0)
    row.addStretch(1)
    body = QWidget()
    body.setObjectName("pageScrollBody")
    body.setStyleSheet("QWidget#pageScrollBody { background: transparent; }")
    body.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    row.addWidget(body, stretch=3)
    row.addStretch(1)
    return QVBoxLayout(body)


def _centered_scroll_page(page: QWidget) -> QVBoxLayout:
    """ScrollArea penuh dengan konten terpusat dan lebar maks 3/5 dari lebar halaman."""
    outer = QVBoxLayout(page)
    outer.setContentsMargins(0, 0, 0, 0)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }" + scrollbar_stylesheet())
    scroll.viewport().setStyleSheet("QWidget#qt_scrollarea_viewport { background: transparent; }")
    content = QWidget()
    content.setObjectName("pageScrollContent")
    content.setStyleSheet("QWidget#pageScrollContent { background: transparent; }")
    scroll.setWidget(content)
    outer.addWidget(scroll)
    return _centered_page_box(content)


def _switch_divider() -> QFrame:
    """Garis pemisah tipis 1px khusus di antara saklar (tanpa mengubah _divider header)."""
    f = QFrame()
    f.setFrameShape(QFrame.Shape.NoFrame)
    f.setFixedHeight(1)
    f.setStyleSheet(f"background-color: {theme.border.divider}; border: none;")
    return f


def _switch_group(root: QVBoxLayout, titles: list[str], spacing: int = 4, vpad: int = 6) -> list[ToggleSwitch]:
    """Daftar saklar tanpa bubble: dipisahkan border tipis 1px di antara tiap saklar."""
    box = QWidget()
    box.setObjectName("switchGroup")
    box.setStyleSheet("QWidget#switchGroup { background: transparent; }")
    col = QVBoxLayout(box)
    col.setContentsMargins(0, 0, 0, 0)
    col.setSpacing(spacing)
    switches = []
    for idx, title in enumerate(titles):
        if idx > 0:
            col.addWidget(_switch_divider())
        row_w = QWidget()
        row_w.setObjectName("switchRow")
        row_w.setStyleSheet("QWidget#switchRow { background: transparent; }")
        row = QHBoxLayout(row_w)
        row.setContentsMargins(4, vpad, 4, vpad)
        row.setSpacing(10)
        label = _section_title(title)
        label.setStyleSheet("background: transparent;")
        label.setWordWrap(True)
        row.addWidget(label, stretch=1)
        sw = ToggleSwitch()
        row.addWidget(sw)
        col.addWidget(row_w)
        switches.append(sw)
    root.addWidget(box)
    return switches


def _begin_section(root: QVBoxLayout, title: str, add_divider: bool = True) -> QVBoxLayout:
    """Blok bagian pengaturan dengan pemisah 1px di atas dan jarak internal yang rapi."""
    if add_divider:
        root.addWidget(_switch_divider())
    box = QWidget()
    box.setObjectName("settingSection")
    box.setStyleSheet("QWidget#settingSection { background: transparent; }")
    col = QVBoxLayout(box)
    col.setContentsMargins(4, 2, 4, 2)
    col.setSpacing(6)
    col.addWidget(_section_title(title))
    root.addWidget(box)
    return col


AUDIO_BOX_WIDTH = 320         # ukuran kotak pilihan perangkat: TETAP, tidak mengikuti panjang nama perangkat
AUDIO_BOX_HEIGHT = 34
AUDIO_POPUP_MIN_WIDTH = 360   # daftar yang terbuka cukup lebar untuk nama perangkat yang panjang


class _AudioCombo(QComboBox):
    """Kotak pilihan perangkat audio: border tipis, rata kiri, teks pilihan aktif di kiri dan panah
    bawah polos di kanan TANPA latar tombol. Digambar sendiri supaya bagian panahnya benar-benar
    transparan dan ukurannya tidak berubah-ubah (teks yang kepanjangan dipotong dengan "...")."""
    ARROW_AREA = 30

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        border = QColor(theme.dialog.input_border)
        ink = QColor(theme.text.primary)
        painter.setPen(QPen(border, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)

        text_rect = QRect(10, 0, self.width() - self.ARROW_AREA - 10, self.height())
        painter.setPen(ink)
        painter.setFont(self.font())
        elided = self.fontMetrics().elidedText(self.currentText(), Qt.TextElideMode.ElideRight, text_rect.width())
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)

        cx, cy = self.width() - self.ARROW_AREA / 2, self.height() / 2
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ink)
        painter.drawPolygon(QPolygonF([QPointF(cx - 4.5, cy - 2.5), QPointF(cx + 4.5, cy - 2.5),
                                       QPointF(cx, cy + 3.0)]))


class SettingUI(QWidget):
    """
    Setara SettingUI Tkinter, tapi sekarang QWidget yang bisa langsung
    ditaruh di halaman manapun (mis. sebagai salah satu "page" di
    QStackedWidget pada aplication_qt.py - lihat Tahap 4).
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.username = configreader.username
        self.setStyleSheet(theme.stylesheet_for("settings_page"))
        self._build_ui()

    # ------------------------------------------------------------------
    def _build_ui(self):
        root = _centered_scroll_page(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(10)

        # --- Header dengan tombol back ---
        header_row = QHBoxLayout()
        self.btn_back = QPushButton()
        _back = icons.icon("exit_setting", 22)      # gambar sendiri: supportfile/exit_setting.png
        if _back is not None:
            self.btn_back.setIcon(_back)
            self.btn_back.setIconSize(QSize(22, 22))
        else:
            self.btn_back.setText("←")
        self.btn_back.setFixedSize(32, 32)
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                color: {theme.text.primary}; font-size: 16pt; font-weight: bold;
            }}
            QPushButton:hover {{ background-color: {theme.settings_button.pressed}; border-radius: 16px; }}
        """)
        header_row.addWidget(self.btn_back)

        header = QLabel("Settings & Preferences")
        header.setFont(qfont("Bold", 14))
        header_row.addWidget(header)
        header_row.addStretch(1)
        root.addLayout(header_row)
        root.addWidget(_divider())

        # --- Saklar paling atas (tanpa bubble, dipisahkan border tipis & jarak rapat) ---
        self.sw_close_tray, self.sw_autostart, self.sw_explorer, self.sw_unc_advanced = _switch_group(
            root,
            ["Close app to system tray", "Start application at startup", "Show copy folder link in explorer",
             "Advanced UNC link detection algorithm"],
            spacing=2,
            vpad=5,
        )
        self.sw_close_tray.toggled.connect(self._set_close_to_tray)
        self.sw_autostart.toggled.connect(self._set_autostart)
        self.sw_explorer.toggled.connect(self._set_explorer_menu)
        self.sw_unc_advanced.toggled.connect(self._set_unc_advanced)
        self.sw_unc_advanced.setToolTip(
            "When you paste text that starts with \\\\ (or \"\\\\), find the real network path even if folder names "
            "contain spaces, and paste it as a link. Checks the network for up to 0.4 s, only on private IPs, "
            "short host names and Ginkgo peers.")
        if not startup.supported():
            self.sw_autostart.setEnabled(False)
            self.sw_autostart.setToolTip("Only available on Windows.")
        if not explorer_menu.supported():
            self.sw_explorer.setEnabled(False)
            self.sw_explorer.setToolTip("Only available on Windows.")
        else:
            self.sw_explorer.setToolTip(
                "Adds \"Copy folder link\" / \"Copy file link\" to the right-click menu. On Windows 11 it is under "
                "\"Show more options\"; the main menu needs the installer's Explorer option (admin, once) or Developer Mode.")

        # --- SECTION 1: Notifications ---
        sec_notif = _begin_section(root, "Notifications")
        self.chk_notif = QCheckBox("Show a Windows notification when a new message arrives")
        self.chk_notif.setChecked(configreader.notification_enabled)
        self.chk_notif.stateChanged.connect(self._toggle_notification)
        sec_notif.addWidget(self.chk_notif)

        self.chk_typing = QCheckBox("Send the \"Typing...\" status to the other person while I type")
        self.chk_typing.setChecked(configreader.typing_indicator_enabled)
        self.chk_typing.stateChanged.connect(self._toggle_typing_indicator)
        sec_notif.addWidget(self.chk_typing)

        self.chk_group_ask = QCheckBox("Ask me (Accept / Decline) before joining a group I am invited to")
        self.chk_group_ask.setChecked(configreader.group_invite_mode == "ask")
        self.chk_group_ask.stateChanged.connect(self._toggle_group_invite_mode)
        sec_notif.addWidget(self.chk_group_ask)

        self._build_audio_sections(root)

        sec_unc = _begin_section(root, "Paste folder path")
        unc_note = QLabel("When you paste a local folder path (like E:\\folder\\sub) that is inside a shared "
                          "folder, convert it to a network (UNC) link:")
        unc_note.setWordWrap(True)
        sec_unc.addWidget(unc_note)
        self.unc_group = QButtonGroup(self)
        self.unc_group.setExclusive(True)
        self.unc_buttons = {}
        for mode, label in (("off", "Off (paste as is)"),
                            ("ask", "On: ask me first (\"UNC found, paste UNC?\")"),
                            ("always", "Always on: convert automatically without asking")):
            chk = QCheckBox(label)
            chk.setChecked(configreader.unc_paste_mode == mode)
            chk.clicked.connect(lambda _=False, m=mode: self._set_unc_mode(m))
            self.unc_group.addButton(chk)
            self.unc_buttons[mode] = chk
            sec_unc.addWidget(chk)


        # --- SECTION 3: Network Configuration (Ports) ---
        sec_ports = _begin_section(root, "Network Configuration (Ports)")
        port_grid = QGridLayout()
        port_grid.setHorizontalSpacing(12)
        port_grid.setVerticalSpacing(6)
        port_grid.setColumnStretch(1, 1)

        self.entry_disc = self._add_grid_input(port_grid, 0, "Discovery Port:", configreader.discovery_portu1)
        self.entry_msg = self._add_grid_input(port_grid, 1, "Message Port:", configreader.message_portu1)
        self.entry_file = self._add_grid_input(port_grid, 2, "File TCP Port:", configreader.file_portu1)
        sec_ports.addLayout(port_grid)

        self.btn_save_ports = QPushButton("Save Ports")
        self.btn_save_ports.clicked.connect(self._save_ports_action)
        sec_ports.addWidget(self.btn_save_ports, alignment=Qt.AlignmentFlag.AlignLeft)

        # --- Mode darurat: status online lewat balasan IP (sementara) ---
        sec_emerg = _begin_section(root, "Emergency Mode: Online Status")
        self.chk_ip_reply = QCheckBox("Treat a peer as online if its IP replies (TCP)")
        self.chk_ip_reply.setChecked(ip_reply_presence_enabled())
        self.chk_ip_reply.stateChanged.connect(self._toggle_ip_reply_presence)
        sec_emerg.addWidget(self.chk_ip_reply)
        sec_emerg.addWidget(_hint_label(
            "*Use this temporarily if Discovery (UDP) cannot pass through your network. "
            "Online/offline status is determined by whether the peer's IP replies, checked every few seconds.\n"
            "Only peers that have been seen before (stored in peers.json) are checked. "
            "Takes effect immediately without a restart."
        ))

        # --- Logs ---
        sec_logs = _begin_section(root, "Logs")
        sec_logs.addWidget(_hint_label(
            "Errors, warnings and key events are recorded in logs/ginkgo.log inside the Ginkgo App data folder. "
            "Export them into one file to send to whoever helps you fix a problem. "
            "The log never contains message text, passwords or encryption keys, but it can contain "
            "IP addresses, peer names and file names."
        ))
        self.btn_export_log = QPushButton("Export Log")
        self.btn_export_log.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export_log.clicked.connect(self._export_log)
        sec_logs.addWidget(self.btn_export_log, alignment=Qt.AlignmentFlag.AlignLeft)

        root.addStretch(1)

    # ------------------------------------------------------------------
    # SAKLAR PALING ATAS
    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_top_switches()      # ikuti kondisi sebenarnya (mis. startup diubah lewat Task Manager)

    def _refresh_top_switches(self):
        self.sw_close_tray.setChecked(configreader.get_close_to_tray())
        self.sw_autostart.setChecked(startup.is_enabled())
        self.sw_explorer.setChecked(explorer_menu.is_enabled())
        self.sw_unc_advanced.setChecked(configreader.unc_advanced_detection)

    def _set_close_to_tray(self, enabled: bool):
        """ON: tombol silang menyembunyikan jendela ke tray. OFF: aplikasi langsung tertutup."""
        try:
            configreader.set_close_to_tray(enabled)
        except Exception as e:
            self._refresh_top_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the setting:\n{e}")

    def _set_autostart(self, enabled: bool):
        try:
            startup.set_enabled(enabled)
        except Exception as e:
            userdata.log_exception("Changing the start-at-login setting failed", e)
            self._refresh_top_switches()
            QMessageBox.critical(self, "Error", f"Failed to change the startup setting:\n{e}")

    def _set_explorer_menu(self, enabled: bool):
        QApplication.setOverrideCursor(Qt.WaitCursor)      # entri menu utama Windows 11 memanggil PowerShell (1-3 detik)
        try:
            note = explorer_menu.set_enabled(enabled)
        except Exception as e:
            QApplication.restoreOverrideCursor()
            userdata.log_exception("Changing the Explorer menu setting failed", e)
            self._refresh_top_switches()
            QMessageBox.critical(self, "Error", f"Failed to change the Explorer menu setting:\n{e}")
            return
        QApplication.restoreOverrideCursor()
        if note:
            QMessageBox.information(self, "Explorer menu", note)

    def _add_grid_input(self, grid: QGridLayout, row: int, label_text: str, default_val) -> QLineEdit:
        lbl = QLabel(label_text)
        lbl.setFont(qfont("Regular", 9))
        entry = QLineEdit(str(default_val))
        entry.setFixedWidth(150)
        grid.addWidget(lbl, row, 0)
        grid.addWidget(entry, row, 1, alignment=Qt.AlignmentFlag.AlignLeft)
        return entry

    # ------------------------------------------------------------------
    # NOTIFICATION TOGGLE - logic identik
    def _toggle_notification(self):
        enabled = self.chk_notif.isChecked()
        try:
            configreader.set_notification_enabled(enabled)
            configreader.notification_enabled = enabled
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the notification settings:\n{e}")

    def _toggle_typing_indicator(self):
        enabled = self.chk_typing.isChecked()
        try:
            configreader.set_typing_indicator_enabled(enabled)
            configreader.typing_indicator_enabled = enabled
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the settings:\n{e}")

    def _toggle_group_invite_mode(self):
        mode = "ask" if self.chk_group_ask.isChecked() else "auto"
        try:
            configreader.set_group_invite_mode(mode)
            configreader.group_invite_mode = mode     # berlaku langsung, tanpa restart
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the group invitation setting:\n{e}")

    def _set_unc_advanced(self, enabled: bool):
        try:
            configreader.set_unc_advanced_detection(enabled)
            configreader.unc_advanced_detection = enabled      # berlaku langsung, tanpa restart
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the paste setting:\n{e}")
            self.sw_unc_advanced.setChecked(configreader.unc_advanced_detection)

    def _set_unc_mode(self, mode: str):
        try:
            configreader.set_unc_paste_mode(mode)
            configreader.unc_paste_mode = mode        # berlaku langsung, tanpa restart
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the paste setting:\n{e}")
        for m, chk in self.unc_buttons.items():
            chk.setChecked(m == configreader.unc_paste_mode)

    # ------------------------------------------------------------------
    # MIC & SOUND: perangkat yang aktif sekarang + dropdown pilihan di kanannya
    def _build_audio_sections(self, root: QVBoxLayout):
        """Dua bagian: Mic (perangkat rekam pesan suara) dan Sound (speaker pemutar pesan suara).
        Satu kotak rata kiri per bagian: teks perangkat yang AKTIF sekarang + panah bawah.
        Pilihan disimpan di [audio] input_device / output_device dan berlaku pada rekaman/putar berikutnya."""
        self._audio_rows = {}
        try:
            from ui.chat import voice
        except ImportError:
            sec_audio = _begin_section(root, "Audio")
            sec_audio.addWidget(_hint_label("Audio is not available in this build, so voice messages are disabled."))
            return
        sec_audio = _begin_section(root, "Audio")
        audio_grid = QGridLayout()
        audio_grid.setHorizontalSpacing(12)
        audio_grid.setVerticalSpacing(6)
        audio_grid.setColumnStretch(1, 1)
        list_style = (
            f"QAbstractItemView {{ background-color: {theme.popup.background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.dialog.input_border}; selection-background-color: {theme.settings_button.pressed};"
            f" selection-color: {theme.text.primary}; outline: none; }}")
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
        # Perangkat dicolok/dicabut: daftar dan teks aktif ikut diperbarui.
        self._media_devices = voice.make_device_watcher(self)
        self._media_devices.audioInputsChanged.connect(lambda: self._refresh_audio_row("input"))
        self._media_devices.audioOutputsChanged.connect(lambda: self._refresh_audio_row("output"))
        for kind in ("input", "output"):
            self._refresh_audio_row(kind)

    def _refresh_audio_row(self, kind: str):
        """Isi daftar. Teks di kotak = perangkat yang AKTIF sekarang: "System Default (nama)" kalau
        mengikuti bawaan sistem, atau nama perangkat yang dipilih."""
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
        # Pilihan yang perangkatnya sedang tidak ada: tampil sebagai System Default (pilihan tetap
        # tersimpan, dan dipakai lagi begitu perangkatnya dicolok kembali).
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

    def _export_log(self):
        """Save one combined, readable copy of the application log to a file the user chooses."""
        from core import crashlog
        suggested = os.path.join(os.path.expanduser("~"), "Documents",
                                 f"ginkgo-log-{time.strftime('%Y%m%d-%H%M%S')}.log")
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

    def _toggle_ip_reply_presence(self):
        enabled = self.chk_ip_reply.isChecked()
        try:
            cfg = configreader.config
            if not cfg.has_section("network"):
                cfg.add_section("network")
            cfg.set("network", "ip_reply_presence", "true" if enabled else "false")
            configreader.save_config()
            # Networking membaca nilai ini setiap putaran, jadi langsung berlaku tanpa restart.
            configreader.ip_reply_presence = enabled
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save the emergency mode setting:\n{e}")

    # ------------------------------------------------------------------
    # PORT CONFIGURATION - logic validasi identik dengan versi Tkinter
    def _save_ports_action(self):
        PORT_MIN = 49152
        PORT_MAX = 65535

        disc = self.entry_disc.text().strip()
        msg = self.entry_msg.text().strip()
        file_port = self.entry_file.text().strip()

        ports = [disc, msg, file_port]

        if not all(p.isdigit() for p in ports):
            QMessageBox.critical(self, "Error", "All ports must be numbers.")
            return

        port_values = [int(p) for p in ports]
        if not all(PORT_MIN <= p <= PORT_MAX for p in port_values):
            QMessageBox.critical(
                self, "Error", f"All ports must be within the range {PORT_MIN}-{PORT_MAX}."
            )
            return

        if len(set(port_values)) != len(port_values):
            QMessageBox.critical(self, "Error", "Each port must be different from the others.")
            return

        try:
            configreader.update_network_ports(disc, msg, file_port)
            answer = QMessageBox.question(
                self, "Success",
                "Network ports saved successfully.\n\n"
                "The application must be restarted to use the new ports.\n\n"
                "Restart now?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Yes:
                restart_application()
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save to config.conf:\n{e}")
