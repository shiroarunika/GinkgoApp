"""ToggleSwitch: saklar on/off berbentuk sama dengan StepSlider (kapsul membungkus tuas bulat),
tanpa titik dan tanpa tulisan. Bisa diklik atau digeser;
keyboard: Spasi, panah kiri / kanan. Roda mouse diabaikan."""
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

from appearance import theme

WIDTH = 60
TRACK_TOP = 2
TRACK_HEIGHT = 28
HANDLE_RADIUS = 11
HEIGHT = TRACK_TOP * 2 + TRACK_HEIGHT
TRACK_Y = TRACK_TOP + TRACK_HEIGHT / 2
END_INSET = 1 + TRACK_HEIGHT / 2
DRAG_START = 4            # geseran (px) sebelum dianggap menggeser, bukan klik
HANDLE_ON_COLOR = "#ffffff"


class ToggleSwitch(QWidget):
    toggled = Signal(bool)        # hanya untuk perubahan dari user

    def __init__(self, parent=None):
        super().__init__(parent)
        self._checked = False
        self._shown = False       # posisi yang tampil (bisa beda selagi digeser)
        self._press_x = None
        self._dragged = False
        self._hovered = False
        self._keyboard_focus = False
        self.setFixedSize(WIDTH, HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool):
        """Atur dari program: tidak memancarkan `toggled`."""
        self._checked = self._shown = bool(checked)
        self.update()

    def _apply(self, checked: bool):
        changed = checked != self._checked
        self.setChecked(checked)
        if changed:
            self.toggled.emit(self._checked)

    # ------------------------------------------------------------------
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
            self._shown = x > self.width() / 2
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self._press_x is None:
            return super().mouseReleaseEvent(event)
        self._press_x = None
        if self._dragged:
            self._apply(event.position().x() > self.width() / 2)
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
        self._press_x = None
        self.setChecked(self._checked)    # geseran yang belum dilepas dibatalkan
        super().focusOutEvent(event)

    # ------------------------------------------------------------------
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.45)

        on = self._shown
        radius = TRACK_HEIGHT / 2

        # Kapsul pembungkus; terisi warna aksen saat On
        if self._keyboard_focus and self.hasFocus() and self.isEnabled():
            border = theme.text.primary
        elif self._hovered and self.isEnabled():
            border = theme.text.secondary
        else:
            border = theme.dialog.input_border
        if on:
            fill = theme.dialog_button.primary_hover if (self._hovered and self.isEnabled()) else theme.dialog.input_focus
        else:
            fill = theme.settings_button.hover if (self._hovered and self.isEnabled()) else theme.dialog.input_background
        p.setPen(QPen(QColor(border), 1))
        p.setBrush(QColor(fill))
        p.drawRoundedRect(QRectF(0.5, TRACK_TOP + 0.5, self.width() - 1, TRACK_HEIGHT - 1),
                          radius - 0.5, radius - 0.5)

        # Tuas
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(HANDLE_ON_COLOR if on else theme.text.muted))
        x = self.width() - END_INSET if on else END_INSET
        p.drawEllipse(QPointF(x, TRACK_Y), HANDLE_RADIUS, HANDLE_RADIUS)
        p.end()
