"""Status pesan di bubble: teks + ikon di sebelah kanannya (Sending / Sent / Failed)."""
from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

from utils import icons as icons
from appearance import theme, qfont

STATUS_TEXT = {"pending": "Sending...", "delivered": "Sent", "failed": "Failed"}
STATUS_ICON = {"pending": "sending", "delivered": "Sent", "failed": "failed"}
ICON_SIZE = 12


class StatusIndicator(QWidget):
    def __init__(self, status: str, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(3)
        self._text = QLabel()
        self._text.setFont(qfont("Regular", 7))
        self._icon = QLabel()
        self._icon.setFixedSize(ICON_SIZE, ICON_SIZE)
        lay.addWidget(self._text)
        lay.addWidget(self._icon)
        self.set_status(status)

    def set_status(self, status: str):
        label = STATUS_TEXT.get(status, "")
        self.setToolTip(label)
        pm = icons.pixmap(STATUS_ICON.get(status, ""), ICON_SIZE) if status in STATUS_ICON else None
        if pm is not None:      # warna asli ikon dipertahankan (tanpa tint); hanya tampilkan ikon
            self._text.clear()
            self._text.hide()
            self._icon.setPixmap(pm)
            self._icon.show()
        else:
            color = {"pending": theme.status.pending, "delivered": theme.status.delivered,
                     "failed": theme.status.failed}.get(status, theme.text.primary)
            self._text.setText(label)
            self._text.setStyleSheet(f"color: {color}; background: transparent;")
            self._text.show()
            self._icon.clear()
            self._icon.hide()
