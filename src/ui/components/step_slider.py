"""StepSlider: slider beberapa titik yang selalu menempel (snap) ke salah satu titik. Bentuknya
kapsul ala Android yang membungkus tuas bulat; di bawahnya hanya tulisan pilihan yang sedang aktif.

Pilihan baru diumumkan lewat `committed(index)` HANYA saat tombol mouse / keyboard dilepas, jadi
menggeser melewati titik lain tidak langsung menerapkannya. Roda mouse sengaja diabaikan supaya
men-scroll halaman tidak mengubah pilihan."""
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

from appearance import qfont, theme

WIDTH = 200
TRACK_TOP = 2
TRACK_HEIGHT = 28         # kapsul pembungkus tuas
HANDLE_RADIUS = 11        # lebih kecil dari setengah tinggi kapsul, jadi ada jarak di sekelilingnya
DOT_RADIUS = 2.5
LABEL_TOP = TRACK_TOP + TRACK_HEIGHT + 4
LABEL_HEIGHT = 20
HEIGHT = LABEL_TOP + LABEL_HEIGHT
TRACK_Y = TRACK_TOP + TRACK_HEIGHT / 2
END_INSET = 1 + TRACK_HEIGHT / 2     # pusat tuas di ujung = pusat lengkungan kapsul
HANDLE_COLOR = "#ffffff"


class StepSlider(QWidget):
    committed = Signal(int)

    def __init__(self, labels, parent=None):
        super().__init__(parent)
        self._labels = list(labels)
        self._index = 0            # posisi yang tampil
        self._committed = 0        # posisi yang sudah diterapkan
        self._dragging = False
        self._keyboard_focus = False   # garis fokus hanya untuk navigasi keyboard (Tab)
        self.setFixedSize(WIDTH, HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def index(self) -> int:
        return self._index

    def set_index(self, index: int):
        """Atur dari program: tidak memancarkan `committed`."""
        self._committed = self._clamp(index)
        self._show(self._committed)

    # ------------------------------------------------------------------
    def _clamp(self, index: int) -> int:
        return max(0, min(len(self._labels) - 1, index))

    def _x_of(self, index: int) -> float:
        span = self.width() - 2 * END_INSET
        return END_INSET + span * index / max(1, len(self._labels) - 1)

    def _index_at(self, x: float) -> int:
        return min(range(len(self._labels)), key=lambda i: abs(self._x_of(i) - x))

    def _show(self, index: int):
        self._index = self._clamp(index)
        self.update()

    def _commit(self):
        if self._index != self._committed:
            self._committed = self._index
            self.committed.emit(self._index)

    # ------------------------------------------------------------------
    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        self._dragging = True
        self._show(self._index_at(event.position().x()))

    def mouseMoveEvent(self, event):
        if self._dragging:
            self._show(self._index_at(event.position().x()))

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or not self._dragging:
            return super().mouseReleaseEvent(event)
        self._dragging = False
        self._show(self._index_at(event.position().x()))
        self._commit()

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Down):
            self._show(self._index - 1)
        elif key in (Qt.Key.Key_Right, Qt.Key.Key_Up):
            self._show(self._index + 1)
        elif key == Qt.Key.Key_Home:
            self._show(0)
        elif key == Qt.Key.Key_End:
            self._show(len(self._labels) - 1)
        else:
            super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if not event.isAutoRepeat() and event.key() in (
                Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down,
                Qt.Key.Key_Home, Qt.Key.Key_End):
            self._commit()
        else:
            super().keyReleaseEvent(event)

    def focusInEvent(self, event):
        self._keyboard_focus = event.reason() in (Qt.FocusReason.TabFocusReason,
                                                  Qt.FocusReason.BacktabFocusReason)
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self._dragging = False
        self._show(self._committed)     # pilihan yang belum dilepas dibatalkan
        super().focusOutEvent(event)

    # ------------------------------------------------------------------
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        accent = QColor(theme.dialog.input_focus)
        current = self._x_of(self._index)
        radius = TRACK_HEIGHT / 2

        # Kapsul pembungkus
        border = theme.text.primary if self._keyboard_focus and self.hasFocus() else theme.dialog.input_border
        p.setPen(QPen(QColor(border), 1))
        p.setBrush(QColor(theme.dialog.input_background))
        p.drawRoundedRect(QRectF(0.5, TRACK_TOP + 0.5, self.width() - 1, TRACK_HEIGHT - 1),
                          radius - 0.5, radius - 0.5)
        # Bagian terisi: dari ujung kiri sampai membungkus tuas
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(accent)
        p.drawRoundedRect(QRectF(1, TRACK_TOP + 1, current + radius - 1, TRACK_HEIGHT - 2),
                          radius - 1, radius - 1)

        # Titik snap
        for i in range(len(self._labels)):
            p.setBrush(QColor(HANDLE_COLOR if i < self._index else theme.text.muted))
            p.drawEllipse(QPointF(self._x_of(i), TRACK_Y), DOT_RADIUS, DOT_RADIUS)

        # Tuas
        p.setBrush(QColor(HANDLE_COLOR))
        p.drawEllipse(QPointF(current, TRACK_Y), HANDLE_RADIUS, HANDLE_RADIUS)

        # Hanya tulisan pilihan yang sedang aktif
        p.setFont(qfont("Bold", 9))
        p.setPen(QColor(theme.text.primary))
        p.drawText(QRectF(0, LABEL_TOP, self.width(), LABEL_HEIGHT), Qt.AlignmentFlag.AlignCenter,
                   self._labels[self._index])
        p.end()
