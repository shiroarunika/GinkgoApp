from PySide6.QtCore import QEasingCurve, QPointF, QRectF, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

from appearance import qfont, theme
from config import reader as configreader

WIDTH = 200
TRACK_TOP = 2
TRACK_HEIGHT = 28
HANDLE_RADIUS = 11
DOT_RADIUS = 2.5
LABEL_TOP = TRACK_TOP + TRACK_HEIGHT + 4
LABEL_HEIGHT = 20
HEIGHT = LABEL_TOP + LABEL_HEIGHT
TRACK_Y = TRACK_TOP + TRACK_HEIGHT / 2
END_INSET = 1 + TRACK_HEIGHT / 2
HANDLE_COLOR = "#ffffff"
ANIM_DURATION_MS = 190


class StepSlider(QWidget):
    committed = Signal(int)

    def __init__(self, labels, parent=None):
        super().__init__(parent)
        self._labels = list(labels)
        self._index = 0
        self._committed = 0
        self._dragging = False
        self._keyboard_focus = False
        self.setFixedSize(WIDTH, HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._knob_x = self._x_of(0)
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(ANIM_DURATION_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._anim.valueChanged.connect(self._on_anim_value)

    def _on_anim_value(self, value):
        self._knob_x = float(value)
        self.update()

    def _animate_to(self, target_x: float):
        self._anim.stop()
        if configreader.remove_animations or abs(self._knob_x - target_x) < 0.5:
            self._knob_x = target_x
            self.update()
            return
        self._anim.setStartValue(self._knob_x)
        self._anim.setEndValue(target_x)
        self._anim.start()

    def set_index(self, index: int):
        self._anim.stop()
        self._committed = self._clamp(index)
        self._show(self._committed, animate=False)

    def _clamp(self, index: int) -> int:
        return max(0, min(len(self._labels) - 1, index))

    def _x_of(self, index: int) -> float:
        span = self.width() - 2 * END_INSET
        return END_INSET + span * index / max(1, len(self._labels) - 1)

    def _index_at(self, x: float) -> int:
        return min(range(len(self._labels)), key=lambda i: abs(self._x_of(i) - x))

    def _show(self, index: int, animate: bool = True):
        self._index = self._clamp(index)
        target_x = self._x_of(self._index)
        if animate:
            self._animate_to(target_x)
        else:
            self._anim.stop()
            self._knob_x = target_x
            self.update()

    def _commit(self):
        if self._index != self._committed:
            self._committed = self._index
            self.committed.emit(self._index)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        self._dragging = True
        self._show(self._index_at(event.position().x()), animate=True)

    def mouseMoveEvent(self, event):
        if self._dragging:
            self._anim.stop()
            x = max(END_INSET, min(self.width() - END_INSET, float(event.position().x())))
            self._knob_x = x
            self._index = self._index_at(x)
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or not self._dragging:
            return super().mouseReleaseEvent(event)
        self._dragging = False
        self._show(self._index_at(event.position().x()), animate=True)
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
        self._show(self._committed)
        super().focusOutEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        accent = QColor(theme.dialog.input_focus)
        current = self._knob_x
        radius = TRACK_HEIGHT / 2

        border = theme.text.primary if self._keyboard_focus and self.hasFocus() else theme.dialog.input_border
        p.setPen(QPen(QColor(border), 1))
        p.setBrush(QColor(theme.dialog.input_background))
        p.drawRoundedRect(QRectF(0.5, TRACK_TOP + 0.5, self.width() - 1, TRACK_HEIGHT - 1),
                          radius - 0.5, radius - 0.5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(accent)
        p.drawRoundedRect(QRectF(1, TRACK_TOP + 1, current + radius - 1, TRACK_HEIGHT - 2),
                          radius - 1, radius - 1)

        for i in range(len(self._labels)):
            dot_x = self._x_of(i)
            p.setBrush(QColor(HANDLE_COLOR if dot_x < current - 1 else theme.text.muted))
            p.drawEllipse(QPointF(dot_x, TRACK_Y), DOT_RADIUS, DOT_RADIUS)

        p.setBrush(QColor(HANDLE_COLOR))
        p.drawEllipse(QPointF(current, TRACK_Y), HANDLE_RADIUS, HANDLE_RADIUS)

        p.setFont(qfont("Bold", 9))
        p.setPen(QColor(theme.text.primary))
        p.drawText(QRectF(0, LABEL_TOP, self.width(), LABEL_HEIGHT), Qt.AlignmentFlag.AlignCenter,
                   self._labels[self._index])
        p.end()
