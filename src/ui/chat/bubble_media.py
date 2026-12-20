"""Widget & helper media (slider pesan suara) untuk ChatBubble."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QSlider, QStyle


class _SeekSlider(QSlider):
    """Slider posisi pesan suara: klik di mana saja pada jalurnya langsung melompat ke sana
    (QSlider biasa hanya melompat satu langkah halaman)."""

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            self.setValue(QStyle.sliderValueFromPosition(
                self.minimum(), self.maximum(), int(event.position().x()), max(1, self.width())))
        super().mousePressEvent(event)
