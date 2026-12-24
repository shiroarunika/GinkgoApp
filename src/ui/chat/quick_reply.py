"""Floating quick-reply chat window and right-click urgent send popup."""
import weakref

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QRect, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from appearance import qfont, scrollbar_stylesheet, theme
from utils import icons

CARD_WIDTH = 360
SHADOW_MARGIN = 16
WINDOW_WIDTH = CARD_WIDTH + SHADOW_MARGIN * 2
MIN_CARD_WIDTH = 280
MIN_CARD_HEIGHT = 148
MAX_CARD_HEIGHT = 400
RESIZE_MARGIN = 8
MAX_BUBBLE_WIDTH = 255
AVATAR_PX = 36
CASCADE_STEP = 28

_open_windows: dict[str, "QuickReplyWindow"] = {}

class UrgentSendPopup(QWidget):
    """Floating circular orange send button shown above the main send button on right-click."""
    urgent_send_clicked = Signal()
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.Popup
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(0)

        self.btn_urgent = QPushButton()
        self.btn_urgent.setFixedSize(40, 40)
        self.btn_urgent.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_urgent.setToolTip("Send urgent message")
        ic = icons.icon("send", 18, tint=theme.text.on_accent)
        if ic is not None:
            self.btn_urgent.setIcon(ic)
            self.btn_urgent.setIconSize(QSize(18, 18))
        else:
            self.btn_urgent.setText("📤")
        self.btn_urgent.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.urgent_send_background};"
            f" color: {theme.text.on_accent}; border-radius: 20px; border: none; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.urgent_send_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.urgent_send_pressed}; }}"
        )
        shadow = QGraphicsDropShadowEffect(self.btn_urgent)
        shadow.setBlurRadius(14)
        shadow.setOffset(0, 3)
        shadow.setColor(QColor(0, 0, 0, 110))
        self.btn_urgent.setGraphicsEffect(shadow)
        self.btn_urgent.clicked.connect(self._on_clicked)
        outer.addWidget(self.btn_urgent)
        self.adjustSize()

    def _on_clicked(self):
        self.hide()
        self.urgent_send_clicked.emit()

    def show_above(self, anchor_widget: QWidget):
        """Position the popup horizontally centered above `anchor_widget` outside the message box."""
        self.adjustSize()
        anchor_top_left = anchor_widget.mapToGlobal(QPoint(0, 0))
        cx = anchor_top_left.x() + (anchor_widget.width() - self.width()) // 2
        cy = anchor_top_left.y() - self.height() - 2

        screen = QGuiApplication.screenAt(anchor_top_left) or QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            cx = max(avail.left(), min(cx, avail.right() - self.width() + 1))
            cy = max(avail.top(), min(cy, avail.bottom() - self.height() + 1))

        self.move(cx, cy)
        self.show()


class _DraggableHeader(QWidget):
    """Header widget that allows dragging its parent QuickReplyWindow across the screen."""

    def __init__(self, target_window: QWidget, parent=None):
        super().__init__(parent)
        self._target_window = weakref.ref(target_window)
        self._drag_offset = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            win = self._target_window()
            if win is not None:
                self._drag_offset = event.globalPosition().toPoint() - win.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            win = self._target_window()
            if win is not None:
                win.move(event.globalPosition().toPoint() - self._drag_offset)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
            event.accept()
            return
        super().mouseReleaseEvent(event)


class QuickReplyWindow(QWidget):
    """Frameless always-on-top floating quick-reply card for a single personal peer."""

    reply_sent = Signal(str, str)          # peer_id, text
    maximize_requested = Signal(str)       # peer_id
    closed = Signal(str)                   # peer_id

    def __init__(
        self,
        peer_id: str,
        peer_name: str,
        peer_ip: str = "",
        avatar_pixmap: QPixmap = None,
        initial_text: str = None,
    ):
        super().__init__(None)
        self.peer_id = peer_id
        self.peer_name = peer_name or ""
        self._height_anim = None
        self._resizing_edges = None
        self._resize_start_pos = None
        self._resize_start_geom = None

        self.setWindowTitle(peer_name or "Quick Reply")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setMinimumSize(MIN_CARD_WIDTH + SHADOW_MARGIN * 2, MIN_CARD_HEIGHT + SHADOW_MARGIN * 2)
        self.setMouseTracking(True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SHADOW_MARGIN, SHADOW_MARGIN, SHADOW_MARGIN, SHADOW_MARGIN)
        outer.setSpacing(0)

        self.card = QFrame()
        self.card.setObjectName("quickReplyCard")
        self.card.setMouseTracking(True)
        self.card.installEventFilter(self)
        self.card.setStyleSheet(
            f"QFrame#quickReplyCard {{"
            f" background-color: {theme.window.background};"
            f" border: 1px solid {theme.border.default};"
            f" border-radius: 16px;"
            f"}}"
        )
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(24)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 110))
        self.card.setGraphicsEffect(shadow)
        outer.addWidget(self.card)

        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        # --- Header ---
        self.header = _DraggableHeader(self)
        self.header.setObjectName("quickReplyHeader")
        self.header.setStyleSheet("background: transparent;")
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(14, 12, 10, 10)
        header_layout.setSpacing(10)

        self.avatar_label = QLabel()
        self.avatar_label.setFixedSize(AVATAR_PX, AVATAR_PX)
        self.avatar_label.setStyleSheet("background: transparent;")
        self.set_avatar(avatar_pixmap)
        header_layout.addWidget(self.avatar_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.name_label = QLabel(peer_name or peer_id)
        self.name_label.setTextFormat(Qt.TextFormat.PlainText)
        self.name_label.setFont(qfont("SemiBold", 10))
        self.name_label.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        self.name_label.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        header_layout.addWidget(self.name_label, 1, Qt.AlignmentFlag.AlignVCenter)

        btn_style = (
            f"QPushButton {{ background: transparent; border: none; border-radius: 6px; padding: 0; }}"
            f"QPushButton:hover {{ background-color: {theme.topbar.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.topbar.pressed}; }}"
        )
        self.btn_maximize = QPushButton()
        self.btn_maximize.setFixedSize(28, 28)
        self.btn_maximize.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_maximize.setToolTip("Open in Ginkgo App")
        self.btn_maximize.setStyleSheet(btn_style)
        max_ic = icons.icon("maximize", 13, tint=theme.text.secondary)
        if max_ic is not None:
            self.btn_maximize.setIcon(max_ic)
            self.btn_maximize.setIconSize(QSize(13, 13))
        else:
            self.btn_maximize.setText("□")
        self.btn_maximize.clicked.connect(self._on_maximize_clicked)
        header_layout.addWidget(self.btn_maximize, 0, Qt.AlignmentFlag.AlignVCenter)

        self.btn_close = QPushButton()
        self.btn_close.setFixedSize(28, 28)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setToolTip("Close")
        self.btn_close.setStyleSheet(btn_style)
        close_ic = icons.icon("close", 13, tint=theme.text.secondary)
        if close_ic is not None:
            self.btn_close.setIcon(close_ic)
            self.btn_close.setIconSize(QSize(13, 13))
        else:
            self.btn_close.setText("✕")
        self.btn_close.clicked.connect(self.close)
        header_layout.addWidget(self.btn_close, 0, Qt.AlignmentFlag.AlignVCenter)

        card_layout.addWidget(self.header)

        # --- Conversation area ---
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setStyleSheet("QScrollArea { background: transparent; border: none; }" + scrollbar_stylesheet())
        self.scroll_area.viewport().setStyleSheet("background: transparent;")

        self.messages_container = QWidget()
        self.messages_container.setStyleSheet("background: transparent;")
        self.messages_layout = QVBoxLayout(self.messages_container)
        self.messages_layout.setContentsMargins(12, 10, 12, 10)
        self.messages_layout.setSpacing(8)
        self.messages_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.scroll_area.setWidget(self.messages_container)
        card_layout.addWidget(self.scroll_area, 1)

        # --- Input area ---
        self.input_container = QWidget()
        self.input_container.setStyleSheet("background: transparent;")
        input_row = QHBoxLayout(self.input_container)
        input_row.setContentsMargins(12, 8, 12, 12)
        input_row.setSpacing(8)

        self.reply_input = QLineEdit()
        self.reply_input.setFixedHeight(36)
        self.reply_input.setPlaceholderText("Type a reply...")
        self.reply_input.setFont(qfont("Regular", 9))
        self.reply_input.setStyleSheet(
            f"QLineEdit {{"
            f" background-color: {theme.composer.input_background};"
            f" color: {theme.text.primary};"
            f" border: 1px solid {theme.border.default};"
            f" border-radius: 18px;"
            f" padding: 0 14px;"
            f"}}"
            f"QLineEdit:focus {{"
            f" border: 1px solid {theme.dialog.input_focus};"
            f"}}"
        )
        pal = self.reply_input.palette()
        pal.setColor(pal.ColorRole.PlaceholderText, QColor(theme.text.muted))
        self.reply_input.setPalette(pal)
        self.reply_input.returnPressed.connect(self._send_reply)
        input_row.addWidget(self.reply_input, 1)

        self.btn_send = QPushButton()
        self.btn_send.setFixedSize(36, 36)
        self.btn_send.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_send.setToolTip("Send reply")
        send_ic = icons.icon("send", 16, tint=theme.text.on_accent)
        if send_ic is not None:
            self.btn_send.setIcon(send_ic)
            self.btn_send.setIconSize(QSize(16, 16))
        else:
            self.btn_send.setText("📤")
        self.btn_send.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.send_background};"
            f" color: {theme.text.on_accent}; border-radius: 18px; border: none; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.send_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.send_pressed}; }}"
        )
        self.btn_send.clicked.connect(self._send_reply)
        input_row.addWidget(self.btn_send, 0, Qt.AlignmentFlag.AlignVCenter)

        card_layout.addWidget(self.input_container)

        self.resize(WINDOW_WIDTH, MIN_CARD_HEIGHT + SHADOW_MARGIN * 2)
        if initial_text:
            self.add_message(initial_text, is_me=False, animate=False)
        else:
            self._apply_target_height(animate=False)

    def set_avatar(self, pixmap: QPixmap):
        if pixmap is not None and not pixmap.isNull():
            scaled = pixmap.scaled(
                AVATAR_PX,
                AVATAR_PX,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.avatar_label.setPixmap(scaled)

    def add_message(self, text: str, is_me: bool, animate: bool = True):
        """Append an incoming (left) or outgoing (right) capsule bubble and grow height."""
        row = QWidget()
        row.setStyleSheet("background: transparent;")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(0)

        bubble = QFrame()
        bubble.setObjectName("quickReplyBubble")
        bg = theme.bubble.mine if is_me else theme.bubble.theirs
        bubble.setStyleSheet(
            f"QFrame#quickReplyBubble {{ background-color: {bg}; border: none; border-radius: 14px; }}"
        )
        bubble.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)

        bubble_layout = QVBoxLayout(bubble)
        bubble_layout.setContentsMargins(12, 8, 12, 8)
        bubble_layout.setSpacing(0)

        lbl = QLabel(text)
        lbl.setTextFormat(Qt.TextFormat.PlainText)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lbl.setFont(qfont("Regular", 9.5))
        lbl.setStyleSheet(f"color: {theme.bubble.text}; background: transparent;")
        lbl.setMaximumWidth(MAX_BUBBLE_WIDTH)
        bubble_layout.addWidget(lbl)

        if is_me:
            row_layout.addStretch(1)
            row_layout.addWidget(bubble)
        else:
            row_layout.addWidget(bubble)
            row_layout.addStretch(1)

        self.messages_layout.addWidget(row)
        while self.messages_layout.count() > 50:
            old_item = self.messages_layout.takeAt(0)
            old_w = old_item.widget() if old_item is not None else None
            if old_w is not None:
                old_w.hide()
                old_w.deleteLater()
        self.messages_container.adjustSize()
        self._apply_target_height(animate=animate and self.isVisible())
        scroll_fn = weakref.WeakMethod(self._scroll_to_bottom)
        QTimer.singleShot(0, self, lambda ref=scroll_fn: (fn := ref()) is not None and fn())

    def _desired_window_height(self) -> int:
        header_h = self.header.sizeHint().height()
        input_h = self.input_container.sizeHint().height()
        self.messages_layout.activate()
        margins = self.messages_layout.contentsMargins()
        spacing = self.messages_layout.spacing()
        avail_w = max(120, self.width() - SHADOW_MARGIN * 2 - margins.left() - margins.right())
        rows_h = 0
        count = self.messages_layout.count()
        for i in range(count):
            w = self.messages_layout.itemAt(i).widget()
            if w is None:
                continue
            h = w.heightForWidth(avail_w) if w.hasHeightForWidth() else w.sizeHint().height()
            rows_h += max(h, w.sizeHint().height())
        if count > 1:
            rows_h += spacing * (count - 1)
        content_h = max(
            margins.top() + margins.bottom() + rows_h,
            self.messages_container.sizeHint().height(),
        )
        card_h = max(MIN_CARD_HEIGHT, min(MAX_CARD_HEIGHT, header_h + input_h + content_h + 6))
        total_h = card_h + SHADOW_MARGIN * 2
        if self.isVisible():
            total_h = max(self.height(), total_h)

        screen = QGuiApplication.screenAt(self.pos()) or QGuiApplication.primaryScreen()
        if screen is not None and self.isVisible():
            max_screen_h = max(MIN_CARD_HEIGHT + SHADOW_MARGIN * 2, screen.availableGeometry().bottom() - self.y() + 1)
            total_h = min(total_h, max_screen_h)
        return total_h

    def _apply_target_height(self, animate: bool = True):
        target_h = self._desired_window_height()
        if not animate:
            self.resize(self.width(), target_h)
            return
        start_h = self.height()
        if start_h == target_h:
            return
        if self._height_anim is not None:
            try:
                self._height_anim.stop()
            except RuntimeError:
                pass
            self._height_anim = None
        anim = QVariantAnimation(self)
        anim.setDuration(160)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(start_h)
        anim.setEndValue(target_h)
        anim.valueChanged.connect(lambda v: self.resize(self.width(), int(v)))
        anim.finished.connect(lambda a=anim: setattr(self, "_height_anim", None) if self._height_anim is a else None)
        self._height_anim = anim
        anim.start(QVariantAnimation.DeletionPolicy.DeleteWhenStopped)

    def _edges_at(self, pos: QPoint) -> Qt.Edge:
        rect = self.card.geometry()
        edges = Qt.Edge(0)
        in_y = rect.top() - RESIZE_MARGIN <= pos.y() <= rect.bottom() + RESIZE_MARGIN
        in_x = rect.left() - RESIZE_MARGIN <= pos.x() <= rect.right() + RESIZE_MARGIN
        if in_y and abs(pos.x() - rect.left()) <= RESIZE_MARGIN:
            edges |= Qt.Edge.LeftEdge
        elif in_y and abs(pos.x() - rect.right()) <= RESIZE_MARGIN:
            edges |= Qt.Edge.RightEdge
        if in_x and abs(pos.y() - rect.top()) <= RESIZE_MARGIN:
            edges |= Qt.Edge.TopEdge
        elif in_x and abs(pos.y() - rect.bottom()) <= RESIZE_MARGIN:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _update_resize_cursor(self, pos: QPoint):
        edges = self._edges_at(pos)
        if edges in (Qt.Edge.LeftEdge | Qt.Edge.TopEdge, Qt.Edge.RightEdge | Qt.Edge.BottomEdge):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif edges in (Qt.Edge.RightEdge | Qt.Edge.TopEdge, Qt.Edge.LeftEdge | Qt.Edge.BottomEdge):
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        elif edges in (Qt.Edge.LeftEdge, Qt.Edge.RightEdge):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif edges in (Qt.Edge.TopEdge, Qt.Edge.BottomEdge):
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()

    def eventFilter(self, obj, event):
        if obj is self.card:
            if event.type() == QEvent.Type.MouseMove and self._resizing_edges is None:
                self._update_resize_cursor(self.card.mapTo(self, event.position().toPoint()))
            elif event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                win_pos = self.card.mapTo(self, event.position().toPoint())
                edges = self._edges_at(win_pos)
                if edges != Qt.Edge(0):
                    return self._begin_resize(edges, event.globalPosition().toPoint())
        return super().eventFilter(obj, event)

    def _begin_resize(self, edges: Qt.Edge, global_pos: QPoint) -> bool:
        wh = self.windowHandle()
        if wh is not None and wh.startSystemResize(edges):
            return True
        self._resizing_edges = edges
        self._resize_start_pos = global_pos
        self._resize_start_geom = self.geometry()
        return True

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            edges = self._edges_at(event.position().toPoint())
            if edges != Qt.Edge(0):
                self._begin_resize(edges, event.globalPosition().toPoint())
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._resizing_edges is not None:
            delta = event.globalPosition().toPoint() - self._resize_start_pos
            g = QRect(self._resize_start_geom)
            if self._resizing_edges & Qt.Edge.LeftEdge:
                new_left = min(g.right() - self.minimumWidth() + 1, g.left() + delta.x())
                g.setLeft(new_left)
            if self._resizing_edges & Qt.Edge.RightEdge:
                new_right = max(g.left() + self.minimumWidth() - 1, g.right() + delta.x())
                g.setRight(new_right)
            if self._resizing_edges & Qt.Edge.TopEdge:
                new_top = min(g.bottom() - self.minimumHeight() + 1, g.top() + delta.y())
                g.setTop(new_top)
            if self._resizing_edges & Qt.Edge.BottomEdge:
                new_bottom = max(g.top() + self.minimumHeight() - 1, g.bottom() + delta.y())
                g.setBottom(new_bottom)
            self.setGeometry(g)
            event.accept()
            return
        self._update_resize_cursor(event.position().toPoint())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._resizing_edges is not None:
            self._resizing_edges = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _scroll_to_bottom(self):
        bar = self.scroll_area.verticalScrollBar()
        if bar is not None:
            bar.setValue(bar.maximum())

    def _send_reply(self):
        text = self.reply_input.text().strip()
        if not text:
            return
        self.add_message(text, is_me=True, animate=True)
        self.reply_input.clear()
        self.reply_sent.emit(self.peer_id, text)
        self.reply_input.setFocus()

    def _on_maximize_clicked(self):
        pid = self.peer_id
        self.maximize_requested.emit(pid)
        self.close()

    def bring_to_front(self):
        self.show()
        self.raise_()
        self.activateWindow()
        self.reply_input.setFocus()

    def closeEvent(self, event):
        if self._height_anim is not None:
            try:
                self._height_anim.stop()
            except RuntimeError:
                pass
            self._height_anim = None
        if _open_windows.get(self.peer_id) is self:
            _open_windows.pop(self.peer_id, None)
        self.closed.emit(self.peer_id)
        super().closeEvent(event)


def position_centered(win: QuickReplyWindow, cascade_index: int = 0):
    """Center `win` on the primary screen with an optional cascade offset."""
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return
    avail = screen.availableGeometry()
    x = avail.x() + (avail.width() - win.width()) // 2 + cascade_index * CASCADE_STEP
    y = avail.y() + (avail.height() - win.height()) // 2 + cascade_index * CASCADE_STEP
    x = max(avail.left(), min(x, avail.right() - win.width() + 1))
    y = max(avail.top(), min(y, avail.bottom() - win.height() + 1))
    win.move(x, y)


def open_quick_reply(
    peer_id: str,
    peer_name: str,
    peer_ip: str = "",
    avatar_pixmap: QPixmap = None,
    initial_text: str = None,
    on_reply=None,
    on_maximize=None,
) -> QuickReplyWindow:
    """Open or reuse a QuickReplyWindow for `peer_id`."""
    win = _open_windows.get(peer_id)
    if win is not None:
        try:
            if peer_name and peer_name != getattr(win, "peer_name", ""):
                win.peer_name = peer_name
                win.setWindowTitle(peer_name or "Quick Reply")
                win.name_label.setText(peer_name)
            win.set_avatar(avatar_pixmap)
            if on_reply is not None:
                try:
                    win.reply_sent.disconnect()
                except (RuntimeError, TypeError):
                    pass
                win.reply_sent.connect(on_reply)
            if on_maximize is not None:
                try:
                    win.maximize_requested.disconnect()
                except (RuntimeError, TypeError):
                    pass
                win.maximize_requested.connect(on_maximize)
            if initial_text:
                win.add_message(initial_text, is_me=False, animate=True)
            win.bring_to_front()
            return win
        except RuntimeError:
            if _open_windows.get(peer_id) is win:
                _open_windows.pop(peer_id, None)

    cascade_idx = len(_open_windows)
    win = QuickReplyWindow(
        peer_id=peer_id,
        peer_name=peer_name,
        peer_ip=peer_ip,
        avatar_pixmap=avatar_pixmap,
        initial_text=initial_text,
    )
    if on_reply is not None:
        win.reply_sent.connect(on_reply)
    if on_maximize is not None:
        win.maximize_requested.connect(on_maximize)
    _open_windows[peer_id] = win
    position_centered(win, cascade_idx)
    win.bring_to_front()
    return win


def append_if_open(peer_id: str, text: str, is_me: bool = False) -> bool:
    """If a quick-reply window is open for `peer_id`, append the message and return True."""
    win = _open_windows.get(peer_id)
    if win is None:
        return False
    try:
        win.add_message(text, is_me=is_me, animate=True)
        return True
    except RuntimeError:
        _open_windows.pop(peer_id, None)
        return False


def update_avatar_if_open(peer_id: str, pixmap: QPixmap):
    win = _open_windows.get(peer_id)
    if win is not None:
        try:
            win.set_avatar(pixmap)
        except RuntimeError:
            if _open_windows.get(peer_id) is win:
                _open_windows.pop(peer_id, None)


def close_quick_reply(peer_id: str):
    win = _open_windows.pop(peer_id, None)
    if win is not None:
        try:
            win.close()
        except RuntimeError:
            pass


def close_all_quick_replies():
    for peer_id in list(_open_windows.keys()):
        close_quick_reply(peer_id)
