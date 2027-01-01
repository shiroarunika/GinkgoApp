import os
import time
import weakref

try:
    from shiboken6 import isValid as _qt_is_valid
except ImportError:
    def _qt_is_valid(_obj) -> bool:
        return True

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QPainter, QPixmap, QTextLayout, QTextOption
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMenu, QProgressBar, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

from data.handled_log import log_handled as _log_handled

from appearance import qcolor_text, theme, qfont
from utils import icons

from .album import AlbumGridWidget
from .bubble_media import _SeekSlider
from .bubble_text import (
    EMOJI_INSET,
    IMAGE_CORNER_RADIUS,
    _EMOJI_BASE,
    _EMOJI_MOD,
    _EMOJI_RUN,
    _HTML_TAG,
    _ICON_PIXMAP_CACHE,
    _IMG_TAG,
    _MessageLabel,
    _cached_icon_pixmap,
    _emoji_img,
    _emoji_img_cached,
    _render_emoji,
    _round_corners,
)
from .poll_widgets import PollWidget
from .status_indicator import StatusIndicator
from .thumbnails import THUMB_MAX, load_image_preview, load_thumbnail
from .helpers import AVATAR_SIZE, format_size, linkify_text, plain_label, plain_tooltip


MIN_BUBBLE_WIDTH = 180
REQUEST_COOLDOWN = 120
MESSAGE_FONT_BOOST_PT = 1.5
MAX_COLLAPSED_LINES = 18


def _truncate_text_lines(content: str, font, max_width: int, max_lines: int = MAX_COLLAPSED_LINES):
    if not content:
        return None
    if content.count("\n") < max_lines and len(content) <= 200:
        return None
    width = max(80, int(max_width))
    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)

    paragraphs = content.split("\n")
    kept_parts = []
    used_lines = 0
    for p_idx, para in enumerate(paragraphs):
        if used_lines >= max_lines:
            return "\n".join(kept_parts).rstrip() + "…"
        if not para:
            kept_parts.append("")
            used_lines += 1
            continue
        layout = QTextLayout(para, font)
        layout.setTextOption(opt)
        layout.beginLayout()
        para_lines = []
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            para_lines.append((line.textStart(), line.textLength()))
        layout.endLayout()

        if used_lines + len(para_lines) > max_lines:
            take = max_lines - used_lines
            last_start, last_len = para_lines[take - 1]
            cut = last_start + last_len
            kept_parts.append(para[:cut].rstrip())
            return "\n".join(kept_parts).rstrip() + "…"

        kept_parts.append(para)
        used_lines += len(para_lines)
        if used_lines == max_lines and p_idx < len(paragraphs) - 1:
            return "\n".join(kept_parts).rstrip() + "…"
    return None


class ChatBubble(QWidget):
    reply_clicked = Signal(object)
    forward_requested = Signal(object)
    select_requested = Signal(object)
    quote_clicked = Signal(str)
    delete_requested = Signal(object)
    open_link = Signal(str)
    open_image = Signal(str)
    open_file = Signal(str)
    file_accept = Signal(object)
    file_save_as = Signal(object)
    file_reject = Signal(object)
    file_request = Signal(object)
    file_resume = Signal(object)
    file_pause = Signal(object)
    file_cancel = Signal(object)
    poll_voted = Signal(object, list)
    poll_details = Signal(object)
    react_clicked = Signal(object, QPoint)
    album_show_more = Signal(object, str)
    read_more_toggled = Signal(object, bool)

    def __init__(self, msg: dict, show_name: bool, avatar_pixmap, active_target_id: str,
                 max_width: int, parent=None, poll_view=None, album_msgs=None, expanded: bool = False):
        super().__init__(parent)
        self.album_msgs = list(album_msgs) if album_msgs and len(album_msgs) >= 2 else None
        self.msg = self.album_msgs[-1] if self.album_msgs else msg
        self._poll_view = poll_view
        self._poll_widget = None
        self._poll_layout = None
        self.status_label = None
        self.image_pixmap = None
        self.album_pixmaps = []
        self._album_grid = None
        self._image_label = None
        self._image_source = None
        self._image_controls = None
        self._file = None
        self._voice = None
        self._text_lbl = None
        self._read_more_btn = None
        self._text_container_layout = None
        self._text_color = ""
        self._max_width = max(int(max_width), MIN_BUBBLE_WIDTH)
        self._reply_btn = None
        self._react_btn = None
        self._bubble_frame = None
        self._quote_block = None
        self._select_indicator = None
        self._selection_mode = False
        self._selected = False
        self._initial_expanded = bool(expanded)
        self._menu_areas = []
        self._build(show_name, avatar_pixmap, active_target_id)

    def _build(self, show_name, avatar_pixmap, active_target_id):
        msg = self.msg
        is_me = msg.get("is_me", False)
        sender = msg.get("sender", "Unknown")
        msg_type = msg.get("type", "text")
        content = msg.get("content", "")
        timestamp = msg.get("timestamp", "")
        status = msg.get("status")
        reply_to = msg.get("reply_to")

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("background: transparent;")
        row_layout = QHBoxLayout(self)
        self._row_layout = row_layout
        self._show_name = bool(show_name)
        row_layout.setContentsMargins(0, 4 if show_name else 2, 0, 3)
        row_layout.setSpacing(6)

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_requested)

        avatar_slot = QLabel()
        if show_name:
            avatar_slot.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
            if avatar_pixmap is not None:
                avatar_slot.setPixmap(avatar_pixmap)
        else:
            avatar_slot.setFixedSize(AVATAR_SIZE, 1)

        bubble_col = QVBoxLayout()
        bubble_col.setContentsMargins(0, 0, 0, 0)
        bubble_col.setSpacing(2)

        bg_color, text_color = theme.bubble_colors(is_me)
        bubble_align = Qt.AlignmentFlag.AlignRight if is_me else Qt.AlignmentFlag.AlignLeft

        if show_name and sender:
            name_lbl = plain_label(sender)
            name_lbl.setFont(qfont("SemiBold", 8))
            name_lbl.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
            bubble_col.addWidget(name_lbl, alignment=bubble_align)

        if reply_to:
            quote_block = self._build_quote_block(reply_to)
            self._quote_block = quote_block
            self._menu_areas.append(quote_block)
            bubble_col.addWidget(quote_block, alignment=bubble_align)

        bubble_frame = QFrame()
        self._bubble_frame = bubble_frame
        bubble_frame.setObjectName("bubbleFrame")
        bubble_frame.setStyleSheet(
            f"QFrame#bubbleFrame {{ background-color: {bg_color}; border: none; border-radius: 10px; }}"
        )
        bubble_frame.setMaximumWidth(self._max_width)
        bubble_frame.setMinimumWidth(36)
        self._menu_areas.append(bubble_frame)
        bubble_frame.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

        bubble_inner = QVBoxLayout(bubble_frame)
        if msg_type == "image":
            bubble_inner.setContentsMargins(5, 5, 5, 5)
        else:
            bubble_inner.setContentsMargins(10, 5, 10, 5)
        bubble_inner.setSpacing(2)

        if msg_type == "poll" and self._poll_view:
            self._poll_layout = bubble_inner
            self._poll_widget = self._make_poll_widget(text_color)
            bubble_inner.addWidget(self._poll_widget)
        elif self.album_msgs:
            self._fill_album(bubble_inner)
        elif msg_type == "image":
            self._fill_image(bubble_inner, text_color)
        elif msg_type == "file" and msg.get("is_voice"):
            self._fill_voice(bubble_inner, text_color)
        elif msg_type == "file":
            self._fill_file(bubble_inner, text_color)
        else:
            self._fill_text(bubble_inner, content, text_color)

        meta_widget = self._build_side_meta(timestamp, status, is_me)
        bubble_row = QHBoxLayout()
        bubble_row.setContentsMargins(0, 0, 0, 0)
        bubble_row.setSpacing(6)
        if is_me:
            bubble_row.addStretch(1)
            if meta_widget is not None:
                bubble_row.addWidget(meta_widget, alignment=Qt.AlignmentFlag.AlignBottom)
            bubble_row.addWidget(bubble_frame)
        else:
            bubble_row.addWidget(bubble_frame)
            if meta_widget is not None:
                bubble_row.addWidget(meta_widget, alignment=Qt.AlignmentFlag.AlignBottom)
            bubble_row.addStretch(1)

        bubble_col.addLayout(bubble_row)
        if msg.get("msg_id") and msg_type in ("text", "poll") and sender != "System":
            self._build_reaction_strip(bubble_frame, bubble_col)

        self._select_indicator = QLabel("")
        self._select_indicator.setFixedSize(22, 22)
        self._select_indicator.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._select_indicator.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._select_indicator.hide()
        row_layout.addWidget(self._select_indicator, 0, Qt.AlignmentFlag.AlignVCenter)

        self._reply_btn = self._build_reply_button(msg)

        if is_me:
            row_layout.addStretch(1)
            if self._react_btn is not None:
                row_layout.addWidget(self._react_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
            row_layout.addWidget(self._reply_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
            row_layout.addLayout(bubble_col)
            row_layout.addWidget(avatar_slot, alignment=Qt.AlignmentFlag.AlignTop)
        else:
            row_layout.addWidget(avatar_slot, alignment=Qt.AlignmentFlag.AlignTop)
            row_layout.addLayout(bubble_col)
            row_layout.addWidget(self._reply_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
            if self._react_btn is not None:
                row_layout.addWidget(self._react_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
            row_layout.addStretch(1)

    def _build_quote_block(self, reply_to: dict) -> QFrame:
        is_forwarded = bool(reply_to.get("forwarded"))
        quote_frame = QFrame()
        quote_frame.setObjectName("quoteCard")
        hover_rule = (
            ""
            if is_forwarded
            else f"QFrame#quoteCard:hover {{ background-color: {theme.settings_button.hover}; }}"
        )
        quote_frame.setStyleSheet(f"""
            QFrame#quoteCard {{
                background-color: {theme.bubble.quote_background};
                border: 1px solid {theme.border.divider};
                border-radius: 10px;
            }}
            {hover_rule}
        """)
        quote_frame.setMaximumWidth(self._max_width)
        quote_frame.setMinimumWidth(90)

        quote_layout = QVBoxLayout(quote_frame)
        quote_layout.setContentsMargins(12, 7, 12, 7)
        quote_layout.setSpacing(2)

        sender_name = (reply_to.get("sender") or "").strip()
        if is_forwarded:
            header_text = f"↪  Forward from {sender_name}" if sender_name else "↪  Forwarded"
            quote_sender_lbl = plain_label(header_text)
            quote_sender_lbl.setFont(qfont("SemiBold", 9))
            quote_sender_lbl.setStyleSheet(f"color: {theme.accent.link}; background: transparent;")
            quote_layout.addWidget(quote_sender_lbl)
        elif sender_name:
            quote_sender_lbl = plain_label(f"↩  {sender_name}")
            quote_sender_lbl.setFont(qfont("SemiBold", 9))
            quote_sender_lbl.setStyleSheet(f"color: {theme.accent.link}; background: transparent;")
            quote_layout.addWidget(quote_sender_lbl)

        preview_text = reply_to.get("preview", "")
        if preview_text or not is_forwarded:
            quote_text_lbl = plain_label(preview_text)
            quote_text_lbl.setFont(qfont("Regular", 9))
            quote_text_lbl.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
            quote_text_lbl.setWordWrap(True)
            quote_layout.addWidget(quote_text_lbl)

        if not is_forwarded:
            quote_frame.setCursor(Qt.CursorShape.PointingHandCursor)
            target_msg_id = reply_to.get("msg_id")
            me = weakref.ref(self)
            quote_frame.mousePressEvent = self._on_left_click(
                lambda mid=target_msg_id, ref=me: (b := ref()) is not None and b.quote_clicked.emit(mid or ""))
        return quote_frame

    def _make_poll_widget(self, color: str) -> PollWidget:
        my_id, online, pending, members = self._poll_view
        widget = PollWidget(self.msg["poll"], my_id, online, color, min(self._max_width - 24, 300),
                            pending, members)
        widget.voted.connect(lambda picks: self.poll_voted.emit(self.msg, picks))
        widget.view_votes.connect(lambda: self.poll_details.emit(self.msg))
        return widget

    def update_poll(self, poll_view):
        self._poll_view = poll_view
        old = self._poll_widget
        if old is None or self._poll_layout is None:
            return
        self.setUpdatesEnabled(False)
        try:
            for sig in (old.voted, old.view_votes):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    _log_handled("[BUBBLE] update_poll | Poll signal disconnect failed", "DEBUG")
            self._poll_widget = self._make_poll_widget(theme.bubble_colors(self.msg.get("is_me", False))[1])
            self._poll_layout.replaceWidget(old, self._poll_widget)
            old.hide()
            old.deleteLater()
            self._poll_widget.show()
        finally:
            self.setUpdatesEnabled(True)

    def stop_media(self):
        v = getattr(self, "_voice", None)
        if v and v.get("player") is not None:
            try:
                v["player"].stop()
            except RuntimeError:
                _log_handled("[BUBBLE] stop_media | Could not stop media")

    def update_text(self, content: str):
        if isinstance(self.msg, dict):
            self.msg["content"] = content
        layout = self._text_container_layout
        if layout is None or self._text_lbl is None:
            return
        self.setUpdatesEnabled(False)
        try:
            for attr in ("_text_lbl", "_read_more_btn"):
                w = getattr(self, attr, None)
                setattr(self, attr, None)
                if w is not None:
                    layout.removeWidget(w)
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
            self._fill_text(layout, content, self._text_color)
            if self._bubble_frame is not None:
                if self._bubble_frame.layout() is not None:
                    self._bubble_frame.layout().invalidate()
                self._bubble_frame.updateGeometry()
                self._bubble_frame.adjustSize()
            if hasattr(self, "_row_layout") and self._row_layout is not None:
                self._row_layout.invalidate()
            self.updateGeometry()
            self.adjustSize()
        finally:
            self.setUpdatesEnabled(True)

    def _build_joined_table_html(self, rows: list, color: str) -> str:
        from html import escape as _html_escape
        tr_parts = []
        muted = theme.text.secondary
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = _html_escape(str(row.get("name") or ""))
            status = str(row.get("status") or "Pending")
            st_color = color if status == "Joined" else muted
            tr_parts.append(
                "<tr>"
                f'<td style="padding-right: 4px; color: {color}; white-space: nowrap;">{name}</td>'
                f'<td style="padding-right: 6px; color: {color};">:</td>'
                f'<td style="color: {st_color}; white-space: nowrap;">{_html_escape(status)}</td>'
                "</tr>"
            )
        return (
            '<table cellspacing="0" cellpadding="0" style="border-collapse: collapse;">'
            + "".join(tr_parts)
            + "</table>"
        )

    def _fill_text(self, layout: QVBoxLayout, content: str, color: str):
        self._text_container_layout = layout
        self._text_color = color
        text_lbl = _MessageLabel()
        self._text_lbl = text_lbl
        text_lbl.setTextFormat(Qt.TextFormat.RichText)
        text_lbl.setWordWrap(True)
        text_lbl.setStyleSheet(f"color: {color}; background: transparent; border: none;")
        text_font = text_lbl.font()
        text_font.setPointSizeF(text_font.pointSizeF() + MESSAGE_FONT_BOOST_PT)
        text_lbl.setFont(text_font)
        dpr = self.devicePixelRatioF()
        available_width = self._max_width - 20

        joined_rows = self.msg.get("joined_rows") if isinstance(self.msg, dict) else None
        if isinstance(joined_rows, list) and joined_rows:
            text_lbl.setWordWrap(False)
            text_lbl.setText(self._build_joined_table_html(joined_rows, color))
            text_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            sh = text_lbl.sizeHint()
            w = max(1, min(sh.width() + 4, max(1, available_width)))
            text_lbl.setFixedWidth(w)
            text_lbl.setFixedHeight(max(1, sh.height() + 2))
            layout.addWidget(text_lbl)
            text_lbl.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            text_lbl.customContextMenuRequested.connect(
                lambda pos, lbl=text_lbl: self._show_context_menu(lbl.mapToGlobal(pos))
            )
            return

        preview_content = _truncate_text_lines(content, text_font, available_width, MAX_COLLAPSED_LINES)
        preview_html = _render_emoji(
            linkify_text(preview_content if preview_content is not None else content, theme.accent.link),
            text_font, dpr,
        )
        initial_expanded = bool(preview_content is not None and self._initial_expanded)
        full_html_init = (
            _render_emoji(linkify_text(content, theme.accent.link), text_font, dpr)
            if initial_expanded else None
        )
        text_lbl.setText(full_html_init if initial_expanded else preview_html)
        text_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )
        text_lbl.setOpenExternalLinks(False)
        text_lbl.linkActivated.connect(self.open_link)

        def _measure_and_apply_size(min_w: int = 0):
            text_lbl.setMinimumHeight(0)
            text_lbl.setMaximumHeight(16777215)
            text_lbl.setWordWrap(False)
            nat_w = text_lbl.sizeHint().width()
            text_lbl.setWordWrap(True)
            w = max(1, min(max(nat_w + 2, min_w), max(1, available_width)))
            text_lbl.setFixedWidth(w)
            h = text_lbl.heightForWidth(w)
            if h < 0:
                h = text_lbl.sizeHint().height()
            text_lbl.setFixedHeight(max(1, h))

        _measure_and_apply_size(min_w=90 if preview_content is not None else 0)
        layout.addWidget(text_lbl)

        if preview_content is not None:
            btn_more = QPushButton("Show less" if initial_expanded else "Read more...")
            btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_more.setFont(qfont("SemiBold", 8.5))
            btn_more.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {theme.accent.link};"
                " border: none; padding: 2px 0 0 0; text-align: left; }"
                f"QPushButton:hover {{ text-decoration: underline; color: {theme.accent.link}; }}"
            )
            state = {"expanded": initial_expanded, "full_html": full_html_init}

            def _toggle_read_more():
                state["expanded"] = not state["expanded"]
                if state["expanded"]:
                    if state["full_html"] is None:
                        state["full_html"] = _render_emoji(
                            linkify_text(content, theme.accent.link), text_font, dpr,
                        )
                    text_lbl.setText(state["full_html"])
                    btn_more.setText("Show less")
                else:
                    text_lbl.setText(preview_html)
                    btn_more.setText("Read more...")
                _measure_and_apply_size(min_w=90)
                text_lbl.updateGeometry()
                if self._bubble_frame is not None:
                    if self._bubble_frame.layout() is not None:
                        self._bubble_frame.layout().invalidate()
                    self._bubble_frame.updateGeometry()
                    self._bubble_frame.adjustSize()
                if hasattr(self, "_row_layout") and self._row_layout is not None:
                    self._row_layout.invalidate()
                self.updateGeometry()
                self.adjustSize()
                QTimer.singleShot(0, self, self._position_reaction_chip)
                self.read_more_toggled.emit(self.msg, state["expanded"])

            btn_more.clicked.connect(_toggle_read_more)
            self._read_more_btn = btn_more
            layout.addWidget(btn_more, 0, Qt.AlignmentFlag.AlignLeft)

        text_lbl.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        text_lbl.customContextMenuRequested.connect(
            lambda pos, lbl=text_lbl: self._show_context_menu(lbl.mapToGlobal(pos))
        )

    def _fill_album(self, layout: QVBoxLayout):
        grid = AlbumGridWidget(self.album_msgs, self._max_width, self.devicePixelRatioF(), self)
        grid.image_clicked.connect(self._on_album_image_clicked)
        grid.image_context_requested.connect(self._on_album_image_context)
        grid.show_more_clicked.connect(self._on_album_show_more)
        self._album_grid = grid
        self.album_pixmaps = list(grid.pixmaps)
        if self.album_pixmaps:
            self.image_pixmap = self.album_pixmaps[0]
        layout.addWidget(grid)

    def _on_album_image_clicked(self, msg: dict):
        path = (msg.get("content") or "").strip()
        if path:
            self.open_image.emit(path)

    def _on_album_image_context(self, msg: dict, global_pos: QPoint):
        self._show_context_menu(global_pos, target_msg=msg)

    def _on_album_show_more(self):
        if self.album_msgs:
            self.album_show_more.emit(list(self.album_msgs), "")

    def highlight_album_image(self, msg_id: str) -> bool:
        if self._album_grid is None:
            return False
        return self._album_grid.highlight_msg(msg_id)

    def _fill_image(self, layout: QVBoxLayout, text_color: str):
        self._image_label = plain_label()
        self._image_label.setFont(qfont("Regular", 8))
        self._image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image_label.setStyleSheet(f"color: {text_color}; background: transparent;")
        open_img = weakref.WeakMethod(self._open_image)
        self._image_label.mousePressEvent = self._on_left_click(
            lambda ref=open_img: (fn := ref()) is not None and fn())
        layout.addWidget(self._image_label, alignment=Qt.AlignmentFlag.AlignHCenter)
        if not self.msg.get("transfer_id"):
            self._refresh_image()
            return
        self._image_controls = QWidget()
        row = QHBoxLayout(self._image_controls)
        row.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._image_controls)
        self._fill_file_controls(row, QVBoxLayout(), self._max_width - 10)

    def _image_file_path(self) -> str:
        if self.msg.get("is_me") or self.msg.get("file_state", "done") == "done":
            return self.msg.get("content") or ""
        return ""

    def _open_image(self):
        path = self._image_file_path()
        if path and self.image_pixmap is not None:
            self.open_image.emit(path)

    def _refresh_image(self):
        path = self._image_file_path()
        preview = self.msg.get("image_preview") if not path else ""
        source = (path, preview)
        if source == self._image_source:
            return
        self._image_source = source
        label = self._image_label
        max_width = min(THUMB_MAX, self._max_width - 10)
        if path:
            thumb, size = load_thumbnail(path, self.devicePixelRatioF())
        else:
            thumb, size = load_image_preview(preview)
        if thumb is not None:
            if size.width() > max_width:
                size = size.scaled(QSize(max_width, size.height()), Qt.AspectRatioMode.KeepAspectRatio)
                thumb = thumb.scaled(size * thumb.devicePixelRatio(), Qt.AspectRatioMode.KeepAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
            self.image_pixmap = _round_corners(thumb, IMAGE_CORNER_RADIUS)
            label.setFixedSize(size)
            label.setPixmap(self.image_pixmap)
            label.setCursor(Qt.CursorShape.PointingHandCursor if path else Qt.CursorShape.ArrowCursor)
        else:
            self.image_pixmap = None
            label.setCursor(Qt.CursorShape.ArrowCursor)
            name = self.msg.get("file_name") or "Image"
            text = "Image preview unavailable" if path else name
            height = label.fontMetrics().height() + 6 if path else 72
            label.setFixedSize(max_width, height)
            label.setText(label.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, max_width - 8))

    def _fill_file(self, layout: QVBoxLayout, text_color: str):
        msg = self.msg
        name = msg.get("file_name") or os.path.basename(msg.get("content", "")) or "file"
        text_width = max(140, self._max_width - 20 - 40 - 10 - 70)

        row = QHBoxLayout()
        row.setSpacing(10)

        icon = QLabel()
        icon.setFixedSize(40, 40)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        is_folder = bool(msg.get("is_folder"))
        icon_pixmap = _cached_icon_pixmap("folder_icon.png" if is_folder else "file_icon.png", 40)
        if not icon_pixmap.isNull():
            icon.setPixmap(icon_pixmap)
            icon.setStyleSheet("background: transparent;")
        else:
            icon.setText("📁" if is_folder else "📄")
            icon.setStyleSheet("font-size: 22pt; background: transparent;")
        row.addWidget(icon, alignment=Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(3)
        name_lbl = plain_label()
        name_lbl.setFont(qfont("SemiBold", 9))
        name_lbl.setText(name_lbl.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, text_width))
        name_lbl.setToolTip(plain_tooltip(name))
        name_lbl.setMaximumWidth(text_width)
        name_lbl.setStyleSheet(f"color: {text_color}; background: transparent;")
        col.addWidget(name_lbl)

        layout.addLayout(row)
        self._fill_file_controls(row, col, text_width)

    def _fill_file_controls(self, row: QHBoxLayout, col: QVBoxLayout, text_width: int):
        is_folder = bool(self.msg.get("is_folder"))
        state_lbl = QLabel()
        state_lbl.setFont(qfont("Regular", 8))
        state_lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        col.addWidget(state_lbl)

        bar = QProgressBar()
        bar.setTextVisible(False)
        bar.setFixedHeight(6)
        bar.setRange(0, 100)
        bar.setMinimumWidth(min(160, text_width))
        bar.setMaximumWidth(text_width)
        bar.setStyleSheet(f"""
            QProgressBar {{ background-color: rgba(128, 128, 128, 70); border: none; border-radius: 3px; }}
            QProgressBar::chunk {{ background-color: {theme.accent.link}; border-radius: 3px; }}
        """)
        col.addWidget(bar)

        offer_box = QWidget()
        offer_box.setStyleSheet("background: transparent;")
        offer_row = QHBoxLayout(offer_box)
        offer_row.setContentsMargins(0, 2, 0, 0)
        offer_row.setSpacing(6)
        btn_accept = self._make_offer_button(
            "Accept",
            theme.dialog_button.primary_background,
            theme.dialog_button.primary_hover,
            theme.dialog_button.primary_pressed,
            theme.dialog_button.primary_text,
        )
        btn_save_as = self._make_offer_button(
            "Save as…",
            theme.bubble_button.background,
            theme.bubble_button.hover,
            theme.bubble_button.pressed,
            theme.bubble_button.text,
        )
        btn_reject = self._make_offer_button(
            "Reject",
            theme.alert.reject_background,
            theme.alert.reject_hover,
            theme.alert.reject_pressed,
            theme.text.on_accent,
        )
        btn_accept.setToolTip("Save to the default downloads folder")
        btn_save_as.setToolTip("Choose the folder to save into" if is_folder else "Choose the location and file name")
        btn_accept.clicked.connect(lambda checked=False: self.file_accept.emit(self.msg))
        btn_save_as.clicked.connect(lambda checked=False: self.file_save_as.emit(self.msg))
        btn_reject.clicked.connect(lambda checked=False: self.file_reject.emit(self.msg))
        for b in (btn_accept, btn_save_as, btn_reject):
            offer_row.addWidget(b)
        offer_row.addStretch(1)
        col.addWidget(offer_box)
        row.addLayout(col, stretch=1)

        is_me = bool(self.msg.get("is_me"))
        ctrl_box = QWidget()
        ctrl_box.setStyleSheet("background: transparent;")
        ctrl_row = QHBoxLayout(ctrl_box)
        ctrl_row.setContentsMargins(0, 0, 0, 0)
        ctrl_row.setSpacing(6)
        btn_toggle = self._make_transfer_icon_button(primary=is_me)
        btn_toggle.clicked.connect(self._on_transfer_toggle_clicked)
        btn_cancel = self._make_transfer_icon_button(primary=is_me, danger=not is_me)
        ic_cancel = icons.icon("cancel", 14, tint=theme.dialog_button.primary_text if is_me else theme.bubble_button.text)
        if ic_cancel is not None:
            btn_cancel.setIcon(ic_cancel)
            btn_cancel.setIconSize(QSize(14, 14))
        else:
            btn_cancel.setText("✕")
        btn_cancel.setToolTip("Cancel transfer")
        btn_cancel.clicked.connect(lambda checked=False: self.file_cancel.emit(self.msg))
        ctrl_row.addWidget(btn_toggle)
        ctrl_row.addWidget(btn_cancel)
        row.addWidget(ctrl_box, alignment=Qt.AlignmentFlag.AlignVCenter)

        open_btn = QPushButton("Open folder" if is_folder else "Open")
        open_btn.setFixedHeight(26)
        open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._apply_file_button_style(open_btn, primary=is_me)
        open_btn.clicked.connect(self._on_file_button)
        row.addWidget(open_btn, alignment=Qt.AlignmentFlag.AlignVCenter)

        self._file = {
            "bar": bar, "state": state_lbl, "button": open_btn,
            "offer_box": offer_box, "ctrl_box": ctrl_box,
            "toggle": btn_toggle, "cancel": btn_cancel,
        }
        self.refresh_file_state()

    @staticmethod
    def _make_transfer_icon_button(primary: bool = False, danger: bool = False) -> QPushButton:
        btn = QPushButton()
        btn.setFixedSize(28, 28)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        ChatBubble._apply_transfer_icon_style(btn, primary=primary, danger=danger)
        return btn

    @staticmethod
    def _apply_transfer_icon_style(btn: QPushButton, primary: bool = False, danger: bool = False):
        if danger:
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};
                    border: none; border-radius: 14px; padding: 0;
                }}
                QPushButton:hover {{ background-color: {theme.alert.reject_background}; color: {theme.text.on_accent}; }}
                QPushButton:pressed {{ background-color: {theme.alert.reject_pressed}; color: {theme.text.on_accent}; }}
                QPushButton:disabled {{ background-color: rgba(128, 128, 128, 45); color: {theme.text.muted}; }}
            """)
        elif primary:
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {theme.dialog_button.primary_background}; color: {theme.dialog_button.primary_text};
                    border: none; border-radius: 14px; padding: 0;
                }}
                QPushButton:hover {{ background-color: {theme.dialog_button.primary_hover}; }}
                QPushButton:pressed {{ background-color: {theme.dialog_button.primary_pressed}; }}
                QPushButton:disabled {{ background-color: rgba(128, 128, 128, 45); color: {theme.text.muted}; }}
            """)
        else:
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};
                    border: none; border-radius: 14px; padding: 0;
                }}
                QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}
                QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}
                QPushButton:disabled {{ background-color: rgba(128, 128, 128, 45); color: {theme.text.muted}; }}
            """)

    @staticmethod
    def _set_toggle_icon(btn: QPushButton, mode: str, enabled: bool, is_me: bool = False):
        primary = enabled and (is_me or mode == "play")
        ChatBubble._apply_transfer_icon_style(btn, primary=primary, danger=False)
        tint = (theme.dialog_button.primary_text if primary
                else (theme.bubble_button.text if enabled else theme.text.muted))
        ic = icons.icon(mode, 14, tint=tint)
        if ic is not None:
            btn.setText("")
            btn.setIcon(ic)
            btn.setIconSize(QSize(14, 14))
        else:
            btn.setIcon(QIcon())
            btn.setText("⏸" if mode == "pause" else "▶")
        btn.setEnabled(enabled)

    def _on_transfer_toggle_clicked(self, checked=False):
        state = self.msg.get("file_state", "done")
        if state in ("transferring", "reconnecting", "waiting"):
            self.file_pause.emit(self.msg)
        elif state in ("paused", "failed"):
            self.file_resume.emit(self.msg)

    @staticmethod
    def _apply_file_button_style(btn: QPushButton, primary: bool):
        if primary:
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {theme.dialog_button.primary_background}; color: {theme.dialog_button.primary_text};
                    border: none; border-radius: 8px; padding: 0 12px;
                }}
                QPushButton:hover {{ background-color: {theme.dialog_button.primary_hover}; }}
                QPushButton:pressed {{ background-color: {theme.dialog_button.primary_pressed}; }}
                QPushButton:disabled {{ color: {theme.text.muted}; }}
            """)
        else:
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};
                    border: none; border-radius: 8px; padding: 0 12px;
                }}
                QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}
                QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}
                QPushButton:disabled {{ color: {theme.text.muted}; }}
            """)

    def _on_file_button(self, checked=False):
        if self._can_request(self.msg):
            self.file_request.emit(self.msg)
        else:
            self.open_file.emit(self.msg.get("content", ""))

    @staticmethod
    def _can_request(msg: dict) -> bool:
        return (not msg.get("is_me")) and msg.get("file_state") in ("rejected", "expired", "cancelled")

    @staticmethod
    def _has_transfer_controls(msg: dict) -> bool:
        return bool(msg.get("transfer_id")) and msg.get("file_state") in (
            "waiting", "transferring", "reconnecting", "paused", "failed"
        )

    @staticmethod
    def _make_offer_button(text: str, bg: str, hover: str, pressed: str, fg: str) -> QPushButton:
        btn = QPushButton(text)
        btn.setFixedHeight(26)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(
            f"QPushButton {{ background-color: {bg}; color: {fg}; border: none; border-radius: 8px; padding: 0 12px; }}"
            f"QPushButton:hover {{ background-color: {hover}; }}"
            f"QPushButton:pressed {{ background-color: {pressed}; }}"
        )
        return btn

    @staticmethod
    def _make_pause_icon(color_str: str, size: int = 14) -> QIcon:
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color_str))
        p.drawRoundedRect(2, 2, 3, size - 4, 1.0, 1.0)
        p.drawRoundedRect(size - 5, 2, 3, size - 4, 1.0, 1.0)
        p.end()
        return QIcon(pm)


    def _fill_voice(self, layout: QVBoxLayout, text_color: str):
        try:
            from .voice import format_ms
        except ImportError:
            lbl = QLabel("Voice message (audio is not available in this build)")
            lbl.setStyleSheet(f"color: {text_color}; background: transparent;")
            layout.addWidget(lbl)
            return
        accent = theme.accent.link
        row = QHBoxLayout()
        row.setSpacing(8)

        btn_play = QPushButton("▶")
        btn_play.setFixedSize(34, 34)
        btn_play.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_play.setStyleSheet(
            f"QPushButton {{ background-color: {accent}; color: {theme.text.on_accent}; border: none;"
            f" border-radius: 17px; font-size: 11pt; padding-left: 2px; }}"
            f"QPushButton:disabled {{ background-color: rgba(128, 128, 128, 90); }}")
        btn_play.clicked.connect(self._on_voice_play)
        row.addWidget(btn_play)

        slider = _SeekSlider(Qt.Orientation.Horizontal)
        slider.setRange(0, 0)
        slider.setMinimumWidth(110)
        slider.setMaximumWidth(max(110, self._max_width - 20 - 34 - 84 - 36 - 3 * 8))
        slider.setStyleSheet(
            "QSlider::groove:horizontal { height: 4px; background: rgba(128, 128, 128, 90); border-radius: 2px; }"
            f"QSlider::sub-page:horizontal {{ background: {accent}; border-radius: 2px; }}"
            f"QSlider::handle:horizontal {{ background: {accent}; width: 12px; height: 12px;"
            " margin: -4px 0; border-radius: 6px; }")
        slider.sliderPressed.connect(self._on_voice_slider_pressed)
        slider.sliderReleased.connect(self._on_voice_slider_released)
        slider.valueChanged.connect(self._on_voice_slider_changed)
        row.addWidget(slider, stretch=1)

        time_lbl = QLabel("0:00")
        time_lbl.setFont(qfont("Regular", 8))
        time_lbl.setStyleSheet(f"color: {text_color}; background: transparent;")

        icon = QLabel()
        icon.setFixedSize(36, 36)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pixmap = icons.pixmap("voicenote_icon", 36, tint=text_color)
        if pixmap is not None and not pixmap.isNull():
            icon.setPixmap(pixmap)
            icon.setStyleSheet("background: transparent;")
        else:
            icon.setText("🎙️")
            icon.setStyleSheet("font-size: 20pt; background: transparent;")

        tail = QHBoxLayout()
        tail.setContentsMargins(0, 0, 0, 0)
        tail.setSpacing(2)
        tail.addWidget(time_lbl)
        tail.addWidget(icon)
        row.addLayout(tail)
        layout.addLayout(row)

        state_lbl = QLabel()
        state_lbl.setFont(qfont("Regular", 8))
        state_lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
        layout.addWidget(state_lbl)

        bar = QProgressBar()
        bar.setTextVisible(False)
        bar.setFixedHeight(6)
        bar.setRange(0, 100)
        bar.setStyleSheet(f"""
            QProgressBar {{ background-color: rgba(128, 128, 128, 70); border: none; border-radius: 3px; }}
            QProgressBar::chunk {{ background-color: {accent}; border-radius: 3px; }}
        """)
        layout.addWidget(bar)

        offer_box = QWidget()
        offer_box.setStyleSheet("background: transparent;")
        offer_row = QHBoxLayout(offer_box)
        offer_row.setContentsMargins(0, 2, 0, 0)
        offer_row.setSpacing(6)
        btn_accept = self._make_offer_button(
            "Accept",
            theme.dialog_button.primary_background,
            theme.dialog_button.primary_hover,
            theme.dialog_button.primary_pressed,
            theme.dialog_button.primary_text,
        )
        btn_reject = self._make_offer_button(
            "Reject",
            theme.alert.reject_background,
            theme.alert.reject_hover,
            theme.alert.reject_pressed,
            theme.text.on_accent,
        )
        btn_accept.clicked.connect(lambda checked=False: self.file_accept.emit(self.msg))
        btn_reject.clicked.connect(lambda checked=False: self.file_reject.emit(self.msg))
        offer_row.addWidget(btn_accept)
        offer_row.addWidget(btn_reject)
        offer_row.addStretch(1)
        layout.addWidget(offer_box)

        btn_request = self._make_offer_button(
            "Request",
            theme.bubble_button.background,
            theme.bubble_button.hover,
            theme.bubble_button.pressed,
            theme.bubble_button.text,
        )
        btn_request.clicked.connect(lambda checked=False: self.file_request.emit(self.msg))
        layout.addWidget(btn_request, alignment=Qt.AlignmentFlag.AlignLeft)

        is_me_voice = bool(self.msg.get("is_me"))
        v_ctrl_box = QWidget()
        v_ctrl_box.setStyleSheet("background: transparent;")
        v_ctrl_row = QHBoxLayout(v_ctrl_box)
        v_ctrl_row.setContentsMargins(0, 2, 0, 0)
        v_ctrl_row.setSpacing(6)
        v_toggle = self._make_transfer_icon_button(primary=is_me_voice)
        v_toggle.clicked.connect(self._on_transfer_toggle_clicked)
        v_cancel = self._make_transfer_icon_button(primary=is_me_voice, danger=not is_me_voice)
        ic_vcancel = icons.icon("cancel", 14, tint=theme.dialog_button.primary_text if is_me_voice else theme.bubble_button.text)
        if ic_vcancel is not None:
            v_cancel.setIcon(ic_vcancel)
            v_cancel.setIconSize(QSize(14, 14))
        else:
            v_cancel.setText("✕")
        v_cancel.setToolTip("Cancel transfer")
        v_cancel.clicked.connect(lambda checked=False: self.file_cancel.emit(self.msg))
        v_ctrl_row.addWidget(v_toggle)
        v_ctrl_row.addWidget(v_cancel)
        v_ctrl_row.addStretch(1)
        layout.addWidget(v_ctrl_box)

        self._voice = {"play": btn_play, "slider": slider, "time": time_lbl, "state": state_lbl, "bar": bar,
                       "offer_box": offer_box, "request": btn_request, "ctrl_box": v_ctrl_box,
                       "toggle": v_toggle, "cancel": v_cancel, "player": None,
                       "path": "", "dragging": False, "format_ms": format_ms}
        self._refresh_voice_state()

    def _ensure_voice_player(self, path: str):
        v = self._voice
        if v["player"] is None or v["path"] != path:
            if v["player"] is not None:
                v["player"].stop()
                v["player"].deleteLater()
            from .voice import VoicePlayer
            player = VoicePlayer(path, self)
            player.position.connect(self._on_voice_position)
            player.state_changed.connect(self._on_voice_state)
            v["player"], v["path"] = player, path
            v["slider"].setRange(0, player.duration_ms)
            v["slider"].setPageStep(max(1, player.duration_ms // 10))
            self._on_voice_position(0)
        return v["player"].playable

    def _refresh_voice_state(self):
        v = self._voice
        msg = self.msg
        state = msg.get("file_state", "done")
        is_me = bool(msg.get("is_me"))
        total = int(msg.get("file_size") or 0)
        done = int(msg.get("file_done") or 0)
        path = msg.get("content", "")
        bar, state_lbl = v["bar"], v["state"]
        v["offer_box"].setVisible(state == "offered")

        text, show_bar = "", False
        if state == "offered":
            text = f"Voice message · {format_size(total)} · Waiting for decision..."
        elif state == "expired":
            text = "Requested · waiting for the sender..." if (not is_me and self._request_pending(msg)) else "Timeout"
        elif state == "waiting":
            if is_me:
                text = "Voice message offered · waiting for receiver..."
            else:
                text, show_bar = "Waiting for sender...", True
                bar.setRange(0, 0)
        elif state == "reconnecting":
            percent = min(99, int(done * 100 / total)) if total else 0
            text = f"Reconnecting... {percent}%"
            show_bar = True
            bar.setRange(0, 100)
            bar.setValue(percent)
        elif state == "transferring":
            percent = min(100, int(done * 100 / total)) if total else 0
            text = f"{'Sending' if is_me else 'Receiving'} voice message... {percent}%"
            show_bar = True
            bar.setRange(0, 100)
            bar.setValue(percent)
        elif state == "paused":
            percent = min(99, int(done * 100 / total)) if total else 0
            who = ("Paused by sender" if not is_me else "Paused by receiver") if msg.get("file_paused_by") == "peer" else "Paused"
            text = f"{who} ({percent}%)"
            show_bar = total > 0
            if show_bar:
                bar.setRange(0, 100)
                bar.setValue(percent)
        elif state == "cancelled":
            if not is_me and self._request_pending(msg):
                text = "Requested · waiting for the sender..."
            else:
                cby = msg.get("file_cancelled_by")
                if cby == "me":
                    text = "Cancelled by you"
                elif cby == "peer":
                    text = "Cancelled by sender" if not is_me else "Cancelled by receiver"
                else:
                    text = "Cancelled"
        elif state == "rejected":
            if not is_me and self._request_pending(msg):
                text = "Requested · waiting for the sender..."
            else:
                text = "Rejected by receiver" if is_me else "You rejected this voice message"
        elif state == "failed":
            if done > 0 and total > 0:
                percent = min(99, int(done * 100 / total))
                text = f"{'Send' if is_me else 'Receive'} interrupted ({percent}%)"
                show_bar = True
                bar.setRange(0, 100)
                bar.setValue(percent)
            else:
                text = "Failed to send" if is_me else "Failed to receive"

        ready_state = state == "done" or (is_me and state not in ("rejected", "cancelled"))
        can_play = ready_state and bool(path) and (v["player"] is not None or os.path.exists(path))
        if can_play and not self._ensure_voice_player(path):
            text, can_play = "Voice message unavailable", False
        v["play"].setEnabled(can_play)
        v["slider"].setEnabled(can_play)
        v["bar"].setVisible(show_bar)
        state_lbl.setText(text)
        state_lbl.setVisible(bool(text))

        request_visible = self._can_request(msg)
        v["request"].setVisible(request_visible)
        if request_visible:
            pending = self._request_pending(msg)
            v["request"].setText("Requested" if pending else "Request")
            v["request"].setEnabled(not pending)
        has_ctrl = self._has_transfer_controls(msg)
        v["ctrl_box"].setVisible(has_ctrl)
        if has_ctrl:
            self._sync_transfer_toggle(v["toggle"], msg)

    def _on_voice_play(self, checked=False):
        player = self._voice["player"] if self._voice else None
        if player is not None:
            player.toggle()

    def _on_voice_state(self, playing: bool):
        btn = self._voice["play"]
        accent = theme.accent.link
        pad = "0px" if playing else "2px"
        btn.setStyleSheet(
            f"QPushButton {{ background-color: {accent}; color: {theme.text.on_accent}; border: none;"
            f" border-radius: 17px; font-size: 11pt; padding-left: {pad}; }}"
            f"QPushButton:disabled {{ background-color: rgba(128, 128, 128, 90); }}")
        if playing:
            btn.setText("")
            btn.setIcon(self._make_pause_icon(theme.text.on_accent))
            btn.setIconSize(QSize(14, 14))
        else:
            btn.setIcon(QIcon())
            btn.setText("▶")

    def _on_voice_position(self, ms: int):
        v = self._voice
        if not v["dragging"]:
            v["slider"].blockSignals(True)
            v["slider"].setValue(ms)
            v["slider"].blockSignals(False)
        total = v["player"].duration_ms if v["player"] is not None else 0
        v["time"].setText(f"{v['format_ms'](ms)} / {v['format_ms'](total)}")

    def _on_voice_slider_pressed(self):
        self._voice["dragging"] = True

    def _on_voice_slider_changed(self, value: int):
        v = self._voice
        if v["dragging"] and v["player"] is not None:
            v["time"].setText(f"{v['format_ms'](value)} / {v['format_ms'](v['player'].duration_ms)}")

    def _on_voice_slider_released(self):
        v = self._voice
        v["dragging"] = False
        if v["player"] is not None:
            v["player"].seek(v["slider"].value())

    def _sync_transfer_toggle(self, btn: QPushButton, msg: dict):
        state = msg.get("file_state", "done")
        is_me = bool(msg.get("is_me"))
        done = int(msg.get("file_done") or 0)
        if state in ("transferring", "reconnecting", "waiting"):
            can_pause = not (is_me and state == "waiting" and done == 0)
            self._set_toggle_icon(btn, "pause", enabled=can_pause, is_me=is_me)
            btn.setToolTip("Pause transfer" if can_pause else "Waiting for receiver to accept...")
        elif state == "paused":
            paused_by_peer = (msg.get("file_paused_by") == "peer")
            self._set_toggle_icon(btn, "play", enabled=not paused_by_peer, is_me=is_me)
            if paused_by_peer:
                who = "sender" if not is_me else "receiver"
                btn.setToolTip(f"Paused by {who} — waiting for them to resume")
            else:
                btn.setToolTip("Resume transfer")
        else:
            can_play = (bool(msg.get("content")) if is_me else True)
            self._set_toggle_icon(btn, "play", enabled=can_play, is_me=is_me)
            btn.setToolTip("Resume transfer")

    def refresh_file_state(self):
        if self._voice is not None:
            self._refresh_voice_state()
            return
        if self._file is None:
            return
        msg = self.msg
        state = msg.get("file_state", "done")
        is_me = bool(msg.get("is_me"))
        total = int(msg.get("file_size") or 0)
        done = int(msg.get("file_done") or 0)
        bar, state_lbl, button = self._file["bar"], self._file["state"], self._file["button"]
        offer_box, ctrl_box = self._file["offer_box"], self._file["ctrl_box"]
        offered = (state == "offered")
        has_ctrl = self._has_transfer_controls(msg)
        meta = format_size(total)
        state_lbl.setToolTip("")
        if msg.get("is_folder") and msg.get("file_count"):
            meta = f"{int(msg['file_count'])} files · {meta}"
        offer_box.setVisible(offered)
        ctrl_box.setVisible(has_ctrl)
        if has_ctrl:
            self._sync_transfer_toggle(self._file["toggle"], msg)

        if self._image_controls is not None:
            self._refresh_image()
            show_open = state == "done" and self.image_pixmap is None
            self._image_controls.setVisible(state != "done" or show_open)
            button.setVisible((not has_ctrl) and (show_open or self._can_request(msg)))
        else:
            button.setVisible((not offered) and (not has_ctrl))

        if offered:
            text = f"{meta} · Waiting for decision..."
            bar.hide()
        elif state == "expired":
            text = "Requested · waiting for the sender..." if (not is_me and self._request_pending(msg)) else "Timeout"
            bar.hide()
        elif state == "queued":
            text = f"{meta} · Queued"
            bar.hide()
        elif state == "waiting":
            if is_me:
                text = (f"{meta} · Waiting for receiver..." if self._image_controls is not None
                        else f"{meta} · Offered · waiting for receiver...")
                bar.hide()
            else:
                text = "Resuming..." if done > 0 else "Waiting for sender..."
                bar.setRange(0, 0)
                bar.show()
        elif state == "reconnecting":
            percent = min(99, int(done * 100 / total)) if total else 0
            text = f"Reconnecting... {percent}%"
            sizes = f"{format_size(done)} / {format_size(total)}"
            if self._image_controls is not None:
                state_lbl.setToolTip(sizes)
            else:
                text = f"{text} · {sizes}"
            bar.setRange(0, 100)
            bar.setValue(percent)
            bar.show()
        elif state == "paused":
            percent = min(99, int(done * 100 / total)) if total else 0
            who = ("Paused by sender" if not is_me else "Paused by receiver") if msg.get("file_paused_by") == "peer" else "Paused"
            sizes = f"{format_size(done)} / {format_size(total)}"
            if self._image_controls is not None:
                text = f"{who} · {percent}%"
                state_lbl.setToolTip(sizes)
            else:
                text = f"{who} ({percent}%) · {sizes}"
            if total > 0:
                bar.setRange(0, 100)
                bar.setValue(percent)
                bar.show()
            else:
                bar.hide()
        elif state == "cancelled":
            bar.hide()
            if not is_me and self._request_pending(msg):
                text = "Requested · waiting for the sender..."
            else:
                cby = msg.get("file_cancelled_by")
                if cby == "me":
                    text = "Cancelled by you"
                elif cby == "peer":
                    text = "Cancelled by sender" if not is_me else "Cancelled by receiver"
                else:
                    text = "Cancelled"
        elif state == "transferring":
            percent = min(100, int(done * 100 / total)) if total else 0
            text = f"{'Sending...' if is_me else 'Receiving...'} {percent}%"
            sizes = f"{format_size(done)} / {format_size(total)}"
            if self._image_controls is not None:
                state_lbl.setToolTip(sizes)
            else:
                text = f"{text} · {sizes}"
            bar.setRange(0, 100)
            bar.setValue(percent)
            bar.show()
        elif state == "done":
            text = meta
            bar.hide()
        elif state == "rejected":
            text = "Rejected by receiver" if is_me else "You rejected this file"
            bar.hide()
            if not is_me and self._request_pending(msg):
                text = "Requested · waiting for the sender..."
        else:
            if done > 0 and total > 0:
                percent = min(99, int(done * 100 / total))
                prefix = "Send interrupted" if is_me else "Receive interrupted"
                sizes = f"{format_size(done)} / {format_size(total)}"
                if self._image_controls is not None:
                    text = f"Interrupted · {percent}%"
                    state_lbl.setToolTip(sizes)
                else:
                    text = f"{prefix} ({percent}%) · {sizes}"
                bar.setRange(0, 100)
                bar.setValue(percent)
                bar.show()
            else:
                text = "Failed to send" if is_me else "Failed to receive"
                bar.hide()
        state_lbl.setText(text)

        if has_ctrl:
            return
        self._apply_file_button_style(button, primary=is_me)
        if self._can_request(msg):
            pending = self._request_pending(msg)
            button.setText("Requested" if pending else "Request")
            button.setToolTip("Ask the sender to send this again")
            button.setEnabled(not pending)
            return
        button.setText("Open folder" if msg.get("is_folder") else "Open")
        button.setToolTip("")

        path = msg.get("content", "")
        can_open = (state == "done" or is_me) and bool(path)
        if can_open and state in ("transferring", "reconnecting") and button.isEnabled():
            pass
        else:
            button.setEnabled(can_open and os.path.exists(path))

    @staticmethod
    def _request_pending(msg: dict) -> bool:
        at = msg.get("file_requested_at")
        return isinstance(at, (int, float)) and 0 <= time.time() - at < REQUEST_COOLDOWN

    def _build_side_meta(self, timestamp: str, status, is_me: bool):
        has_status = bool(is_me and status)
        if not timestamp and not has_status:
            return None
        box = QWidget()
        box.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 2)
        lay.setSpacing(1)
        align = Qt.AlignmentFlag.AlignRight if is_me else Qt.AlignmentFlag.AlignLeft

        if has_status:
            status_lbl = StatusIndicator(status)
            lay.addWidget(status_lbl, alignment=align)
            self.status_label = status_lbl

        if timestamp:
            time_lbl = plain_label(timestamp)
            time_lbl.setFont(qfont("Regular", 7))
            time_lbl.setStyleSheet(f"color: {theme.text.muted}; background: transparent;")
            lay.addWidget(time_lbl, alignment=align)

        return box

    def _build_reply_button(self, msg: dict) -> QPushButton:
        reply_btn = QPushButton("↩")
        reply_btn.setFixedSize(24, 24)
        reply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        reply_btn.setToolTip("Reply to this message")
        reply_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.bubble_button.background};
                color: {theme.bubble_button.text};
                border: none;
                border-radius: 12px;
                font-size: 10pt;
            }}
            QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}
        """)
        reply_btn.clicked.connect(lambda checked=False, m=msg: self.reply_clicked.emit(m))
        reply_btn.hide()
        return reply_btn

    def _can_forward(self, target_msg: dict = None) -> bool:
        m = target_msg if target_msg is not None else self.msg
        msg_type = m.get("type", "text")
        if msg_type == "text":
            return bool(m.get("content"))
        if msg_type == "image":
            return bool(m.get("content")) and (m.get("is_me") or m.get("file_state", "done") == "done")
        if msg_type == "file" and not m.get("is_folder"):
            path = m.get("content") or ""
            return bool(path) and (m.get("is_me") or m.get("file_state", "done") == "done")
        return False

    def all_messages(self) -> list:
        return list(self.album_msgs) if self.album_msgs else [self.msg]

    def set_selection_state(self, active: bool, selected: bool = False):
        self._selection_mode = bool(active)
        self._selected = bool(active and selected)
        if self._select_indicator is not None:
            if active:
                if self._selected:
                    check_pm = icons.pixmap("check", 12, tint=theme.text.on_accent)
                    if check_pm is not None:
                        self._select_indicator.setPixmap(check_pm)
                    else:
                        self._select_indicator.setText("✓")
                    self._select_indicator.setStyleSheet(
                        f"background-color: {theme.composer.send_background}; color: {theme.text.on_accent};"
                        " border: none; border-radius: 11px; font-size: 9.5pt; font-weight: bold;"
                    )
                else:
                    self._select_indicator.clear()
                    self._select_indicator.setStyleSheet(
                        f"background: transparent; border: 2px solid {theme.text.muted}; border-radius: 11px;"
                    )
                self._select_indicator.show()
            else:
                self._select_indicator.hide()
        for area in (self._bubble_frame, self._quote_block):
            if area is not None:
                area.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, self._selection_mode)
        if self._selection_mode:
            if self._reply_btn is not None:
                self._reply_btn.hide()
            if self._react_btn is not None:
                self._react_btn.hide()
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.unsetCursor()
        if self._selected:
            r, g, b, _a = qcolor_text(theme.accent.link)
            self.setStyleSheet(f"background-color: rgba({r}, {g}, {b}, 36); border-radius: 8px;")
        else:
            self.setStyleSheet("background: transparent;")

    def _build_reaction_strip(self, frame, column):
        self._frame = frame
        self._frame.installEventFilter(self)
        self._strip = QWidget()
        self._strip.setStyleSheet("background: transparent;")
        self._strip.setFixedHeight(23)
        self._strip.hide()
        column.addWidget(self._strip)

        self._chips = QLabel(self)
        self._chips.setStyleSheet(
            f"QLabel {{ background: transparent; color: {theme.text.primary};"
            f" border: none; padding: 0 2px; font-size: 14pt; }}"
            f"QToolTip {{ font-size: 9pt; }}")
        self._chips.setFixedHeight(24)
        self._chips.hide()
        self._chips.raise_()
        self._react_btn = QPushButton()
        self._react_btn.setFixedSize(24, 24)
        self._react_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._react_btn.setToolTip("React")
        icon = icons.icon("emoji", 14, tint=theme.bubble_button.text)
        if icon is not None:
            self._react_btn.setIcon(icon)
        else:
            self._react_btn.setText("\u263a")
        self._react_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.bubble_button.background};
                color: {theme.bubble_button.text};
                border: none;
                border-radius: 12px;
                padding: 0;
            }}
            QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}
        """)
        self._react_btn.clicked.connect(self._on_react_clicked)
        self._react_btn.hide()

    def _on_react_clicked(self):
        below = self._react_btn.mapToGlobal(QPoint(0, self._react_btn.height()))
        self.react_clicked.emit(self.msg, below)

    def _position_reaction_chip(self):
        if not hasattr(self, "_chips") or not hasattr(self, "_frame") or not self._chips.isVisible():
            return
        pos = self._frame.mapTo(self, QPoint(0, self._frame.height()))
        frame_w = self._frame.width()
        chip_w = self._chips.width()
        if self.msg.get("is_me", False):
            x = pos.x() + max(0, frame_w - chip_w - 8)
        else:
            x = pos.x() + min(8, max(0, frame_w - chip_w))
        max_x = max(0, self.width() - chip_w)
        x = max(0, min(x, max_x))
        y = max(0, pos.y())
        self._chips.move(x, y)
        self._chips.raise_()

    def eventFilter(self, obj, event):
        if obj is getattr(self, "_frame", None) and event.type() in (QEvent.Type.Move, QEvent.Type.Resize):
            self._position_reaction_chip()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_reaction_chip()

    def showEvent(self, event):
        super().showEvent(event)
        self._position_reaction_chip()

    def set_reactions(self, view: dict):
        if self._react_btn is None:
            return
        total = sum(len(names) for names in view.values())
        if total:
            top = sorted(view, key=lambda e: -len(view[e]))[:3]
            self._chips.setText("".join(top) + (f" {total}" if total > 1 else ""))
            names_only = list(dict.fromkeys(n for names in view.values() for n in names))
            self._chips.setToolTip(plain_tooltip(", ".join(names_only)))
            self._chips.adjustSize()
            self._strip.setMinimumWidth(8 + self._chips.width())
        else:
            self._strip.setMinimumWidth(0)
        self._chips.setVisible(bool(total))
        self._strip.setVisible(bool(total))
        if hasattr(self, "_row_layout"):
            if total:
                self._row_layout.setContentsMargins(0, 4 if self._show_name else 2, 0, 0)
            else:
                self._row_layout.setContentsMargins(0, 4 if self._show_name else 2, 0, 3)
        if total:
            self._position_reaction_chip()
            QTimer.singleShot(0, self, self._position_reaction_chip)

    def enterEvent(self, event):
        if not self._selection_mode:
            self._reply_btn.show()
            if self._react_btn is not None:
                self._react_btn.show()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._reply_btn.hide()
        if self._react_btn is not None:
            self._react_btn.hide()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if self._selection_mode and event.button() == Qt.MouseButton.LeftButton:
            self.select_requested.emit(self)
            event.accept()
            return
        super().mousePressEvent(event)

    @staticmethod
    def _on_left_click(callback):
        def handler(event):
            if event.button() == Qt.MouseButton.LeftButton:
                callback()
            else:
                event.ignore()
        return handler

    def _on_context_requested(self, pos):
        if self._selection_mode:
            return
        child = self.childAt(pos)
        if child is None:
            return
        if not any(child is area or area.isAncestorOf(child) for area in self._menu_areas):
            return
        self._show_context_menu(self.mapToGlobal(pos))

    def _show_context_menu(self, global_pos, target_msg: dict = None):
        m = target_msg if target_msg is not None else self.msg
        msg_type = m.get("type", "text")
        menu = QMenu(self)
        try:
            menu.setStyleSheet(f"""
                QMenu {{ background-color: {theme.popup.background}; color: {theme.text.primary}; border: 1px solid {theme.border.default}; }}
                QMenu::item:selected {{ background-color: {theme.popup.item_hover}; }}
            """)

            img_path = (m.get("content") or "") if (m.get("is_me") or m.get("file_state", "done") == "done") else ""
            can_copy_image = msg_type == "image" and bool(img_path) and (
                self.album_msgs is not None or self.image_pixmap is not None
            )
            act_copy = menu.addAction("Copy") if msg_type == "text" or can_copy_image else None
            act_reply = menu.addAction("Reply")
            act_forward = menu.addAction("Forward") if self._can_forward(m) else None
            act_select = menu.addAction("Select")
            act_delete = menu.addAction("Delete")

            chosen = menu.exec(global_pos)
        finally:
            if _qt_is_valid(menu):
                menu.deleteLater()
        if chosen is None or not _qt_is_valid(self):
            return
        if chosen is act_copy:
            self._copy_content(m)
        elif chosen is act_reply:
            self.reply_clicked.emit(m)
        elif chosen is act_forward:
            self.forward_requested.emit(m)
        elif chosen is act_select:
            self.select_requested.emit(self)
        elif chosen is act_delete:
            self.delete_requested.emit(m)

    def _copy_content(self, target_msg: dict = None):
        m = target_msg if target_msg is not None else self.msg
        content = m.get("content", "")
        if m.get("type") == "image":
            path = (m.get("content") or "") if (m.get("is_me") or m.get("file_state", "done") == "done") else ""
            if not path:
                return
            from core import vault_media as vault_media
            pixmap = vault_media.load_qpixmap(path)
            if not pixmap.isNull():
                QApplication.clipboard().setPixmap(pixmap)
        else:
            QApplication.clipboard().setText(content)
