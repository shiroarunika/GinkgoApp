"""Shared layout primitives, custom combos, background worker, and restart helper for Settings."""
import ctypes
import os
import subprocess
import sys

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QScrollArea, QSizePolicy, QStyle, QStyledItemDelegate,
    QStyleOptionViewItem, QVBoxLayout, QWidget,
)

from appearance import qfont, scrollbar_stylesheet, theme
from appearance import styles as _styles
from ui.components.toggle_switch import ToggleSwitch

AUDIO_BOX_WIDTH = 320
AUDIO_BOX_HEIGHT = 34
AUDIO_POPUP_MIN_WIDTH = 360
SOUND_ROLE_CUSTOM = Qt.ItemDataRole.UserRole + 1
SOUND_DELETE_ZONE = 30


def _windows_module_path() -> str:
    """Return the full path of the running Windows executable via Win32 API."""
    if os.name != "nt":
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetModuleFileNameW(None, buf, len(buf))
        if 0 < length < len(buf):
            return buf.value
    except Exception:
        pass
    return ""


def _build_restart_command() -> tuple[list[str], str]:
    """Return (command, cwd) for relaunching both dev scripts and packaged .exe builds."""
    extra_args = [arg for arg in sys.argv[1:] if arg != "--restarted"]
    onefile_bin = os.environ.get("NUITKA_ONEFILE_BINARY", "").strip()
    exe_name = os.path.basename(sys.executable or "").lower()
    argv0 = sys.argv[0] if sys.argv else ""
    is_packaged = (
        bool(getattr(sys, "frozen", False))
        or ("__compiled__" in globals())
        or bool(onefile_bin)
        or (argv0.lower().endswith(".exe") and exe_name not in ("python.exe", "pythonw.exe"))
    )

    if is_packaged:
        candidates = [
            onefile_bin,
            os.path.abspath(argv0) if argv0 else "",
            sys.executable,
            _windows_module_path(),
        ]
        exe_path = ""
        for cand in candidates:
            if cand and cand.lower().endswith(".exe") and os.path.isfile(cand):
                exe_path = os.path.abspath(cand)
                break
        if not exe_path:
            exe_path = os.path.abspath(onefile_bin or sys.executable or argv0)
        cwd = os.path.dirname(exe_path) or os.getcwd()
        return [exe_path] + extra_args + ["--restarted"], cwd

    script = os.path.abspath(argv0) if argv0 else ""
    cmd = [sys.executable]
    if script:
        cmd.append(script)
    cmd.extend(extra_args)
    cmd.append("--restarted")
    return cmd, os.getcwd()


def restart_application() -> bool:
    """Launch a fresh instance of the app and close all current windows."""
    command, cwd = _build_restart_command()
    env = os.environ.copy()
    env.pop("QT_SCALE_FACTOR", None)
    env.pop("NUITKA_ONEFILE_PARENT", None)
    env.pop("GINKGO_SETUP_MODE", None)

    kwargs = {"cwd": cwd, "env": env, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    try:
        subprocess.Popen(command, **kwargs)
    except OSError as exc:
        QMessageBox.critical(
            None,
            "Error",
            f"Failed to restart the application ({command[0]}):\n{exc}\n\nPlease close and reopen it manually.",
        )
        return False

    app = QApplication.instance()
    if app is not None:
        app.closeAllWindows()
        app.quit()
    return True


def _section_title(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("role", "section_title")
    lbl.setFont(qfont("SemiBold", 10))
    return lbl


def _hint_label(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("role", "hint")
    lbl.setFont(qfont("Italic", 8, italic=True))
    lbl.setWordWrap(True)
    return lbl


def _divider() -> QFrame:
    f = QFrame()
    f.setProperty("role", "divider")
    f.setFrameShape(QFrame.Shape.HLine)
    return f


def _centered_page_box(container: QWidget) -> QVBoxLayout:
    row = QHBoxLayout(container)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(0)
    row.addStretch(1)
    body = QWidget()
    body.setObjectName("pageScrollBody")
    body.setStyleSheet("QWidget#pageScrollBody { background: transparent; }")
    body.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    row.addWidget(body, stretch=3)
    row.addStretch(1)
    return QVBoxLayout(body)


def _configure_scroll_area(scroll: QScrollArea) -> None:
    """Reserve the vertical scrollbar gutter and hide its handle when no scrolling is needed."""
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    base_qss = "QScrollArea { background: transparent; border: none; }" + scrollbar_stylesheet()
    hidden_qss = base_qss + "\nQScrollBar::handle:vertical { background: transparent; }"
    scroll.setStyleSheet(hidden_qss)
    scroll._sb_visible = False

    def _sync_scrollbar(_lo: int, hi: int):
        want = hi > 0
        if want != scroll._sb_visible:
            scroll._sb_visible = want
            scroll.setStyleSheet(base_qss if want else hidden_qss)

    scroll.verticalScrollBar().rangeChanged.connect(_sync_scrollbar)
    scroll.viewport().setStyleSheet("QWidget#qt_scrollarea_viewport { background: transparent; }")


def _centered_scroll_page(page: QWidget) -> QVBoxLayout:
    outer = QVBoxLayout(page)
    outer.setContentsMargins(0, 0, 0, 0)
    scroll = QScrollArea()
    _configure_scroll_area(scroll)
    content = QWidget()
    content.setObjectName("pageScrollContent")
    content.setStyleSheet("QWidget#pageScrollContent { background: transparent; }")
    scroll.setWidget(content)
    outer.addWidget(scroll)
    return _centered_page_box(content)


def _switch_divider() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.Shape.NoFrame)
    f.setFixedHeight(1)
    f.setStyleSheet(f"background-color: {theme.border.divider}; border: none;")
    return f


def _switch_group(root: QVBoxLayout, titles: list[str], spacing: int = 4, vpad: int = 6) -> list[ToggleSwitch]:
    box = QWidget()
    box.setObjectName("switchGroup")
    box.setStyleSheet("QWidget#switchGroup { background: transparent; }")
    col = QVBoxLayout(box)
    col.setContentsMargins(0, 0, 0, 0)
    col.setSpacing(spacing)
    switches = []
    for idx, title in enumerate(titles):
        if idx > 0:
            col.addWidget(_switch_divider())
        row_w = QWidget()
        row_w.setObjectName("switchRow")
        row_w.setStyleSheet("QWidget#switchRow { background: transparent; }")
        row = QHBoxLayout(row_w)
        row.setContentsMargins(4, vpad, 4, vpad)
        row.setSpacing(10)
        label = _section_title(title)
        label.setStyleSheet("background: transparent;")
        label.setWordWrap(True)
        row.addWidget(label, stretch=1)
        sw = ToggleSwitch()
        row.addWidget(sw)
        col.addWidget(row_w)
        switches.append(sw)
    root.addWidget(box)
    return switches


def _begin_section(root: QVBoxLayout, title: str, add_divider: bool = True) -> QVBoxLayout:
    if add_divider:
        root.addWidget(_switch_divider())
    box = QWidget()
    box.setObjectName("settingSection")
    box.setStyleSheet("QWidget#settingSection { background: transparent; }")
    col = QVBoxLayout(box)
    col.setContentsMargins(4, 2, 4, 2)
    col.setSpacing(6)
    col.addWidget(_section_title(title))
    root.addWidget(box)
    return col


def make_scroll_pane() -> tuple[QScrollArea, QVBoxLayout]:
    scroll = QScrollArea()
    _configure_scroll_area(scroll)

    content = QWidget()
    content.setObjectName("settingsPaneContent")
    content.setStyleSheet("QWidget#settingsPaneContent { background: transparent; }")
    outer = QHBoxLayout(content)
    outer.setContentsMargins(28, 20, 28, 28)
    outer.setSpacing(0)

    body = QWidget()
    body.setObjectName("settingsPaneBody")
    body.setStyleSheet("QWidget#settingsPaneBody { background: transparent; }")
    body.setMaximumWidth(740)
    body.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    outer.addStretch(1)
    outer.addWidget(body, stretch=100)
    outer.addStretch(1)

    col = QVBoxLayout(body)
    col.setContentsMargins(0, 0, 0, 0)
    col.setSpacing(14)
    scroll.setWidget(content)
    return scroll, col


def make_android_card() -> QFrame:
    card = QFrame()
    card.setObjectName("androidCard")
    card.setStyleSheet(
        f"QFrame#androidCard {{ background-color: {theme.popup.background};"
        f" border: 1px solid {theme.border.divider}; border-radius: 14px; }}"
        " QLabel { background: transparent; }"
    )
    return card


def page_title(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setFont(qfont("Bold", 15))
    lbl.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
    return lbl


def small_button(text: str, kind: str = "normal") -> QPushButton:
    btn = QPushButton(text)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setStyleSheet(_styles.dialog_button(theme, kind, radius=8, padding="6px 14px"))
    return btn


def sync_switches(pairs):
    for sw, val in pairs:
        sw.blockSignals(True)
        sw.setChecked(bool(val))
        sw.blockSignals(False)


class _AudioCombo(QComboBox):
    """Flat-bordered audio device combo with elided label and painted down-arrow."""
    ARROW_AREA = 30

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        border = QColor(theme.dialog.input_border)
        ink = QColor(theme.text.primary)
        painter.setPen(QPen(border, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)

        text_rect = QRect(10, 0, self.width() - self.ARROW_AREA - 10, self.height())
        painter.setPen(ink)
        painter.setFont(self.font())
        elided = self.fontMetrics().elidedText(self.currentText(), Qt.TextElideMode.ElideRight, text_rect.width())
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)

        cx, cy = self.width() - self.ARROW_AREA / 2, self.height() / 2
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ink)
        painter.drawPolygon(QPolygonF([
            QPointF(cx - 4.5, cy - 2.5), QPointF(cx + 4.5, cy - 2.5), QPointF(cx, cy + 3.0),
        ]))


class _SoundItemDelegate(QStyledItemDelegate):
    """Draws a delete cross on the right side of custom imported sound items."""

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setHeight(max(size.height(), 26))
        return size

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        custom = bool(index.data(SOUND_ROLE_CUSTOM))
        if custom:
            opt.text = opt.fontMetrics.elidedText(
                opt.text, Qt.TextElideMode.ElideRight, max(10, opt.rect.width() - SOUND_DELETE_ZONE - 12)
            )
        widget = option.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)
        if custom:
            cx = opt.rect.right() - SOUND_DELETE_ZONE / 2
            cy = opt.rect.center().y()
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor(theme.text.secondary), 1.6))
            r = 4.0
            painter.drawLine(QPointF(cx - r, cy - r), QPointF(cx + r, cy + r))
            painter.drawLine(QPointF(cx - r, cy + r), QPointF(cx + r, cy - r))
            painter.restore()


class _SoundCombo(_AudioCombo):
    """Sound dropdown that emits `delete_requested(filename)` when a custom item's × is clicked."""
    delete_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setItemDelegate(_SoundItemDelegate(self))
        self.view().viewport().installEventFilter(self)

    def _delete_hit(self, event):
        view = self.view()
        pos = event.position().toPoint()
        index = view.indexAt(pos)
        if not index.isValid() or not index.data(SOUND_ROLE_CUSTOM):
            return None
        if pos.x() < view.visualRect(index).right() - SOUND_DELETE_ZONE:
            return None
        return index.data(Qt.ItemDataRole.UserRole)

    def eventFilter(self, obj, event):
        if obj is self.view().viewport() and event.type() in (
            QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease
        ):
            name = self._delete_hit(event)
            if name:
                if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                    self.hidePopup()
                    QTimer.singleShot(0, self, lambda n=name: self.delete_requested.emit(n))
                return True
        return super().eventFilter(obj, event)


class _NetJob(QThread):
    """Run blocking PowerShell network profile queries/changes off the GUI thread."""
    done = Signal(object, str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            result = self._fn()
        except Exception as exc:
            self.done.emit(None, str(exc))
            return
        self.done.emit(result, "")
