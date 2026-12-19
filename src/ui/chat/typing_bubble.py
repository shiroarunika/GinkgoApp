"""Bubble sementara "Typing" ala Instagram: avatar lawan + bubble berisi teks yang berputar
"Typing" -> "Typing." -> "Typing.." -> "Typing..." lalu ulang. Bukan pesan: tidak masuk histori."""
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from appearance import theme, qfont

from .helpers import AVATAR_SIZE

FRAMES = ("Typing", "Typing.", "Typing..", "Typing...")
FRAME_MS = 400


class TypingBubble(QWidget):
    def __init__(self, avatar_pixmap=None, parent=None):
        super().__init__(parent)
        self._i = 0
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("background: transparent;")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 2, 0, 2)
        row.setSpacing(6)

        avatar = QLabel()
        avatar.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        if avatar_pixmap is not None:
            avatar.setPixmap(avatar_pixmap)
        row.addWidget(avatar)

        bg, _ = theme.bubble_colors(False)
        frame = QFrame()
        frame.setStyleSheet(f"QFrame {{ background-color: {bg}; border-radius: 12px; }}")
        inner = QVBoxLayout(frame)
        inner.setContentsMargins(12, 8, 12, 8)
        self._label = QLabel(FRAMES[0])
        self._label.setFont(qfont("Italic", 9, italic=True))
        self._label.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        # Lebar tetap sebesar teks terpanjang supaya bubble tidak "bergetar" tiap frame.
        self._label.setFixedWidth(self._label.fontMetrics().horizontalAdvance(FRAMES[-1]) + 4)
        inner.addWidget(self._label)
        row.addWidget(frame)
        row.addStretch(1)

        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self):
        self._i = (self._i + 1) % len(FRAMES)
        self._label.setText(FRAMES[self._i])
