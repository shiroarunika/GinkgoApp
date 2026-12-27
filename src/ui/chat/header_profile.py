from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QWidget

from appearance import theme


class HeaderProfileArea(QWidget):
    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("headerProfile")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.body = QHBoxLayout(self)
        self.body.setContentsMargins(8, 4, 14, 4)
        self._clickable = False
        self.setProperty("pressed", False)
        self.setStyleSheet(self._base_qss())

    @staticmethod
    def _base_qss() -> str:
        return "QWidget#headerProfile { background-color: transparent; border-radius: 10px; }"

    @staticmethod
    def _interactive_qss() -> str:
        return (
            f"QWidget#headerProfile:hover {{ background-color: {theme.topbar.hover}; }}"
            f"QWidget#headerProfile[pressed=\"true\"] {{ background-color: {theme.topbar.pressed}; }}"
        )

    def set_clickable(self, on: bool):
        self._clickable = on
        if not on and self.property("pressed"):
            self.setProperty("pressed", False)
            self.style().unpolish(self)
            self.style().polish(self)
        self.setCursor(Qt.CursorShape.PointingHandCursor if on else Qt.CursorShape.ArrowCursor)
        self.setStyleSheet(self._base_qss() + (self._interactive_qss() if on else ""))

    def mousePressEvent(self, event):
        if self._clickable and event.button() == Qt.MouseButton.LeftButton:
            self.setProperty("pressed", True)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self.property("pressed"):
            self.setProperty("pressed", False)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()
        if (self._clickable and event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.clicked.emit()
        super().mouseReleaseEvent(event)
