"""Jendela telepon ala WhatsApp Desktop + tampilan Screen Sharing 2-arah terenkripsi.

Satu jendela untuk semua tahap panggilan, tampilannya berganti lewat show_*:
  show_incoming()  panggilan masuk      [Decline] [Accept]
  show_calling()   memanggil            [End]
  show_checking()  tes jaringan 1 detik [End]
  show_active()    tersambung + durasi  [Mute] [Share/Stop] [End]
  show_ended()     selesai / gagal      peringatan + [Close] (tertutup sendiri bila bukan peringatan)

Saat menerima screen share (1 arah maupun 2 arah bersamaan), jendela otomatis melebar menjadi
tampilan video resizable (mendukung Fullscreen), dilengkapi slider volume terpisah untuk
suara Call dan suara Video + tombol Mute Video + tombol Stop Video tanpa mematikan telepon.

Ikon: assets/icons/phone.png, close_phone.png, mic.png, screen.png, dan disable_screen.png.
Bila file ikon belum ada, tombol memakai teks cadangan.
"""
from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget,
)

from appearance import theme
from config import reader as configreader
from utils import icons

from .helpers import round_pixmap
from .screen_share import ScreenVideoCanvas

AVATAR_SIZE = 120
BUTTON_SIZE = 60
ICON_SIZE = 28
WINDOW_SIZE = QSize(340, 480)
VIDEO_MIN_SIZE = QSize(700, 480)
VIDEO_DEFAULT_SIZE = QSize(960, 600)
AUTO_CLOSE_MS = 2500                      # penutupan otomatis untuk akhir panggilan yang bukan kegagalan


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60:02d}:{rest % 60:02d}"


def _soft_fill(alpha: int = 85) -> QColor:
    """Warna teks tema yang dibuat transparan: tampak di atas latar gelap maupun terang."""
    color = QColor(theme.text.muted)
    color.setAlpha(alpha)
    return color


def initial_avatar(name: str, size: int = AVATAR_SIZE) -> QPixmap:
    """Lingkaran berhuruf awal nama, dipakai bila peer belum punya foto."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(_soft_fill())
    painter.drawEllipse(0, 0, size, size)
    painter.setPen(QColor(theme.text.primary))
    font = QFont()
    font.setPixelSize(int(size * 0.42))
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, (name.strip()[:1] or "?").upper())
    painter.end()
    return pixmap


class CallWindow(QWidget):
    accept_clicked = Signal()
    decline_clicked = Signal()
    hangup_clicked = Signal()
    mute_toggled = Signal(bool)
    share_clicked = Signal()
    stop_share_clicked = Signal()
    stop_remote_video_clicked = Signal()
    local_share_audio_muted_toggled = Signal(bool)
    call_volume_changed = Signal(int)
    video_volume_changed = Signal(int)
    video_muted_toggled = Signal(bool)

    def __init__(self, name: str, avatar: QPixmap = None, parent=None):
        super().__init__(parent)
        self._name = name
        self._state = "idle"
        self._finished = False
        self._seconds = 0
        self._remote_video_active = False
        self._local_sharing = False
        self._local_share_has_audio = False
        self._video_muted = False
        self._is_fullscreen = False
        self._base_flags = (
            Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowCloseButtonHint
        )

        self.setWindowTitle(f"Voice call - {name}")
        self.setWindowFlags(self._base_flags)
        self.setFixedSize(WINDOW_SIZE)
        self.setObjectName("callWindow")
        self.setStyleSheet(
            f"#callWindow {{ background-color: {theme.dialog.background}; }}"
            " #callWindow QLabel { background-color: transparent; }"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(8)

        # ---- Header atas mode video (tersembunyi di mode voice) ----
        self._video_header = QFrame()
        self._video_header.setStyleSheet("QFrame { background: transparent; border: none; }")
        vh_lay = QHBoxLayout(self._video_header)
        vh_lay.setContentsMargins(2, 0, 2, 0)
        vh_lay.setSpacing(8)

        self.lbl_video_banner = QLabel(f"Viewing {name}'s screen · End-to-end encrypted")
        self.lbl_video_banner.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_video_banner.setStyleSheet(f"color: {theme.dialog.text}; font-size: 9pt; font-weight: 600;")
        vh_lay.addWidget(self.lbl_video_banner, 1)

        self.lbl_video_timer = QLabel("00:00")
        self.lbl_video_timer.setStyleSheet(f"color: {theme.dialog.subtle}; font-size: 9pt; font-weight: 600;")
        vh_lay.addWidget(self.lbl_video_timer)

        self.btn_stop_remote_video = self._small_pill_button("Stop Video", danger=False)
        self.btn_stop_remote_video.setToolTip("Stop viewing this screen share without ending the call")
        self.btn_stop_remote_video.clicked.connect(self.stop_remote_video_clicked)
        vh_lay.addWidget(self.btn_stop_remote_video)

        self.btn_fullscreen = self._small_pill_button("Fullscreen", danger=False)
        self.btn_fullscreen.clicked.connect(self.toggle_fullscreen)
        vh_lay.addWidget(self.btn_fullscreen)
        self._video_header.hide()
        root.addWidget(self._video_header)

        # ---- Kontainer mode voice (avatar, nama, status) ----
        self._voice_panel = QWidget()
        self._voice_panel.setStyleSheet("background: transparent;")
        vlay = QVBoxLayout(self._voice_panel)
        vlay.setContentsMargins(4, 4, 4, 4)
        vlay.setSpacing(6)

        self.lbl_secure = QLabel("End-to-end encrypted")
        self.lbl_secure.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_secure.setStyleSheet(f"color: {theme.dialog.subtle}; font-size: 8pt;")
        vlay.addWidget(self.lbl_secure)
        vlay.addStretch(2)

        self.lbl_avatar = QLabel()
        self.lbl_avatar.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        self.set_avatar(avatar)
        vlay.addWidget(self.lbl_avatar, 0, Qt.AlignmentFlag.AlignHCenter)
        vlay.addSpacing(10)

        self.lbl_name = QLabel(name)
        self.lbl_name.setTextFormat(Qt.TextFormat.PlainText)        # nama berasal dari jaringan
        self.lbl_name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_name.setWordWrap(True)
        self.lbl_name.setStyleSheet(f"color: {theme.dialog.text}; font-size: 18pt; font-weight: bold;")
        vlay.addWidget(self.lbl_name)

        self.lbl_status = QLabel("")
        self.lbl_status.setTextFormat(Qt.TextFormat.PlainText)      # bisa memuat nama peer dari jaringan
        self.lbl_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_status.setStyleSheet(f"color: {theme.dialog.subtle}; font-size: 11pt;")
        vlay.addWidget(self.lbl_status)

        self.lbl_warning = QLabel("")
        self.lbl_warning.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_warning.setWordWrap(True)
        self.lbl_warning.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_warning.setStyleSheet(f"color: {theme.status.failed}; font-size: 9pt; font-weight: bold;")
        self.lbl_warning.hide()
        vlay.addWidget(self.lbl_warning)
        vlay.addStretch(3)
        root.addWidget(self._voice_panel, 1)

        # ---- Kanvas video (muncul saat menerima share screen lawan) ----
        self.video_canvas = ScreenVideoCanvas(self)
        self.video_canvas.double_clicked.connect(self.toggle_fullscreen)
        self.video_canvas.hide()
        root.addWidget(self.video_canvas, 1)

        # ---- Banner status share layar lokal (muncul baik di mode voice maupun 2-arah video) ----
        self._local_share_bar = QFrame()
        self._local_share_bar.setStyleSheet(
            f"QFrame {{ background-color: {theme.dialog.input_background}; "
            f"border: 1px solid {theme.dialog.border}; border-radius: 8px; }}"
        )
        ls_lay = QHBoxLayout(self._local_share_bar)
        ls_lay.setContentsMargins(10, 5, 8, 5)
        ls_lay.setSpacing(8)
        self.lbl_local_share = QLabel("You are sharing your screen")
        self.lbl_local_share.setStyleSheet(f"color: {theme.status.online}; font-size: 8.5pt; font-weight: 600;")
        ls_lay.addWidget(self.lbl_local_share, 1)

        self.btn_mute_local_share_audio = self._small_pill_button("Mute Share Audio", checkable=True)
        self.btn_mute_local_share_audio.setToolTip("Mute or unmute outgoing system audio from your shared screen")
        self.btn_mute_local_share_audio.toggled.connect(self._on_local_share_audio_muted)
        ls_lay.addWidget(self.btn_mute_local_share_audio)

        self.btn_stop_local_share = self._small_pill_button("Stop Sharing", danger=True)
        self.btn_stop_local_share.setToolTip("Stop sharing your screen without ending the call")
        self.btn_stop_local_share.clicked.connect(self.stop_share_clicked)
        ls_lay.addWidget(self.btn_stop_local_share)
        self._local_share_bar.hide()
        root.addWidget(self._local_share_bar)

        # ---- Panel mixer audio terpisah (Call Volume & Video Volume + Mute Video) di antarmuka video ----
        self._audio_mixer_bar = QFrame()
        self._audio_mixer_bar.setStyleSheet(
            f"QFrame {{ background-color: {theme.dialog.input_background}; "
            f"border: 1px solid {theme.dialog.border}; border-radius: 8px; }}"
        )
        mx_lay = QHBoxLayout(self._audio_mixer_bar)
        mx_lay.setContentsMargins(12, 6, 12, 6)
        mx_lay.setSpacing(12)

        lbl_call_v = QLabel("Call")
        lbl_call_v.setStyleSheet(f"color: {theme.dialog.subtle}; font-size: 8.5pt; font-weight: 600;")
        mx_lay.addWidget(lbl_call_v)

        init_call_vol = 100
        try:
            init_call_vol = int(configreader.get_speaker_volume())
        except Exception:
            init_call_vol = 100
        self.slider_call_vol = QSlider(Qt.Orientation.Horizontal)
        self.slider_call_vol.setRange(0, 200)
        self.slider_call_vol.setValue(max(0, min(200, init_call_vol)))
        self.slider_call_vol.setFixedWidth(120)
        self.slider_call_vol.setToolTip("Voice call volume")
        self.slider_call_vol.valueChanged.connect(self._on_call_vol_changed)
        mx_lay.addWidget(self.slider_call_vol)

        self.lbl_call_vol_pct = QLabel(f"{self.slider_call_vol.value()}%")
        self.lbl_call_vol_pct.setFixedWidth(38)
        self.lbl_call_vol_pct.setStyleSheet(f"color: {theme.dialog.text}; font-size: 8.5pt;")
        mx_lay.addWidget(self.lbl_call_vol_pct)

        mx_lay.addSpacing(8)

        self.btn_mute_video = self._small_pill_button("Mute Video", checkable=True)
        self.btn_mute_video.setToolTip("Mute or unmute incoming screen-share video audio")
        self.btn_mute_video.toggled.connect(self._on_video_muted)
        mx_lay.addWidget(self.btn_mute_video)

        lbl_vid_v = QLabel("Video")
        lbl_vid_v.setStyleSheet(f"color: {theme.dialog.subtle}; font-size: 8.5pt; font-weight: 600;")
        mx_lay.addWidget(lbl_vid_v)

        self.slider_video_vol = QSlider(Qt.Orientation.Horizontal)
        self.slider_video_vol.setRange(0, 100)
        self.slider_video_vol.setValue(100)
        self.slider_video_vol.setFixedWidth(120)
        self.slider_video_vol.setToolTip("Shared screen video audio volume")
        self.slider_video_vol.valueChanged.connect(self._on_video_vol_changed)
        mx_lay.addWidget(self.slider_video_vol)

        self.lbl_video_vol_pct = QLabel("100%")
        self.lbl_video_vol_pct.setFixedWidth(36)
        self.lbl_video_vol_pct.setStyleSheet(f"color: {theme.dialog.text}; font-size: 8.5pt;")
        mx_lay.addWidget(self.lbl_video_vol_pct)
        mx_lay.addStretch(1)
        self._audio_mixer_bar.hide()
        root.addWidget(self._audio_mixer_bar)

        # ---- Bar tombol bulat bawah ----
        row = QHBoxLayout()
        row.setSpacing(24)
        row.addStretch(1)
        self.btn_mute, self._cap_mute = self._add_button(row, "mic", "Mute", "Mute", self._neutral_style())
        self.btn_share, self._cap_share = self._add_button(row, "screen", "Share", "Share screen", self._neutral_style())
        self.btn_decline, self._cap_decline = self._add_button(
            row, "close_phone", "End", "Decline", self._round_style(theme.alert.reject_background))
        self.btn_hangup, self._cap_hangup = self._add_button(
            row, "close_phone", "End", "End call", self._round_style(theme.alert.reject_background))
        self.btn_accept, self._cap_accept = self._add_button(
            row, "phone", "Call", "Accept", self._round_style(theme.status.online))
        self.btn_close, self._cap_close = self._add_button(row, None, "OK", "Close", self._neutral_style())
        row.addStretch(1)
        root.addLayout(row)

        self.btn_mute.setCheckable(True)
        self.btn_share.setCheckable(True)
        # Aktif = lingkaran terang, jadi ikonnya dibuat gelap supaya tetap terlihat.
        self._mute_icons = (icons.icon("mic", ICON_SIZE, tint="#ffffff"),
                            icons.icon("mic", ICON_SIZE, tint=theme.window.background))
        self._share_icons = (icons.icon("screen", ICON_SIZE, tint="#ffffff"),
                             icons.icon("disable_screen", ICON_SIZE, tint=theme.window.background))
        self.btn_mute.toggled.connect(self._on_mute_toggled)
        self.btn_share.clicked.connect(self._on_share_clicked)
        self.btn_accept.clicked.connect(self.accept_clicked)
        self.btn_decline.clicked.connect(self.decline_clicked)
        self.btn_hangup.clicked.connect(self.hangup_clicked)
        self.btn_close.clicked.connect(self.close)

        self._ticker = QTimer(self)
        self._ticker.setInterval(1000)
        self._ticker.timeout.connect(self._tick)
        self._auto_close = QTimer(self)
        self._auto_close.setSingleShot(True)
        self._auto_close.timeout.connect(self.close)
        self._set_buttons()

    # ------------------------------------------------------------------
    # Pembuatan tombol
    @staticmethod
    def _small_pill_button(text: str, danger: bool = False, checkable: bool = False) -> QPushButton:
        btn = QPushButton(text)
        btn.setCheckable(checkable)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        bg = theme.alert.reject_background if danger else theme.dialog_button.background
        hover = theme.alert.reject_hover if danger else theme.dialog_button.hover
        fg = "#ffffff" if danger else theme.dialog_button.text
        btn.setStyleSheet(
            f"QPushButton {{ background-color: {bg}; color: {fg}; border: none; "
            f"border-radius: 6px; padding: 4px 10px; font-size: 8.5pt; font-weight: 600; }}"
            f"QPushButton:hover {{ background-color: {hover}; }}"
            f"QPushButton:checked {{ background-color: {theme.alert.reject_background}; color: #ffffff; }}"
        )
        return btn

    @staticmethod
    def _round_style(color: str) -> str:
        radius = BUTTON_SIZE // 2
        return (f"QPushButton {{ background-color: {color}; border: none; border-radius: {radius}px;"
                f" color: #ffffff; font-weight: bold; }}"
                f"QPushButton:hover {{ border: 2px solid rgba(255, 255, 255, 90); }}"
                f"QPushButton:pressed {{ border: 2px solid rgba(255, 255, 255, 160); }}")

    @staticmethod
    def _neutral_style() -> str:
        radius = BUTTON_SIZE // 2
        fill, hover = _soft_fill(85), _soft_fill(130)
        rgba = lambda c: f"rgba({c.red()}, {c.green()}, {c.blue()}, {c.alpha()})"          # noqa: E731
        return (f"QPushButton {{ background-color: {rgba(fill)}; border: none;"
                f" border-radius: {radius}px; color: #ffffff; font-weight: bold; }}"
                f"QPushButton:hover {{ background-color: {rgba(hover)}; }}"
                f"QPushButton:checked {{ background-color: {theme.text.primary}; color: {theme.window.background}; }}")

    def _add_button(self, row, icon_name, fallback_text: str, caption: str, style: str):
        column = QVBoxLayout()
        column.setSpacing(6)
        button = QPushButton()
        button.setFixedSize(BUTTON_SIZE, BUTTON_SIZE)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setToolTip(caption)
        button.setStyleSheet(style)
        icon = icons.icon(icon_name, ICON_SIZE, tint="#ffffff") if icon_name else None
        if icon is not None:
            button.setIcon(icon)
            button.setIconSize(QSize(ICON_SIZE, ICON_SIZE))
        else:
            button.setText(fallback_text)
        label = QLabel(caption)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setStyleSheet(f"color: {theme.dialog.subtle}; font-size: 8pt;")
        column.addWidget(button, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addWidget(label)
        row.addLayout(column)
        return button, label

    def _show_only(self, *buttons):
        everything = (self.btn_mute, self.btn_share, self.btn_decline, self.btn_hangup, self.btn_accept, self.btn_close)
        captions = {
            self.btn_mute: self._cap_mute,
            self.btn_share: self._cap_share,
            self.btn_decline: self._cap_decline,
            self.btn_hangup: self._cap_hangup,
            self.btn_accept: self._cap_accept,
            self.btn_close: self._cap_close,
        }
        for button in everything:
            visible = button in buttons
            button.setVisible(visible)
            captions[button].setVisible(visible)

    def _set_buttons(self):
        state = self._state
        if state == "incoming":
            self._show_only(self.btn_decline, self.btn_accept)
        elif state in ("calling", "checking"):
            self._show_only(self.btn_hangup)
        elif state == "active":
            self._show_only(self.btn_mute, self.btn_share, self.btn_hangup)
        elif state == "ended":
            self._show_only(self.btn_close)
        else:
            self._show_only()

    # ------------------------------------------------------------------
    # Mode layar & screen sharing
    def set_local_sharing(self, active: bool, has_audio: bool = True):
        self._local_sharing = bool(active)
        self._local_share_has_audio = bool(has_audio)
        self.btn_share.blockSignals(True)
        self.btn_share.setChecked(self._local_sharing)
        self.btn_share.blockSignals(False)
        if self._local_sharing:
            self._cap_share.setText("Stop share")
            self.btn_share.setToolTip("Stop sharing your screen without ending the call")
            ic = self._share_icons[1]
            if ic is not None:
                self.btn_share.setIcon(ic)
                self.btn_share.setText("")
            else:
                self.btn_share.setIcon(icons.QIcon())
                self.btn_share.setText("Stop")
        else:
            self._cap_share.setText("Share screen")
            self.btn_share.setToolTip("Share screen")
            ic = self._share_icons[0]
            if ic is not None:
                self.btn_share.setIcon(ic)
                self.btn_share.setText("")
            else:
                self.btn_share.setIcon(icons.QIcon())
                self.btn_share.setText("Share")
            self.btn_mute_local_share_audio.blockSignals(True)
            self.btn_mute_local_share_audio.setChecked(False)
            self.btn_mute_local_share_audio.setText("Mute Share Audio")
            self.btn_mute_local_share_audio.blockSignals(False)
        self.btn_mute_local_share_audio.setVisible(self._local_sharing and self._local_share_has_audio)
        self._local_share_bar.setVisible(self._local_sharing and self._state == "active")

    def show_remote_screen(self, has_audio: bool = True):
        if self._state != "active":
            return
        self._remote_video_active = True
        self._voice_panel.hide()
        self._video_header.show()
        self.video_canvas.show()
        self._audio_mixer_bar.show()
        self.btn_mute_video.setVisible(True)
        self.slider_video_vol.setEnabled(bool(has_audio))
        self.btn_mute_video.setEnabled(bool(has_audio))
        self.setWindowTitle(f"Screen share - {self._name}")
        # Buka kunci ukuran agar jendela video bisa di-resize & maximize.
        self.setMinimumSize(VIDEO_MIN_SIZE)
        self.setMaximumSize(QSize(16777215, 16777215))
        if not self._is_fullscreen and (self.width() < VIDEO_MIN_SIZE.width() or self.height() < VIDEO_MIN_SIZE.height()):
            self.resize(VIDEO_DEFAULT_SIZE)
            self.place_on_screen()

    def hide_remote_screen(self):
        if not self._remote_video_active:
            return
        self._remote_video_active = False
        if self._is_fullscreen:
            self.toggle_fullscreen()
        self.video_canvas.clear_frame()
        self.video_canvas.hide()
        self._video_header.hide()
        self._audio_mixer_bar.hide()
        self._voice_panel.show()
        self.setWindowTitle(f"Voice call - {self._name}")
        self.setFixedSize(WINDOW_SIZE)
        self.place_on_screen()

    def toggle_fullscreen(self):
        if not self._remote_video_active:
            return
        if self._is_fullscreen:
            self._is_fullscreen = False
            self.btn_fullscreen.setText("Fullscreen")
            self.showNormal()
        else:
            self._is_fullscreen = True
            self.btn_fullscreen.setText("Exit Fullscreen")
            self.showFullScreen()

    def _on_share_clicked(self):
        # Jangan ubah state tombol sendiri sebelum controller mengonfirmasi start/stop.
        self.btn_share.blockSignals(True)
        self.btn_share.setChecked(self._local_sharing)
        self.btn_share.blockSignals(False)
        if self._local_sharing:
            self.stop_share_clicked.emit()
        else:
            self.share_clicked.emit()

    def _on_local_share_audio_muted(self, muted: bool):
        self.btn_mute_local_share_audio.setText("Share Audio Muted" if muted else "Mute Share Audio")
        self.local_share_audio_muted_toggled.emit(bool(muted))

    def _on_call_vol_changed(self, value: int):
        self.lbl_call_vol_pct.setText(f"{int(value)}%")
        self.call_volume_changed.emit(int(value))

    def _on_video_vol_changed(self, value: int):
        self.lbl_video_vol_pct.setText(f"{int(value)}%")
        self.video_volume_changed.emit(int(value))

    def _on_video_muted(self, muted: bool):
        self._video_muted = bool(muted)
        self.btn_mute_video.setText("Video Muted" if muted else "Mute Video")
        self.video_muted_toggled.emit(self._video_muted)

    # ------------------------------------------------------------------
    # Isi
    def set_avatar(self, pixmap):
        if pixmap is None or pixmap.isNull():
            pixmap = initial_avatar(self._name)
        self.lbl_avatar.setPixmap(round_pixmap(pixmap, AVATAR_SIZE))

    @property
    def state(self) -> str:
        return self._state

    def _go(self, state: str, status: str):
        self._state = state
        self._finished = state == "ended"
        if not self._finished:
            self._auto_close.stop()
        if state != "active":
            self.hide_remote_screen()
            self.set_local_sharing(False)
        self.lbl_status.setText(status)
        self.lbl_status.setStyleSheet(f"color: {theme.dialog.subtle}; font-size: 11pt;")
        self.lbl_warning.hide()
        self._set_buttons()

    def show_incoming(self):
        self._go("incoming", "Incoming voice call")

    def show_calling(self):
        self._go("calling", "Calling...")

    def show_checking(self):
        self._go("checking", "Checking the connection...")

    def show_active(self):
        self._go("active", format_duration(0))
        self._seconds = 0
        self.lbl_video_timer.setText(format_duration(0))
        self._ticker.start()

    def show_ended(self, text: str, warning: bool = False):
        self._ticker.stop()
        self._go("ended", "Call failed" if warning else text)
        if warning:
            self.lbl_status.setStyleSheet(f"color: {theme.status.failed}; font-size: 11pt; font-weight: bold;")
            self.lbl_warning.setText(text)
            self.lbl_warning.show()
        else:
            self._auto_close.start(AUTO_CLOSE_MS)

    @property
    def duration_seconds(self) -> int:
        return self._seconds

    def _tick(self):
        self._seconds += 1
        txt = format_duration(self._seconds)
        self.lbl_status.setText(txt)
        self.lbl_video_timer.setText(txt)

    def _on_mute_toggled(self, muted: bool):
        self._cap_mute.setText("Muted" if muted else "Mute")
        icon = self._mute_icons[1 if muted else 0]
        if icon is not None:
            self.btn_mute.setIcon(icon)
        self.mute_toggled.emit(muted)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self._is_fullscreen:
            self.toggle_fullscreen()
            event.accept()
            return
        super().keyPressEvent(event)

    # ------------------------------------------------------------------
    def place_on_screen(self):
        screen = QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.move(area.center().x() - self.width() // 2, area.top() + max(40, area.height() // 8))

    def closeEvent(self, event):
        if not self._finished:
            self._finished = True
            self._ticker.stop()
            if self._state == "incoming":
                self.decline_clicked.emit()
            elif self._state in ("calling", "checking", "active"):
                self.hangup_clicked.emit()
        self._auto_close.stop()
        super().closeEvent(event)
        self.deleteLater()

