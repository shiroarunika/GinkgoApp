from PySide6.QtWidgets import (
    QWidget,
    QLabel,
    QPushButton,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
    QSplitter,
    QVBoxLayout,
    QHBoxLayout,
    QScrollArea,
    QLineEdit,
    QSizePolicy,
)
from PySide6.QtCore import QEasingCurve, QEvent, QPropertyAnimation, QSize, Qt, QTimer
from PySide6.QtGui import QColor

from data.handled_log import log_handled as _log_handled

from utils import icons as icons
from appearance import scrollbar_stylesheet, theme, qfont
from config import reader as configreader

from ..helpers import AVATAR_SIZE
from ..scroll import ChatScrollBar, ScrollManager
from ..constants import (INPUT_BAR_PADDING, INPUT_MIN_HEIGHT,
                         SIDEBAR_DEFAULT_WIDTH, SIDEBAR_MAX_WIDTH, SIDEBAR_MIN_WIDTH)
from ..attachment_strip import AttachmentStrip
from ..chat_input import ChatInput
from ..header_profile import HeaderProfileArea
from ..search_bar import ChatSearchBar
from ..vpn_badge import make_vpn_badge
from ..widgets import EmojiPanel


REFRESH_PEERS_COOLDOWN_MS = 5000

SIDEBAR_CONTROL_HEIGHT = 32

HEADER_TEXT_LINE_PAD = 4
INPUT_ICON_SIZE = 22

PROFILE_AVATAR_SIZE = 36


class _JumpToPresentButton(QPushButton):

    BOTTOM_MARGIN = 14

    def __init__(self, scroll_area: QScrollArea):
        super().__init__(scroll_area)
        self._scroll_area = scroll_area
        self.setObjectName("jumpToPresentButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(34)
        self.setFont(qfont("SemiBold", 8.5))
        ic = icons.icon("down", 14, tint=theme.bubble_button.text)
        if ic is not None:
            self.setIcon(ic)
            self.setIconSize(QSize(14, 14))
            self.setText("  Jump to present")
        else:
            self.setText("↓  Jump to present")
        self.setStyleSheet(f"""
            QPushButton#jumpToPresentButton {{
                background-color: {theme.bubble_button.background};
                color: {theme.bubble_button.text};
                border: 1px solid {theme.border.default};
                border-radius: 17px;
                padding: 0 16px;
            }}
            QPushButton#jumpToPresentButton:hover {{
                background-color: {theme.bubble_button.hover};
                color: {theme.bubble_button.text};
            }}
            QPushButton#jumpToPresentButton:pressed {{
                background-color: {theme.bubble_button.pressed};
                color: {theme.bubble_button.text};
            }}
        """)
        self._fade_anim = None
        self._fading_out = False
        self.restore_shadow()
        self.adjustSize()
        self.hide()
        scroll_area.installEventFilter(self)

    def restore_shadow(self):
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(12)
        shadow.setOffset(0, 2)
        shadow.setColor(QColor(0, 0, 0, 25))
        self.setGraphicsEffect(shadow)

    def _stop_fade(self):
        anim, self._fade_anim = self._fade_anim, None
        if anim is not None:
            try:
                anim.stop()
                anim.deleteLater()
            except RuntimeError:
                _log_handled("[BUILD_UI] _stop_fade | Could not stop fade animation")
        self._fading_out = False

    def fade_in(self, duration: int = 120):
        if configreader.remove_animations:
            self._stop_fade()
            self.restore_shadow()
            self.show()
            self.raise_()
            return
        if self.isVisible() and not self._fading_out and self._fade_anim is None:
            return
        cur_op = 0.0
        eff = self.graphicsEffect()
        if isinstance(eff, QGraphicsOpacityEffect):
            cur_op = float(eff.opacity())
        self._stop_fade()
        eff = QGraphicsOpacityEffect(self)
        eff.setOpacity(cur_op)
        self.setGraphicsEffect(eff)
        self.show()
        self.raise_()
        anim = QPropertyAnimation(eff, b"opacity", self)
        anim.setDuration(duration)
        anim.setStartValue(cur_op)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade_anim = anim

        def _done():
            if self._fade_anim is not anim:
                return
            self._fade_anim = None
            anim.deleteLater()
            self.restore_shadow()

        anim.finished.connect(_done)
        anim.start()

    def fade_out(self, duration: int = 120):
        if configreader.remove_animations:
            self._stop_fade()
            self.hide()
            self.restore_shadow()
            return
        if not self.isVisible() or self._fading_out:
            return
        cur_op = 1.0
        eff = self.graphicsEffect()
        if isinstance(eff, QGraphicsOpacityEffect):
            cur_op = float(eff.opacity())
        self._stop_fade()
        self._fading_out = True
        eff = QGraphicsOpacityEffect(self)
        eff.setOpacity(cur_op)
        self.setGraphicsEffect(eff)
        anim = QPropertyAnimation(eff, b"opacity", self)
        anim.setDuration(duration)
        anim.setStartValue(cur_op)
        anim.setEndValue(0.0)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade_anim = anim

        def _done():
            if self._fade_anim is not anim:
                return
            self._fade_anim = None
            self._fading_out = False
            anim.deleteLater()
            self.hide()
            self.restore_shadow()

        anim.finished.connect(_done)
        anim.start()

    def reposition(self):
        vp = self._scroll_area.viewport().geometry()
        if vp.width() <= 0 or vp.height() <= 0:
            return
        self.adjustSize()
        x = vp.x() + max(8, (vp.width() - self.width()) // 2)
        y = vp.y() + max(8, vp.height() - self.height() - self.BOTTOM_MARGIN)
        self.move(x, y)

    def eventFilter(self, watched, event):
        if watched is self._scroll_area and event.type() == QEvent.Type.Resize:
            self.reposition()
        return super().eventFilter(watched, event)


class BuildUIMixin:

    def _build_ui(self):
        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setHandleWidth(1)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setStyleSheet(f"""
            QSplitter::handle {{ background-color: {theme.border.default}; }}
            QSplitter::handle:hover {{ background-color: {theme.border.splitter_hover}; }}
        """)

        self.sidebar = self._build_sidebar()
        self.chat_area = self._build_chat_area()

        self.splitter.addWidget(self.sidebar)
        self.splitter.addWidget(self.chat_area)
        self.sidebar.setMinimumWidth(SIDEBAR_MIN_WIDTH)
        self.sidebar.setMaximumWidth(SIDEBAR_MAX_WIDTH)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([SIDEBAR_DEFAULT_WIDTH, 900 - SIDEBAR_DEFAULT_WIDTH])

        root_layout.addWidget(self.splitter)

    def sidebar_width(self):
        try:
            return self.sidebar.width()
        except RuntimeError:
            return None

    def apply_sidebar_width(self, width):
        if not isinstance(width, int) or isinstance(width, bool):
            return
        width = max(SIDEBAR_MIN_WIDTH, min(SIDEBAR_MAX_WIDTH, width))
        total = max(self.splitter.width(), 900)
        self.splitter.setSizes([width, max(1, total - width)])

    def _build_sidebar(self) -> QWidget:
        sidebar = QWidget()
        sidebar.setObjectName("chatSidebar")
        sidebar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        sidebar.setStyleSheet(theme.stylesheet_for("sidebar_peer_list"))

        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        header = QWidget()
        header.setFixedHeight(60)
        header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        header.setStyleSheet(f"background-color: {theme.sidebar.row_background};")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(10, 10, 10, 10)

        self.my_pp_label = QLabel()
        self.my_pp_label.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        self.my_pp_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.my_pp_label.setToolTip("Click to change your profile photo")
        self.my_pp_label.setStyleSheet("background: transparent;")
        self.my_pp_label.mousePressEvent = lambda event: self.profile.change_picture(self)
        header_layout.addWidget(self.my_pp_label)
        header_layout.addSpacing(5)

        self.my_name_label = QLabel(self.username)
        self.my_name_label.setFont(qfont("SemiBold", 12))
        self.my_name_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.my_name_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.my_name_label.setToolTip("Click to change your name")
        self.my_name_label.mousePressEvent = lambda event: self.profile.change_username(self)
        self.my_name_label.setStyleSheet("padding-top: 4px; background: transparent;")
        header_layout.addWidget(self.my_name_label, stretch=1)
        layout.addWidget(header)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(6, 6, 6, 0)
        action_row.setSpacing(8)
        self.btn_new_group = QPushButton()
        self._set_labeled_icon(self.btn_new_group, "create", "New Group", "👥")
        self.btn_new_group.clicked.connect(self._open_create_group_dialog)
        self.btn_new_broadcast = QPushButton()
        self._set_labeled_icon(self.btn_new_broadcast, "broadcast", "Broadcast", "📢")
        self.btn_new_broadcast.clicked.connect(self._open_create_broadcast_dialog)
        for b in (self.btn_new_group, self.btn_new_broadcast):
            b.setFixedHeight(SIDEBAR_CONTROL_HEIGHT)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(f"""
                QPushButton {{
                    background-color: {theme.sidebar_button.background};
                    color: {theme.text.primary};
                    border: 1px solid {theme.border.default};
                    border-radius: {SIDEBAR_CONTROL_HEIGHT // 2}px;
                    padding: 0 14px; font-size: 8pt;
                }}
                QPushButton:hover {{ background-color: {theme.sidebar_button.hover}; }}
                QPushButton:pressed {{ background-color: {theme.sidebar_button.pressed}; }}
            """)
            action_row.addWidget(b)
        layout.addLayout(action_row)

        search_row = QHBoxLayout()
        search_row.setContentsMargins(6, 6, 6, 6)
        search_row.setSpacing(6)

        self.peer_search = QLineEdit()
        self.peer_search.setPlaceholderText("Search contact...")
        self.peer_search.textChanged.connect(self._on_peer_search_changed)
        self.peer_search.setFixedHeight(SIDEBAR_CONTROL_HEIGHT)
        self.peer_search.setStyleSheet(f"""
            QLineEdit {{
                background-color: {theme.sidebar.search_background}; color: {theme.text.primary};
                border: 1px solid {theme.sidebar.search_border};
                border-radius: {SIDEBAR_CONTROL_HEIGHT // 2}px;
                padding: 0 14px;
            }}
            QLineEdit:focus {{ border: 1px solid {theme.dialog.input_focus}; }}
        """)
        search_row.addWidget(self.peer_search, stretch=1)

        self.btn_refresh_peers = QPushButton()
        self._set_button_icon(self.btn_refresh_peers, "refresh", "🔄", 16)
        self.btn_refresh_peers.setFixedSize(SIDEBAR_CONTROL_HEIGHT, SIDEBAR_CONTROL_HEIGHT)
        self.btn_refresh_peers.setToolTip("Announce yourself again (broadcast discovery) and look for peers")
        self.btn_refresh_peers.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh_peers.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.sidebar_button.background};
                color: {theme.text.primary};
                border: 1px solid {theme.border.default};
                border-radius: {SIDEBAR_CONTROL_HEIGHT // 2}px; padding: 0;
            }}
            QPushButton:hover {{ background-color: {theme.sidebar_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.sidebar_button.pressed}; }}
            QPushButton:disabled {{ background-color: {theme.sidebar_button.background}; color: {theme.text.muted}; }}
        """)
        self.btn_refresh_peers.clicked.connect(self._refresh_peers_clicked)
        search_row.addWidget(self.btn_refresh_peers)
        layout.addLayout(search_row)

        self.incognito_select_bar = QWidget()
        self.incognito_select_bar.setObjectName("incognitoSelectBar")
        self.incognito_select_bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.incognito_select_bar.setStyleSheet(f"""
            QWidget#incognitoSelectBar {{
                background-color: {theme.header.background};
                border-top: 1px solid {theme.border.default};
                border-bottom: 1px solid {theme.border.default};
            }}
        """)
        incog_bar_lay = QVBoxLayout(self.incognito_select_bar)
        incog_bar_lay.setContentsMargins(10, 8, 10, 8)
        incog_bar_lay.setSpacing(6)
        self.lbl_incog_select = QLabel("Incognito · Select 1 online peer")
        self.lbl_incog_select.setFont(qfont("SemiBold", 8.5))
        self.lbl_incog_select.setStyleSheet(f"color: {theme.accent.link}; background: transparent;")
        self.lbl_incog_select.setWordWrap(True)
        incog_bar_lay.addWidget(self.lbl_incog_select)

        incog_btn_row = QHBoxLayout()
        incog_btn_row.setContentsMargins(0, 0, 0, 0)
        incog_btn_row.setSpacing(6)
        self.btn_incog_start = QPushButton("Start")
        self.btn_incog_start.setFixedHeight(26)
        self.btn_incog_start.setEnabled(False)
        self.btn_incog_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_incog_start.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.dialog_button.primary_background};
                color: {theme.dialog_button.primary_text};
                border: none; border-radius: 8px; padding: 0 12px; font-size: 8.5pt; font-weight: bold;
            }}
            QPushButton:hover {{ background-color: {theme.dialog_button.primary_hover}; }}
            QPushButton:pressed {{ background-color: {theme.dialog_button.primary_pressed}; }}
            QPushButton:disabled {{ background-color: {theme.bubble_button.background}; color: {theme.text.muted}; }}
        """)
        self.btn_incog_start.clicked.connect(self._confirm_incognito_selection)

        self.btn_incog_cancel = QPushButton("Cancel")
        self.btn_incog_cancel.setFixedHeight(26)
        self.btn_incog_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_incog_cancel.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.bubble_button.background};
                color: {theme.bubble_button.text};
                border: none; border-radius: 8px; padding: 0 12px; font-size: 8.5pt;
            }}
            QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}
        """)
        self.btn_incog_cancel.clicked.connect(self._cancel_incognito_selection)
        incog_btn_row.addWidget(self.btn_incog_start)
        incog_btn_row.addWidget(self.btn_incog_cancel)
        incog_btn_row.addStretch(1)
        incog_bar_lay.addLayout(incog_btn_row)
        self.incognito_select_bar.hide()
        layout.addWidget(self.incognito_select_bar)

        self.peer_scroll = QScrollArea()
        self.peer_scroll.setWidgetResizable(True)
        self.peer_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.peer_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }" + scrollbar_stylesheet())
        self.peer_scroll.viewport().setStyleSheet("background: transparent;")

        self.peer_list_container = QWidget()
        self.peer_list_container.setStyleSheet("background: transparent;")
        self.peer_list_layout = QVBoxLayout(self.peer_list_container)
        self.peer_list_layout.setContentsMargins(0, 0, 0, 0)
        self.peer_list_layout.setSpacing(0)
        self.peer_list_layout.addStretch(1)

        self.peer_scroll.setWidget(self.peer_list_container)
        layout.addWidget(self.peer_scroll, stretch=1)

        return sidebar

    def _refresh_peers_clicked(self):
        self.btn_refresh_peers.setEnabled(False)
        QTimer.singleShot(REFRESH_PEERS_COOLDOWN_MS, self.btn_refresh_peers,
                          lambda: self.btn_refresh_peers.setEnabled(True))
        self.net.refresh_discovery()

    def _build_chat_area(self) -> QWidget:
        chat_area = QWidget()
        chat_area.setStyleSheet(theme.stylesheet_for("main_window"))

        layout = QVBoxLayout(chat_area)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.chat_header = QWidget()
        self.chat_header.setFixedHeight(58)
        self.chat_header.setObjectName("chatHeader")
        self.chat_header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.chat_header.setStyleSheet(f"""
            QWidget#chatHeader {{
                background-color: {theme.header.background};
                border-bottom: 1px solid {theme.border.default};
            }}
        """)
        self.chat_header.hide()
        self.chat_header_layout = QHBoxLayout(self.chat_header)
        self.chat_header_layout.setContentsMargins(7, 5, 15, 5)
        self.chat_header_layout.setSpacing(6)

        self.chat_header_profile = HeaderProfileArea()
        self.chat_header_profile.clicked.connect(self._on_profile_clicked)
        self.chat_header_layout.addWidget(self.chat_header_profile)

        self.chat_header_avatar = QLabel()
        self.chat_header_avatar.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        self.chat_header_avatar.setStyleSheet("background: transparent;")
        self.chat_header_profile.body.addWidget(self.chat_header_avatar)

        header_text_layout = QVBoxLayout()
        header_text_layout.setContentsMargins(0, 0, 0, 0)
        header_text_layout.setSpacing(0)
        self.chat_header_name = QLabel("Select a contact to start chatting")
        self.chat_header_name.setFont(qfont("SemiBold", 10))
        self.chat_header_name.setStyleSheet(f"color: {theme.text.primary}; background: transparent; padding: 0; margin: 0;")
        self.chat_header_name.setContentsMargins(0, 0, 0, 0)
        self.chat_header_status = QLabel("")
        self.chat_header_status.setFont(qfont("Regular", 8))
        self.chat_header_status.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; padding: 0; margin: 0;")
        self.chat_header_status.setContentsMargins(0, 0, 0, 0)
        for lbl, align in ((self.chat_header_name, Qt.AlignmentFlag.AlignBottom),
                           (self.chat_header_status, Qt.AlignmentFlag.AlignTop)):
            lbl.setAlignment(align | Qt.AlignmentFlag.AlignLeft)
            lbl.setFixedHeight(lbl.fontMetrics().ascent() + lbl.fontMetrics().descent() + HEADER_TEXT_LINE_PAD)
        self.chat_header_vpn = make_vpn_badge()
        self.chat_header_vpn.hide()
        header_name_row = QHBoxLayout()
        header_name_row.setContentsMargins(0, 0, 0, 0)
        header_name_row.setSpacing(6)
        header_name_row.addWidget(self.chat_header_name)
        header_name_row.addWidget(self.chat_header_vpn, 0, Qt.AlignmentFlag.AlignVCenter)
        header_name_row.addStretch(1)
        header_text_layout.addLayout(header_name_row)
        header_text_layout.addWidget(self.chat_header_status)
        self.chat_header_profile.body.addLayout(header_text_layout)
        self.btn_verify_peer = QPushButton("Verify")
        self.btn_verify_peer.setFixedHeight(22)
        self.btn_verify_peer.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_verify_peer.setToolTip("This peer's ID key or IP changed. Click to review.")
        self.btn_verify_peer.setStyleSheet(
            f"QPushButton {{ background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};"
            f" border: none; border-radius: 6px; padding: 0 8px; font-size: 7pt; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}"
        )
        self.btn_verify_peer.clicked.connect(self._on_verify_peer_clicked)
        self.btn_verify_peer.hide()
        self.chat_header_layout.addWidget(self.btn_verify_peer, 0, Qt.AlignmentFlag.AlignVCenter)
        self.chat_header_layout.addStretch(1)

        self.btn_search = QPushButton()
        self.btn_search.setFixedSize(32, 32)
        self.btn_search.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_search.setToolTip("Search in chat (Ctrl+F)")
        self.btn_search.setStyleSheet(
            f"QPushButton {{ background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};"
            f" border: none; border-radius: 8px; padding: 0px; font-size: 11pt; }}"
            f"QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}"
            f"QPushButton:disabled {{ background-color: {theme.bubble_button.background}; color: {theme.text.muted}; }}"
        )
        self._set_button_icon(self.btn_search, "search", "🔍", 16)
        self.btn_search.clicked.connect(self._toggle_chat_search)
        self.btn_search.hide()
        self.chat_header_layout.addWidget(self.btn_search)

        self.btn_call = QPushButton()
        self.btn_call.setFixedSize(32, 32)
        self.btn_call.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_call.setToolTip("Voice call")
        self.btn_call.setStyleSheet(
            f"QPushButton {{ background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};"
            f" border: none; border-radius: 8px; padding: 0px; font-size: 11pt; }}"
            f"QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}"
            f"QPushButton:disabled {{ background-color: {theme.bubble_button.background}; color: {theme.text.muted}; }}"
        )
        self._set_button_icon(self.btn_call, "phone", "📞", 18)
        self.btn_call.clicked.connect(self._on_call_clicked)
        self.btn_call.hide()
        self.chat_header_layout.addWidget(self.btn_call)

        self.btn_add_person = QPushButton("+ Add Person")
        self.btn_add_person.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add_person.setStyleSheet(
            f"QPushButton {{ background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};"
            f" border: none; border-radius: 8px; padding: 4px 10px; font-size: 8pt; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}"
        )
        self.btn_add_person.clicked.connect(self._add_person_to_group)
        self.btn_add_person.hide()
        self.chat_header_layout.addWidget(self.btn_add_person)

        self.btn_end_incognito = QPushButton("End Incognito")
        self.btn_end_incognito.setFixedHeight(28)
        self.btn_end_incognito.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_end_incognito.setToolTip("End this incognito session and delete messages on both sides")
        self.btn_end_incognito.setStyleSheet(
            f"QPushButton {{ background-color: {theme.alert.reject_background}; color: {theme.text.on_accent};"
            f" border: none; border-radius: 8px; padding: 0 12px; font-size: 8pt; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.alert.reject_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.alert.reject_pressed}; }}"
        )
        self.btn_end_incognito.clicked.connect(self._end_active_incognito_clicked)
        self.btn_end_incognito.hide()
        self.chat_header_layout.addWidget(self.btn_end_incognito)

        layout.addWidget(self.chat_header)

        self.selection_header = QWidget()
        self.selection_header.setFixedHeight(58)
        self.selection_header.setObjectName("selectionHeader")
        self.selection_header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.selection_header.setStyleSheet(
            f"QWidget#selectionHeader {{"
            f" background-color: {theme.header.background};"
            f" border-bottom: 1px solid {theme.border.default};"
            f"}}"
        )
        sel_lay = QHBoxLayout(self.selection_header)
        sel_lay.setContentsMargins(12, 5, 15, 5)
        sel_lay.setSpacing(8)

        sel_btn_style = (
            f"QPushButton {{ background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};"
            f" border: none; border-radius: 8px; padding: 0 12px; font-size: 8.5pt; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}"
            f"QPushButton:disabled {{ background-color: {theme.bubble_button.background}; color: {theme.text.muted}; }}"
        )
        sel_icon_style = (
            f"QPushButton {{ background-color: {theme.bubble_button.background}; color: {theme.bubble_button.text};"
            f" border: none; border-radius: 8px; padding: 0px; font-size: 10pt; }}"
            f"QPushButton:hover {{ background-color: {theme.bubble_button.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.bubble_button.pressed}; }}"
            f"QPushButton:disabled {{ background-color: {theme.bubble_button.background}; color: {theme.text.muted}; }}"
        )

        self.btn_sel_cancel = QPushButton()
        self.btn_sel_cancel.setFixedSize(32, 32)
        self.btn_sel_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sel_cancel.setToolTip("Cancel selection (Esc)")
        self.btn_sel_cancel.setStyleSheet(sel_icon_style)
        self._set_button_icon(self.btn_sel_cancel, "close", "✕", size=14)
        self.btn_sel_cancel.clicked.connect(self._exit_selection_mode)
        sel_lay.addWidget(self.btn_sel_cancel)

        self.lbl_sel_count = QLabel("0 selected")
        self.lbl_sel_count.setFont(qfont("SemiBold", 10))
        self.lbl_sel_count.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        sel_lay.addWidget(self.lbl_sel_count)
        sel_lay.addStretch(1)

        self.btn_sel_reply = QPushButton("↩  Reply")
        self.btn_sel_reply.setFixedHeight(32)
        self.btn_sel_reply.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sel_reply.setToolTip("Reply to selected message")
        self.btn_sel_reply.setStyleSheet(sel_btn_style)
        self.btn_sel_reply.clicked.connect(self._selection_reply)
        sel_lay.addWidget(self.btn_sel_reply)

        self.btn_sel_forward = QPushButton("↪  Forward")
        self.btn_sel_forward.setFixedHeight(32)
        self.btn_sel_forward.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sel_forward.setToolTip("Forward selected messages")
        self.btn_sel_forward.setStyleSheet(sel_btn_style)
        self.btn_sel_forward.clicked.connect(self._selection_forward)
        sel_lay.addWidget(self.btn_sel_forward)

        self.btn_sel_copy = QPushButton()
        self.btn_sel_copy.setFixedSize(32, 32)
        self.btn_sel_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sel_copy.setToolTip("Copy selected messages")
        self.btn_sel_copy.setStyleSheet(sel_icon_style)
        self._set_button_icon(self.btn_sel_copy, "copy", "⧉", size=16)
        self.btn_sel_copy.clicked.connect(self._selection_copy)
        sel_lay.addWidget(self.btn_sel_copy)

        self.btn_sel_delete = QPushButton()
        self.btn_sel_delete.setFixedSize(32, 32)
        self.btn_sel_delete.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sel_delete.setToolTip("Delete selected messages")
        self.btn_sel_delete.setStyleSheet(sel_icon_style)
        self._set_button_icon(self.btn_sel_delete, "delete", "🗑", size=16, tint=theme.status.failed)
        self.btn_sel_delete.clicked.connect(self._selection_delete)
        sel_lay.addWidget(self.btn_sel_delete)

        self.selection_header.hide()
        layout.addWidget(self.selection_header)

        self.chat_scroll = QScrollArea()
        chat_bar = ChatScrollBar(self.chat_scroll)
        self.chat_scroll.setVerticalScrollBar(chat_bar)
        chat_bar.attach_proximity(self.chat_scroll)
        self.chat_scroll.setWidgetResizable(True)
        simple_scrollbar = scrollbar_stylesheet() + (
            f"\nQScrollBar#chatScrollBar:vertical {{"
            f" border: 0px; background: transparent; width: {ChatScrollBar.BAR_WIDTH}px; margin: 0px; }}"
        )
        self.chat_scroll.setStyleSheet(theme.stylesheet_for("chat_display") + simple_scrollbar)
        self.chat_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        _bar = self.chat_scroll.verticalScrollBar()
        _bar.valueChanged.connect(self._on_chat_scroll_changed)
        _bar.rangeChanged.connect(self._on_chat_range_changed)
        self.scroll_manager = ScrollManager(
            self.chat_scroll,
            on_settle_end=self._on_scroll_settle_end,
            on_user_scroll=self._on_user_scroll_release,
        )

        self.chat_container = QWidget()
        self.chat_container.setObjectName("chatContainer")
        self.chat_layout = QVBoxLayout(self.chat_container)
        self.chat_layout.setContentsMargins(10, 10, 10, 10)
        self.chat_layout.setSpacing(1)
        self.load_more_row = self._make_load_more_row()
        self.chat_layout.addWidget(self.load_more_row)
        self.chat_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.chat_scroll.setWidget(self.chat_container)
        self.btn_jump_present = _JumpToPresentButton(self.chat_scroll)
        self.btn_jump_present.clicked.connect(self._jump_to_present)
        self.chat_search_bar = ChatSearchBar(self.chat_scroll)
        self.chat_search_bar.query_changed.connect(self._on_chat_search_query)
        self.chat_search_bar.prev_requested.connect(self._search_step_older)
        self.chat_search_bar.next_requested.connect(self._search_step_newer)
        self.chat_search_bar.closed.connect(self._on_chat_search_closed)
        layout.addWidget(self.chat_scroll, stretch=1)

        self.empty_state_label = QLabel("Select a contact on the left to start chatting")
        self.empty_state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state_label.setStyleSheet(f"color: {theme.text.muted};")
        self.chat_layout.insertWidget(0, self.empty_state_label)

        self.input_bar = self._build_input_bar()
        layout.addWidget(self.input_bar)

        return chat_area

    def _build_input_bar(self) -> QWidget:
        wrapper = QWidget()
        wrapper.setStyleSheet(theme.stylesheet_for("input_bar"))
        wrapper_layout = QVBoxLayout(wrapper)
        wrapper_layout.setContentsMargins(0, 0, 0, 0)
        wrapper_layout.setSpacing(0)

        self.reply_preview_bar = QWidget()
        self.reply_preview_bar.setStyleSheet("background: transparent;")
        reply_outer = QHBoxLayout(self.reply_preview_bar)
        reply_outer.setContentsMargins(8, 6, 8, 0)
        reply_outer.setSpacing(0)

        reply_pill = QFrame()
        reply_pill.setObjectName("replyPreviewPill")
        reply_pill.setStyleSheet(
            f"QFrame#replyPreviewPill {{"
            f" background-color: {theme.reply_bar.background};"
            f" border: 1px solid {theme.border.default};"
            f" border-radius: 20px;"
            f"}}"
        )
        reply_layout = QHBoxLayout(reply_pill)
        reply_layout.setContentsMargins(10, 6, 10, 6)
        reply_layout.setSpacing(10)

        self.reply_preview_icon = QLabel("↩")
        self.reply_preview_icon.setFixedSize(28, 28)
        self.reply_preview_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.reply_preview_icon.setStyleSheet(
            f"color: {theme.accent.link}; background-color: {theme.composer.button_background};"
            " border: none; border-radius: 14px; font-size: 11pt; font-weight: bold;"
        )
        reply_layout.addWidget(self.reply_preview_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        reply_text_col = QVBoxLayout()
        reply_text_col.setContentsMargins(0, 0, 0, 0)
        reply_text_col.setSpacing(1)

        self.reply_preview_title = QLabel("")
        self.reply_preview_title.setTextFormat(Qt.TextFormat.PlainText)
        self.reply_preview_title.setFont(qfont("SemiBold", 8.5))
        self.reply_preview_title.setStyleSheet(
            f"color: {theme.accent.link}; background: transparent; border: none;"
        )
        reply_text_col.addWidget(self.reply_preview_title)

        self.reply_preview_label = QLabel("")
        self.reply_preview_label.setTextFormat(Qt.TextFormat.PlainText)
        self.reply_preview_label.setFont(qfont("Regular", 8.5))
        self.reply_preview_label.setStyleSheet(
            f"color: {theme.reply_bar.text}; background: transparent; border: none;"
        )
        reply_text_col.addWidget(self.reply_preview_label)
        reply_layout.addLayout(reply_text_col, stretch=1)

        self.btn_cancel_reply = QPushButton()
        self.btn_cancel_reply.setFixedSize(26, 26)
        self.btn_cancel_reply.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel_reply.setToolTip("Cancel reply")
        self.btn_cancel_reply.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {theme.text.secondary};"
            " border: none; border-radius: 13px; padding: 0; }"
            f"QPushButton:hover {{ background-color: {theme.composer.button_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.button_pressed}; }}"
        )
        self._set_button_icon(self.btn_cancel_reply, "close", "✕", size=12, tint=theme.text.secondary)
        self.btn_cancel_reply.clicked.connect(self._cancel_reply)
        reply_layout.addWidget(self.btn_cancel_reply, 0, Qt.AlignmentFlag.AlignVCenter)

        reply_outer.addWidget(reply_pill)
        self.reply_preview_bar.hide()
        wrapper_layout.addWidget(self.reply_preview_bar)

        self._staged_images = {}
        self._caption_jobs = {}
        self._caption_batches = {}
        self.attachment_strip = AttachmentStrip()
        self.attachment_strip.removed.connect(self._remove_staged_image)
        wrapper_layout.addWidget(self.attachment_strip)

        bar = QWidget()
        bar.setObjectName("inputBar")
        bar.setFixedHeight(INPUT_MIN_HEIGHT + INPUT_BAR_PADDING)
        self.input_row = bar
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)
        group_height = INPUT_MIN_HEIGHT + 12
        bar.setStyleSheet(
            f"#inputBar {{ background-color: {theme.composer.bar_background};"
            f" border: 1px solid {theme.border.default}; border-radius: 28px; margin: 8px 8px; }}"
        )
        
        left = QWidget()
        left.setFixedHeight(group_height)
        left.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        left_layout = QHBoxLayout(left)
        left_layout.setContentsMargins(8, 0, 0, 0)
        left_layout.setSpacing(6)
        left.setStyleSheet("background-color: transparent;")
        

        self.btn_attach = QPushButton()
        self._set_button_icon(self.btn_attach, "send_file", "📎")
        self.btn_attach.setFixedSize(40, 40)
        self.btn_attach.setToolTip("Send a file")
        self.btn_attach.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.button_background}; border-radius: 20px; border: none; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.button_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.button_pressed}; }}"
        )
        self.btn_attach.clicked.connect(self._on_attach_clicked)
        left_layout.addWidget(self.btn_attach)

        self.btn_emoji = QPushButton()
        self._set_button_icon(self.btn_emoji, "Emoji", "🙂")
        self.btn_emoji.setFixedSize(40, 40)
        self.btn_emoji.setToolTip("Emoji")
        self.btn_emoji.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.button_background}; border-radius: 20px; border: none; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.button_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.button_pressed}; }}"
        )
        self.btn_emoji.clicked.connect(self._toggle_emoji_panel)
        left_layout.addWidget(self.btn_emoji)

        self.btn_folder = QPushButton()
        self._set_button_icon(self.btn_folder, "send_folder", "📁")
        self.btn_folder.setFixedSize(40, 40)
        self.btn_folder.setToolTip("Send a folder")
        self.btn_folder.setStyleSheet(self.btn_emoji.styleSheet())
        self.btn_folder.clicked.connect(self._open_folder_dialog)
        self.btn_folder.hide()
        left_layout.addWidget(self.btn_folder)
        self.btn_poll = QPushButton()
        self._set_button_icon(self.btn_poll, "poll", "📊")
        self.btn_poll.setFixedSize(40, 40)
        self.btn_poll.setToolTip("Create a poll")
        self.btn_poll.setStyleSheet(self.btn_emoji.styleSheet())
        self.btn_poll.clicked.connect(self._open_create_poll)
        self.btn_poll.hide()
        left_layout.addWidget(self.btn_poll)
        self._folder_mode = False
        self._folder_mode_timer = QTimer(self)
        self._folder_mode_timer.setSingleShot(True)
        self._folder_mode_timer.timeout.connect(lambda: self._set_folder_mode(False))
        self.btn_expand = QPushButton("▲ Expand")
        self.btn_expand.setFixedHeight(26)
        self.btn_expand.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_expand.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.button_background}; color: {theme.text.primary};"
            f" border-radius: 13px; border: none; padding: 0 12px; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.button_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.button_pressed}; }}")
        self.btn_expand.clicked.connect(self._toggle_input_expand)
        self.btn_expand.hide()
        left_column = QWidget()
        left_column.setStyleSheet("background-color: transparent;")
        column_layout = QVBoxLayout(left_column)
        column_layout.setContentsMargins(0, 0, 0, 0)
        column_layout.setSpacing(0)
        self.expand_column = column_layout
        column_layout.addWidget(self.btn_expand, 0, Qt.AlignmentFlag.AlignHCenter)
        column_layout.addStretch(1)
        column_layout.addWidget(left)
        left_column.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        layout.addWidget(left_column)

        self.text_input = ChatInput()
        self.text_input.image_pasted.connect(self._on_image_pasted)
        self.text_input.files_pasted.connect(self._stage_images)
        self.text_input.setPlaceholderText("Message...")
        self.text_input.paste_hook = self._convert_paste_to_unc
        self.text_input.send_requested.connect(self._send_current_message)
        self.text_input.height_changed.connect(self._on_input_height_changed)
        self.text_input.expand_available.connect(self._on_expand_available)
        layout.addWidget(self.text_input, stretch=1)

        self.record_bar = QWidget()
        self.record_bar.setFixedHeight(group_height)
        self.record_bar.setStyleSheet("background-color: transparent;")
        record_layout = QHBoxLayout(self.record_bar)
        record_layout.setContentsMargins(12, 0, 4, 0)
        record_layout.setSpacing(10)
        record_dot = QLabel("●")
        record_dot.setStyleSheet("color: #e5484d; font-size: 14pt; background: transparent;")
        record_layout.addWidget(record_dot)
        self.record_label = QLabel("Recording  0:00")
        self.record_label.setFont(qfont("SemiBold", 10))
        self.record_label.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        record_layout.addWidget(self.record_label)
        record_layout.addStretch(1)
        self.btn_record_cancel = QPushButton("Cancel")
        self.btn_record_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_record_cancel.setFixedHeight(32)
        self.btn_record_cancel.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.button_background}; color: {theme.text.primary};"
            f" border-radius: 16px; border: none; padding: 0 14px; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.button_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.button_pressed}; }}")
        record_layout.addWidget(self.btn_record_cancel)
        self.record_bar.hide()
        layout.addWidget(self.record_bar, stretch=1)


        right = QWidget()
        right.setFixedHeight(group_height)
        right.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        right_layout = QHBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 8, 0)
        right.setStyleSheet("background-color: transparent;")
        self.btn_send = QPushButton()
        self._set_button_icon(self.btn_send, "send", "📤", tint=theme.text.on_accent)
        self.btn_send.setFixedSize(40, 40)
        self.btn_send.setToolTip("Send message")
        self.btn_send.setStyleSheet(
            f"QPushButton {{ background-color: {theme.composer.send_background}; color: {theme.text.on_accent};"
            f" border-radius: 20px; border: none; }}"
            f"QPushButton:hover {{ background-color: {theme.composer.send_hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.composer.send_pressed}; }}"
        )
        self.btn_send.clicked.connect(self._on_send_button_clicked)
        self.btn_send.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_send.customContextMenuRequested.connect(self._on_send_button_right_clicked)
        right_layout.addWidget(self.btn_send)
        layout.addWidget(right, 0, Qt.AlignmentFlag.AlignBottom)
        self._voice_init()

        wrapper_layout.addWidget(bar)

        self.emoji_panel = EmojiPanel()
        self.emoji_panel.emoji_selected.connect(self._insert_emoji)
        wrapper_layout.addWidget(self.emoji_panel)
        return wrapper

    @staticmethod
    def _set_labeled_icon(btn: QPushButton, icon_name: str, text: str, fallback_emoji: str, size: int = 16):
        ic = icons.icon(icon_name, size, tint=theme.text.primary)
        if ic is not None:
            btn.setIcon(ic)
            btn.setIconSize(QSize(size, size))
            btn.setText("  " + text)
        else:
            btn.setText(f"{fallback_emoji} {text}")

    @staticmethod
    def _set_button_icon(btn: QPushButton, icon_name: str, fallback_text: str,
                         size: int = INPUT_ICON_SIZE, tint: str = None):
        ic = icons.icon(icon_name, size, tint=tint or theme.text.primary)
        if ic is not None:
            btn.setIcon(ic)
            btn.setIconSize(QSize(size, size))
        else:
            btn.setText(fallback_text)

    def _make_load_more_button(self) -> QPushButton:
        btn = QPushButton("↑  Load older messages")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(30)
        btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {theme.bubble_button.background};
                color: {theme.bubble_button.text};
                border: none;
                border-radius: 15px;
                padding: 0 16px;
                font-size: 8pt;
            }}
            QPushButton:hover {{
                background-color: {theme.bubble_button.hover};
                color: {theme.bubble_button.text};
            }}
            QPushButton:pressed {{
                background-color: {theme.bubble_button.pressed};
                color: {theme.bubble_button.text};
            }}
            QPushButton:disabled {{
                background-color: {theme.bubble_button.background};
                color: {theme.text.muted};
            }}
        """)
        btn.clicked.connect(lambda checked=False: self._load_older_messages())
        return btn

    def _make_load_more_row(self) -> QWidget:
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 4, 0, 4)
        h.addStretch(1)
        self.load_more_btn = self._make_load_more_button()
        h.addWidget(self.load_more_btn)
        h.addStretch(1)
        row.hide()
        return row
