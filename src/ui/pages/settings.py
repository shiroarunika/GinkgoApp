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
    AppearanceTabMixin, GeneralTabMixin, NetworkTabMixin, NotificationAudioTabMixin, PrivacySecurityTabMixin,
)
from ui.pages.settings_widgets import (
    SOUND_ROLE_CUSTOM, _begin_section, _centered_page_box, _centered_scroll_page,
    _divider, _hint_label, _section_title, _switch_divider, _switch_group,
    make_scroll_pane, page_title, restart_application,
)
from utils import icons as icons

__all__ = [
    "SOUND_ROLE_CUSTOM",
    "SettingUI",
    "_begin_section",
    "_centered_page_box",
    "_centered_scroll_page",
    "_divider",
    "_hint_label",
    "_section_title",
    "_switch_group",
    "restart_application",
]


class SettingUI(
    GeneralTabMixin,
    AppearanceTabMixin,
    PrivacySecurityTabMixin,
    NotificationAudioTabMixin,
    NetworkTabMixin,
    QWidget,
):
    """Unified Android One tablet-style Settings with left sidebar and lazy right detail pane."""

    TAB_GENERAL = 0
    TAB_APPEARANCE = 1
    TAB_PRIVACY = 2
    TAB_NOTIFICATION = 3
    TAB_AUDIO = 4
    TAB_NETWORK = 5
    TAB_SECURITY = 6
    TAB_DATA = 7
    _SWITCH_TABS = (TAB_GENERAL, TAB_APPEARANCE, TAB_PRIVACY, TAB_NOTIFICATION, TAB_NETWORK, TAB_SECURITY)

    def __init__(self, get_net=None, get_avatar=None, on_peer_changed=None,
                 on_before_export=None, on_retention_changed=None, parent=None):
        super().__init__(parent)
        self._get_net = get_net
        self._get_avatar = get_avatar
        self._on_peer_changed = on_peer_changed
        self._on_before_export = on_before_export
        self._on_retention_changed = on_retention_changed
        self._selected_net = None
        self._nav_buttons = []
        self._nav_icons = []
        self._built_tabs = set()
        self._tab_builders = []
        self._net_jobs = set()
        self._closing = False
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
            ("General", "general", self._build_general_page),
            ("Appearance", "theme", self._build_appearance_page),
            ("Privacy", "privacy", self._build_privacy_page_lazy),
            ("Notification", "notification", self._build_notification_page),
            ("Audio", "audio", self._build_audio_page),
            ("Network", "network", self._build_network_page),
            ("Security", "security", self._build_security_page),
            ("Data management", "Data", self._build_data_page_lazy),
        ]
        self._tab_builders = [builder for _label, _icon_name, builder in categories]
        for idx, (label, icon_name, _builder) in enumerate(categories):
            ic_normal = icons.icon(icon_name, 18, tint=theme.text.primary)
            ic_active = icons.icon(icon_name, 18, tint=theme.dialog_button.primary_text)
            btn = QPushButton(("  " + label) if ic_normal is not None else label)
            if ic_normal is not None:
                btn.setIcon(ic_normal)
                btn.setIconSize(QSize(18, 18))
            btn.setCheckable(True)
            btn.setFixedHeight(40)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFont(qfont("SemiBold", 10))
            btn.clicked.connect(lambda _checked=False, i=idx: self._select_category(i))
            side_lay.addWidget(btn)
            self._nav_buttons.append(btn)
            self._nav_icons.append((ic_normal, ic_active))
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
            active = (i == index)
            btn.setChecked(active)
            if i < len(self._nav_icons):
                ic_normal, ic_active = self._nav_icons[i]
                ic = ic_active if active else ic_normal
                if ic is not None:
                    btn.setIcon(ic)
        if index == self.TAB_APPEARANCE and hasattr(self, "_appearance_stack"):
            self._appearance_stack.setCurrentIndex(0)
        if index == self.TAB_NETWORK and hasattr(self, "_net_stack"):
            self._net_stack.setCurrentIndex(0)
        self._refresh_tab(index)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_tab(self.detail_stack.currentIndex())

    def _refresh_tab(self, index: int):
        if index not in self._built_tabs:
            return
        refreshers = {
            self.TAB_GENERAL: self._refresh_general_tab,
            self.TAB_APPEARANCE: self._refresh_appearance_tab,
            self.TAB_PRIVACY: self._refresh_privacy_tab,
            self.TAB_NOTIFICATION: self._refresh_notification_tab,
            self.TAB_AUDIO: self._refresh_audio_tab,
            self.TAB_NETWORK: self._refresh_network_tab,
            self.TAB_SECURITY: self._refresh_security_tab,
            self.TAB_DATA: lambda: self.data_panel._refresh_storage() if hasattr(self, "data_panel") else None,
        }
        fn = refreshers.get(index)
        if fn is not None:
            fn()

    def _refresh_switches(self):
        for idx in sorted(self._built_tabs):
            if idx in self._SWITCH_TABS:
                self._refresh_tab(idx)

    def _save_flag(self, section: str, key: str, enabled: bool):
        cfg = configreader.config
        with configreader._config_lock:
            had_sec = cfg.has_section(section)
            previous = cfg.get(section, key, fallback=None)
        try:
            with configreader._config_lock:
                if not cfg.has_section(section):
                    cfg.add_section(section)
                cfg.set(section, key, "true" if enabled else "false")
            configreader.save_config()
        except Exception as e:
            with configreader._config_lock:
                if previous is not None:
                    cfg.set(section, key, previous)
                elif had_sec and cfg.has_section(section):
                    cfg.remove_option(section, key)
                elif not had_sec and cfg.has_section(section) and not cfg.options(section):
                    cfg.remove_section(section)
            self._refresh_switches()
            QMessageBox.critical(self, "Error", f"Failed to save the settings:\n{e}")

    def _run_config_setter(self, section: str, key: str, setter):
        """Jalankan setter configreader dengan rollback otomatis ke configreader.config jika gagal menulis."""
        cfg = configreader.config
        with configreader._config_lock:
            had_sec = cfg.has_section(section)
            prev = cfg.get(section, key, fallback=None)
        try:
            return setter()
        except Exception:
            with configreader._config_lock:
                if prev is not None:
                    if not cfg.has_section(section):
                        cfg.add_section(section)
                    cfg.set(section, key, prev)
                elif had_sec and cfg.has_section(section):
                    cfg.remove_option(section, key)
                elif not had_sec and cfg.has_section(section) and not cfg.options(section):
                    cfg.remove_section(section)
            raise

    def stop_background_jobs(self, timeout_ms: int = 5000):
        self._closing = True
        for job in list(self._net_jobs):
            try:
                if job.isRunning():
                    job.wait(timeout_ms)
            except RuntimeError:
                pass
        self._net_jobs.clear()
        data_panel = getattr(self, "data_panel", None)
        if data_panel is not None and hasattr(data_panel, "stop_jobs"):
            data_panel.stop_jobs(timeout_ms)
        peers_panel = getattr(self, "peer_identities", None)
        if peers_panel is not None and hasattr(peers_panel, "stop_workers"):
            peers_panel.stop_workers(timeout_ms)

    def closeEvent(self, event):
        self.stop_background_jobs()
        super().closeEvent(event)
