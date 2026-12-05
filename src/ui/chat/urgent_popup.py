"""Jendela Urgent Ping: muncul DI ATAS semua aplikasi Windows (bukan hanya di atas Ginkgo App),
karena sifatnya mendesak. Teks di tengah, tanpa emoji.

Jendela ini berdiri sendiri (tanpa induk): induk yang diminimalkan atau tersembunyi di tray
tidak ikut menyembunyikannya. Tidak modal, jadi tidak menahan event loop aplikasi.
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout

from appearance import qfont, theme

from .helpers import strip_emoji

URGENT_TITLE = "URGENT PING"
_open_windows = {}          # sender_id -> UrgentPingWindow (satu jendela per pengirim)


class UrgentPingWindow(QDialog):
    def __init__(self, sender_name: str, text: str):
        super().__init__(None)
        self.setWindowTitle("Urgent Ping")
        self.setWindowFlags(Qt.WindowType.Dialog
                            | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.WindowTitleHint
                            | Qt.WindowType.WindowCloseButtonHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setMinimumWidth(380)
        self.setStyleSheet(f"QDialog {{ background-color: {theme.dialog.background}; }}")
        self._count = 1

        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 24)
        layout.setSpacing(10)

        self._title = QLabel(URGENT_TITLE)
        self._title.setFont(qfont("Bold", 18))
        self._title.setStyleSheet(f"color: {theme.alert.urgent_background}; background: transparent;")
        self._sender = QLabel()
        self._sender.setFont(qfont("SemiBold", 12))
        self._sender.setStyleSheet(f"color: {theme.dialog.text}; background: transparent;")
        self._body = QLabel()
        self._body.setFont(qfont("Regular", 10))
        self._body.setStyleSheet(f"color: {theme.dialog.subtle}; background: transparent;")
        for lbl in (self._title, self._sender, self._body):
            lbl.setTextFormat(Qt.TextFormat.PlainText)     # nama dan teks berasal dari jaringan
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setWordWrap(True)
            layout.addWidget(lbl)

        self._ok = QPushButton("OK")
        self._ok.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ok.setDefault(True)
        self._ok.setStyleSheet(
            f"QPushButton {{ background-color: {theme.alert.urgent_background}; color: {theme.text.on_accent};"
            f" border: none; border-radius: 8px; padding: 9px 16px; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.alert.urgent_hover}; }}")
        self._ok.clicked.connect(self.close)
        layout.addSpacing(6)
        layout.addWidget(self._ok)

        self.update_content(sender_name, text)

    def update_content(self, sender_name: str, text: str, repeat: bool = False):
        if repeat:
            self._count += 1
        self._sender.setText(f"From {sender_name}" + (f"  (x{self._count})" if self._count > 1 else ""))
        self._body.setText(strip_emoji(text) or "")

    def bring_to_front(self):
        self.show()
        self.raise_()
        self.activateWindow()


def show_urgent_ping(sender_id: str, sender_name: str, text: str):
    """Tampilkan (atau segarkan) jendela urgent dari satu pengirim. Ping beruntun dari pengirim
    yang sama memperbarui jendela yang sudah ada, jadi tidak bisa membanjiri layar."""
    win = _open_windows.get(sender_id)
    if win is not None:
        try:
            win.update_content(sender_name, text, repeat=True)
            win.bring_to_front()
            return
        except RuntimeError:        # jendela sudah dihancurkan
            _open_windows.pop(sender_id, None)
    win = UrgentPingWindow(sender_name, text)
    _open_windows[sender_id] = win
    win.destroyed.connect(lambda *_: _open_windows.pop(sender_id, None))
    win.bring_to_front()
