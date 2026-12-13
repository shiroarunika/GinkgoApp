"""Unified Android One tablet-style Settings page.

Shared widget primitives live in `settings_widgets.py` (re-exported here for callers such as
`data.py`, `security.py`, `discovery.py`, and `theme.py`), and each category tab lives in
`settings_tabs/`.
"""
from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QStackedWidget, QVBoxLayout, QWidget

from appearance import qfont, theme
from config import reader as configreader
from ui.pages.settings_tabs import (
    GeneralTabMixin, NetworkTabMixin, NotificationAudioTabMixin, PrivacySecurityTabMixin,
)
from ui.pages.settings_widgets import (
    AUDIO_BOX_HEIGHT, AUDIO_BOX_WIDTH, AUDIO_POPUP_MIN_WIDTH, SOUND_DELETE_ZONE, SOUND_ROLE_CUSTOM,
    _AudioCombo, _NetJob, _SoundCombo, _SoundItemDelegate, _begin_section, _centered_page_box,
    _centered_scroll_page, _divider, _hint_label, _section_title, _switch_divider, _switch_group,
    make_scroll_pane, page_title, restart_application,
)
from utils import icons as icons

__all__ = [
    "AUDIO_BOX_HEIGHT",
    "AUDIO_BOX_WIDTH",
    "AUDIO_POPUP_MIN_WIDTH",
    "SOUND_DELETE_ZONE",
    "SOUND_ROLE_CUSTOM",
    "SettingUI",
    "_AudioCombo",
    "_NetJob",
    "_SoundCombo",
    "_SoundItemDelegate",
    "_begin_section",
    "_centered_page_box",
    "_centered_scroll_page",
    "_divider",
    "_hint_label",
    "_section_title",
    "_switch_divider",
    "_switch_group",
    "restart_application",
]


class SettingUI(
    GeneralTabMixin,
    PrivacySecurityTabMixin,
    NotificationAudioTabMixin,
    NetworkTabMixin,
    QWidget,
):
    """Unified Android One tablet-style Settings with left sidebar and lazy right detail pane."""

    def __init__(self, get_net=None, get_avatar=None, on_peer_changed=None,
                 on_before_export=None, on_retention_changed=None, parent=None):
        super().__init__(parent)
        self.username = configreader.username
        self._get_net = get_net
        self._get_avatar = get_avatar
        self._on_peer_changed = on_peer_changed
        self._on_before_export = on_before_export
        self._on_retention_changed = on_retention_changed
        self._selected_net = None
        self._nav_buttons = []
        self._built_tabs = set()
        self._tab_builders = []
        self._net_jobs = set()
        self._net_cache = []
        self._net_cached_at = 0.0
        self._net_scanning = False
        self.setStyleSheet(theme.stylesheet_for("settings_page"))
        self._build_ui()

    def _net(self):
        return self._get_net() if callable(self._get_net) else None

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        top_wrap = QWidget()
        top_wrap.setStyleSheet("background: transparent;")
        top_lay = QHBoxLayout(top_wrap)
        top_lay.setContentsMargins(16, 12, 20, 12)
        top_lay.setSpacing(10)

        self.btn_back = QPushButton()
        _back = icons.icon("exit_setting", 22, tint=theme.text.primary)
        if _back is not None:
            self.btn_back.setIcon(_back)
            self.btn_back.setIconSize(QSize(22, 22))
        else:
            self.btn_back.setText("←")
        self.btn_back.setFixedSize(34, 34)
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.setStyleSheet(f"""
            QPushButton {{
                background: transparent; border: none;
                color: {theme.text.primary}; font-size: 16pt; font-weight: bold;
                border-radius: 17px;
            }}
            QPushButton:hover {{ background-color: {theme.settings_button.hover}; }}
            QPushButton:pressed {{ background-color: {theme.settings_button.pressed}; }}
        """)
        top_lay.addWidget(self.btn_back)

        header = QLabel("Settings")
        header.setFont(qfont("Bold", 14))
        top_lay.addWidget(header)
        top_lay.addStretch(1)
        outer.addWidget(top_wrap)
        outer.addWidget(_switch_divider())

        split = QHBoxLayout()
        split.setContentsMargins(0, 0, 0, 0)
        split.setSpacing(0)

        sidebar = QWidget()
        sidebar.setFixedWidth(216)
        sidebar.setObjectName("settingsSidebar")
        sidebar.setStyleSheet(f"""
            QWidget#settingsSidebar {{ background: transparent; }}
            QWidget#settingsSidebar QPushButton {{
                background-color: transparent;
                color: {theme.text.primary};
                border: none;
                border-radius: 20px;
                text-align: left;
                padding: 0 16px;
            }}
            QWidget#settingsSidebar QPushButton:hover {{
                background-color: {theme.popup.item_hover};
            }}
            QWidget#settingsSidebar QPushButton:pressed {{
                background-color: {theme.popup.item_press};
            }}
            QWidget#settingsSidebar QPushButton:checked {{
                background-color: {theme.dialog_button.primary_background};
                color: {theme.dialog_button.primary_text};
            }}
            QWidget#settingsSidebar QPushButton:checked:hover {{
                background-color: {theme.dialog_button.primary_hover};
            }}
        """)
        side_lay = QVBoxLayout(sidebar)
        side_lay.setContentsMargins(12, 16, 12, 16)
        side_lay.setSpacing(4)

        self.detail_stack = QStackedWidget()

        categories = [
            ("General", self._build_general_page),
            ("Privacy", self._build_privacy_page_lazy),
            ("Notification", self._build_notification_page),
            ("Audio", self._build_audio_page),
            ("Network", self._build_network_page),
            ("Security", self._build_security_page),
            ("Data management", self._build_data_page_lazy),
        ]
        self._tab_builders = [builder for _label, builder in categories]
        for idx, (label, _builder) in enumerate(categories):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setFixedHeight(40)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFont(qfont("SemiBold", 10))
            btn.clicked.connect(lambda _checked=False, i=idx: self._select_category(i))
            side_lay.addWidget(btn)
            self._nav_buttons.append(btn)
            self.detail_stack.addWidget(QWidget())

        side_lay.addStretch(1)
        split.addWidget(sidebar)

        v_div = QFrame()
        v_div.setFrameShape(QFrame.Shape.NoFrame)
        v_div.setFixedWidth(1)
        v_div.setStyleSheet(f"background-color: {theme.border.divider}; border: none;")
        split.addWidget(v_div)
        split.addWidget(self.detail_stack, stretch=1)

        outer.addLayout(split, stretch=1)
        self._select_category(0)

    def _build_data_page_lazy(self) -> QWidget:
        from ui.pages.data import DataUI
        scroll, root = make_scroll_pane()
        root.addWidget(page_title("Data management"))
        self.data_panel = DataUI(
            on_before_export=self._on_before_export,
            on_retention_changed=self._on_retention_changed,
            embedded=True,
        )
        root.addWidget(self.data_panel)
        root.addStretch(1)
        return scroll

    def _ensure_tab_built(self, index: int):
        if index in self._built_tabs or not (0 <= index < len(self._tab_builders)):
            return
        real_widget = self._tab_builders[index]()
        old = self.detail_stack.widget(index)
        self.detail_stack.insertWidget(index, real_widget)
        if old is not None:
            self.detail_stack.removeWidget(old)
            old.deleteLater()
        self._built_tabs.add(index)

    def _select_category(self, index: int):
        self._ensure_tab_built(index)
        self.detail_stack.setCurrentIndex(index)
        for i, btn in enumerate(self._nav_buttons):
            btn.setChecked(i == index)
        if index == 4 and hasattr(self, "_net_stack"):
            self._net_stack.setCurrentIndex(0)
        self._refresh_tab(index)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_tab(self.detail_stack.currentIndex())

    def _refresh_tab(self, index: int):
        if index not in self._built_tabs:
            return
        refreshers = {
            0: self._refresh_general_tab,
            1: self._refresh_privacy_tab,
            2: self._refresh_notification_tab,
            3: self._refresh_audio_tab,
            4: self._refresh_network_tab,
            5: self._refresh_security_tab,
            6: lambda: self.data_panel._refresh_storage() if hasattr(self, "data_panel") else None,
        }
        fn = refreshers.get(index)
        if fn is not None:
            fn()

    def _refresh_switches(self):
        for idx in sorted(self._built_tabs):
            if idx in (0, 1, 2, 4, 5):
                self._refresh_tab(idx)
