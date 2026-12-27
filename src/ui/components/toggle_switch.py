from PySide6.QtCore import QEasingCurve, QPointF, QRectF, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

from appearance import theme
from config import reader as configreader

WIDTH = 48
TRACK_TOP = 2
TRACK_HEIGHT = 23
HANDLE_RADIUS = 7.5
HEIGHT = TRACK_TOP * 2 + TRACK_HEIGHT
TRACK_Y = TRACK_TOP + TRACK_HEIGHT / 2
END_INSET = 0.5 + TRACK_HEIGHT / 2
DRAG_START = 4
HANDLE_ON_COLOR = "#ffffff"
ANIM_DURATION_MS = 80


def _lerp_color(c1: QColor, c2: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, float(t)))
    return QColor(
        round(c1.red() + (c2.red() - c1.red()) * t),
        round(c1.green() + (c2.green() - c1.green()) * t),
        round(c1.blue() + (c2.blue() - c1.blue()) * t),
        round(c1.alpha() + (c2.alpha() - c1.alpha()) * t),
    )


class ToggleSwitch(QWidget):
    toggled = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._checked = False
        self._shown = False
        self._pos = 0.0
        self._press_x = None
        self._dragged = False
        self._hovered = False
        self._keyboard_focus = False
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(ANIM_DURATION_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._anim.valueChanged.connect(self._on_anim_value)
        self.setFixedSize(WIDTH, HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def _on_anim_value(self, value):
        self._pos = float(value)
        self.update()

    def _animate_to(self, target: float):
        target = 1.0 if target >= 0.5 else 0.0
        self._anim.stop()
        if configreader.remove_animations or abs(self._pos - target) < 1e-3:
            self._pos = target
            self.update()
            return
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(target)
        self._anim.start()

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool):
        self._anim.stop()
        self._checked = self._shown = bool(checked)
        self._pos = 1.0 if self._checked else 0.0
        self.update()

    def _apply(self, checked: bool):
        checked = bool(checked)
        changed = checked != self._checked
        self._checked = self._shown = checked
        self._animate_to(1.0 if checked else 0.0)
        if changed:
            self.toggled.emit(self._checked)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        self._press_x = event.position().x()
        self._dragged = False

    def mouseMoveEvent(self, event):
        if self._press_x is None:
            return
        x = event.position().x()
        if self._dragged or abs(x - self._press_x) >= DRAG_START:
            self._dragged = True
            self._anim.stop()
            span = max(1.0, self.width() - 2 * END_INSET)
            self._pos = max(0.0, min(1.0, (x - END_INSET) / span))
            self._shown = self._pos >= 0.5
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self._press_x is None:
            return super().mouseReleaseEvent(event)
        self._press_x = None
        if self._dragged:
            self._apply(self._pos >= 0.5)
        elif self.rect().contains(event.position().toPoint()):
            self._apply(not self._checked)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._apply(not self._checked)
        elif key == Qt.Key.Key_Left:
            self._apply(False)
        elif key == Qt.Key.Key_Right:
            self._apply(True)
        else:
            super().keyPressEvent(event)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def focusInEvent(self, event):
        self._keyboard_focus = event.reason() in (Qt.FocusReason.TabFocusReason,
                                                  Qt.FocusReason.BacktabFocusReason)
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        if self._press_x is not None:
            self._press_x = None
            self._dragged = False
            self._shown = self._checked
            self._animate_to(1.0 if self._checked else 0.0)
        super().focusOutEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.45)

        t = self._pos
        radius = TRACK_HEIGHT / 2

        if self._keyboard_focus and self.hasFocus() and self.isEnabled():
            border = theme.text.primary
        elif self._hovered and self.isEnabled():
            border = theme.text.secondary
        else:
            border = theme.dialog.input_border
        off_fill = QColor(theme.settings_button.hover if (self._hovered and self.isEnabled()) else theme.dialog.input_background)
        on_fill = QColor(theme.dialog_button.primary_hover if (self._hovered and self.isEnabled()) else theme.dialog.input_focus)
        p.setPen(QPen(QColor(border), 1))
        p.setBrush(_lerp_color(off_fill, on_fill, t))
        p.drawRoundedRect(QRectF(0.5, TRACK_TOP + 0.5, self.width() - 1, TRACK_HEIGHT - 1),
                          radius - 0.5, radius - 0.5)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(_lerp_color(QColor(theme.text.muted), QColor(HANDLE_ON_COLOR), t))
        x = END_INSET + (self.width() - 2 * END_INSET) * t
        p.drawEllipse(QPointF(x, TRACK_Y), HANDLE_RADIUS, HANDLE_RADIUS)
        p.end()
