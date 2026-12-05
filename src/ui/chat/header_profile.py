"""Area profil di header chat: foto + nama + status sebagai satu tombol kecil."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QWidget


class HeaderProfileArea(QWidget):
    """Hanya area di sekitar foto, nama, dan status yang bisa diklik untuk membuka profil, bukan
    seluruh header. Lebarnya mengikuti isi (nama panjang -> area melebar) dan sedikit lebih besar
    dari isinya (padding) supaya mudah diklik. Sorotan tipis muncul saat kursor di atasnya.

    Foto dan teks dimasukkan ke `body` (QHBoxLayout) oleh pembuat header."""
    clicked = Signal()

    # Latar transparan eksplisit (tanpa ini Qt mengecat warna palet di belakang area); sorotan
    # hanya ada saat kursor di atasnya dan area bisa diklik.
    _BASE_QSS = "QWidget#headerProfile { background-color: transparent; border-radius: 10px; }"
    _HOVER_QSS = "QWidget#headerProfile:hover { background-color: rgba(128, 128, 128, 40); }"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("headerProfile")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.body = QHBoxLayout(self)
        self.body.setContentsMargins(8, 4, 14, 4)
        self._clickable = False
        self.setStyleSheet(self._BASE_QSS)

    def set_clickable(self, on: bool):
        """Hanya chat grup dan pribadi yang punya profil; broadcast tidak."""
        self._clickable = on
        self.setCursor(Qt.CursorShape.PointingHandCursor if on else Qt.CursorShape.ArrowCursor)
        self.setStyleSheet(self._BASE_QSS + (self._HOVER_QSS if on else ""))

    def mouseReleaseEvent(self, event):
        if (self._clickable and event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.clicked.emit()
        super().mouseReleaseEvent(event)
