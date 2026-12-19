"""Jendela telepon ala WhatsApp Desktop: foto, nama, status, dan tombol bulat di bawah.

Satu jendela untuk semua tahap panggilan, tampilannya berganti lewat show_*:
  show_incoming()  panggilan masuk      [Decline] [Accept]
  show_calling()   memanggil            [End]
  show_checking()  tes jaringan 1 detik [End]
  show_active()    tersambung + durasi  [Mute] [End]
  show_ended()     selesai / gagal      peringatan + [Close] (tertutup sendiri bila bukan peringatan)

Ikon: assets/icons/phone.png (Accept) dan assets/icons/close_phone.png (Decline / End), diberi warna putih
di atas lingkaran berwarna. Bila file ikon belum ada, tombol memakai teks cadangan.
Menutup jendela dengan tombol X sama dengan menolak / mengakhiri panggilan.
"""
from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget)

from appearance import theme
from utils import icons

from .helpers import round_pixmap

AVATAR_SIZE = 120
BUTTON_SIZE = 60
ICON_SIZE = 28
WINDOW_SIZE = QSize(340, 480)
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

    def __init__(self, name: str, avatar: QPixmap = None, parent=None):
        super().__init__(parent)
        self._name = name
        self._state = "idle"
        self._finished = False
        self._seconds = 0
        self.setWindowTitle(f"Voice call - {name}")
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowCloseButtonHint)
        self.setFixedSize(WINDOW_SIZE)
        self.setObjectName("callWindow")
        self.setStyleSheet(
            f"#callWindow {{ background-color: {theme.dialog.background}; }}"
            " #callWindow QLabel { background-color: transparent; }"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(6)

        self.lbl_secure = QLabel("End-to-end encrypted")
        self.lbl_secure.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_secure.setStyleSheet(f"color: {theme.dialog.subtle}; font-size: 8pt;")
        root.addWidget(self.lbl_secure)
        root.addStretch(2)

        self.lbl_avatar = QLabel()
        self.lbl_avatar.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        self.set_avatar(avatar)
        root.addWidget(self.lbl_avatar, 0, Qt.AlignmentFlag.AlignHCenter)
        root.addSpacing(10)

        self.lbl_name = QLabel(name)
        self.lbl_name.setTextFormat(Qt.TextFormat.PlainText)        # nama berasal dari jaringan
        self.lbl_name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_name.setWordWrap(True)
        self.lbl_name.setStyleSheet(f"color: {theme.dialog.text}; font-size: 18pt; font-weight: bold;")
        root.addWidget(self.lbl_name)

        self.lbl_status = QLabel("")
        self.lbl_status.setTextFormat(Qt.TextFormat.PlainText)      # bisa memuat nama peer dari jaringan
        self.lbl_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_status.setStyleSheet(f"color: {theme.dialog.subtle}; font-size: 11pt;")
        root.addWidget(self.lbl_status)

        self.lbl_warning = QLabel("")
        self.lbl_warning.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_warning.setWordWrap(True)
        self.lbl_warning.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_warning.setStyleSheet(f"color: {theme.status.failed}; font-size: 9pt; font-weight: bold;")
        self.lbl_warning.hide()
        root.addWidget(self.lbl_warning)
        root.addStretch(3)

        row = QHBoxLayout()
        row.setSpacing(26)
        row.addStretch(1)
        self.btn_mute, self._cap_mute = self._add_button(row, "mic", "Mute", "Mute", self._neutral_style())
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
        # Aktif = lingkaran terang, jadi ikonnya dibuat gelap supaya tetap terlihat.
        self._mute_icons = (icons.icon("mic", ICON_SIZE, tint="#ffffff"),
                            icons.icon("mic", ICON_SIZE, tint=theme.window.background))
        self.btn_mute.toggled.connect(self._on_mute_toggled)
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
        """Tombol bulat + keterangan di bawahnya; kembali (tombol, keterangan). Ikon putih, atau teks bila
        file ikon belum ada."""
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
        everything = (self.btn_mute, self.btn_decline, self.btn_hangup, self.btn_accept, self.btn_close)
        captions = {self.btn_mute: self._cap_mute, self.btn_decline: self._cap_decline,
                    self.btn_hangup: self._cap_hangup, self.btn_accept: self._cap_accept,
                    self.btn_close: self._cap_close}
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
            self._show_only(self.btn_mute, self.btn_hangup)
        elif state == "ended":
            self._show_only(self.btn_close)
        else:
            self._show_only()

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
        self._ticker.start()

    def show_ended(self, text: str, warning: bool = False):
        """Akhir panggilan. Peringatan (jaringan buruk, tidak aman, putus) tetap tampil sampai ditutup;
        akhir biasa (ditolak, tidak dijawab, selesai) menutup sendiri."""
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
        self.lbl_status.setText(format_duration(self._seconds))

    def _on_mute_toggled(self, muted: bool):
        self._cap_mute.setText("Muted" if muted else "Mute")
        icon = self._mute_icons[1 if muted else 0]
        if icon is not None:
            self.btn_mute.setIcon(icon)
        self.mute_toggled.emit(muted)

    # ------------------------------------------------------------------
    def place_on_screen(self):
        """Tengah layar bagian atas, seperti jendela panggilan di aplikasi pesan."""
        screen = QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.move(area.center().x() - self.width() // 2, area.top() + max(40, area.height() // 8))

    def closeEvent(self, event):
        """Menutup lewat X = menolak (panggilan masuk) atau mengakhiri (lainnya)."""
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
