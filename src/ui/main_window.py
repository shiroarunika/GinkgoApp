import os
import sys

from PySide6.QtWidgets import (
    QApplication, QFrame, QMainWindow, QWidget, QLabel, QPushButton,
    QVBoxLayout, QHBoxLayout, QStackedWidget,
    QMenu, QSystemTrayIcon,
)
from PySide6.QtCore import QEasingCurve, Qt, QEvent, QSize, QVariantAnimation
from PySide6.QtGui import QCursor, QPixmap, QIcon, QAction, QKeySequence, QShortcut

from config import reader as configreader
from data import userdata
from utils import icons as icons
from utils import notif_helper as notif_helper
from core import window_state as window_state
from appearance import theme, qfont, resource_path
from ui.pages.lan_chat import LanChatUI

SettingUI = None
ThemeUI = None         # noqa: F401
DiscoveryUI = None

WINDOW_WIDTH = 700
WINDOW_HEIGHT = 600
TITLEBAR_HEIGHT = 34
NAV_RAIL_WIDTH = 56
NAV_BTN_SIZE = 42
NAV_ICON_SIZE = 20
RESIZE_MARGIN = 5


def _log_warning(context: str, exc: Exception):
    userdata.log(f"[MAIN_WINDOW] {context} | {type(exc).__name__}: {exc}", "WARN")


if sys.platform == "win32":
    import ctypes as _ctypes
    from ctypes import wintypes as _wintypes

    class _WIN32_MSG(_ctypes.Structure):
        _fields_ = [
            ("hWnd", _wintypes.HWND),
            ("message", _wintypes.UINT),
            ("wParam", _wintypes.WPARAM),
            ("lParam", _wintypes.LPARAM),
            ("time", _wintypes.DWORD),
            ("pt", _wintypes.POINT),
        ]

    class _WIN32_NCCALCSIZE_PARAMS(_ctypes.Structure):
        _fields_ = [("rgrc", _wintypes.RECT * 3), ("lppos", _ctypes.c_void_p)]

    _WIN32_APIS = None

    def _get_win32_apis():
        global _WIN32_APIS
        if _WIN32_APIS is None:
            user32 = _ctypes.WinDLL("user32", use_last_error=True)
            user32.GetWindowLongW.argtypes = [_wintypes.HWND, _ctypes.c_int]
            user32.GetWindowLongW.restype = _wintypes.LONG
            user32.SetWindowLongW.argtypes = [_wintypes.HWND, _ctypes.c_int, _wintypes.LONG]
            user32.SetWindowLongW.restype = _wintypes.LONG
            user32.SetWindowPos.argtypes = [
                _wintypes.HWND, _wintypes.HWND,
                _ctypes.c_int, _ctypes.c_int, _ctypes.c_int, _ctypes.c_int,
                _wintypes.UINT,
            ]
            user32.SetWindowPos.restype = _wintypes.BOOL
            user32.IsZoomed.argtypes = [_wintypes.HWND]
            user32.IsZoomed.restype = _wintypes.BOOL
            user32.GetWindowRect.argtypes = [_wintypes.HWND, _ctypes.POINTER(_wintypes.RECT)]
            user32.GetWindowRect.restype = _wintypes.BOOL
            user32.GetSystemMetrics.argtypes = [_ctypes.c_int]
            user32.GetSystemMetrics.restype = _ctypes.c_int

            dwmapi = None
            try:
                dwmapi = _ctypes.WinDLL("dwmapi", use_last_error=True)
                dwmapi.DwmSetWindowAttribute.argtypes = [
                    _wintypes.HWND, _wintypes.DWORD, _ctypes.c_void_p, _wintypes.DWORD,
                ]
                dwmapi.DwmSetWindowAttribute.restype = _ctypes.c_long
            except Exception:
                dwmapi = None

            _WIN32_APIS = (user32, dwmapi)
        return _WIN32_APIS


class _TitleBar(QFrame):

    def __init__(self, window: QMainWindow, on_toggle_rail):
        super().__init__(window)
        self._win = window
        self.setObjectName("customTitleBar")
        self.setFixedHeight(TITLEBAR_HEIGHT)
        self.setStyleSheet(
            f"QFrame#customTitleBar {{ background-color: {theme.topbar.background};"
            f" border-bottom: 1px solid {theme.border.default}; }}"
            f"QLabel {{ background: transparent; color: {theme.text.primary}; }}"
        )

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 0, 0)
        lay.setSpacing(8)

        logo_path = resource_path("assets/icons/icon_logo.png")
        if os.path.exists(logo_path):
            logo_lbl = QLabel()
            logo_lbl.setPixmap(QPixmap(logo_path).scaled(
                18, 18, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            ))
            lay.addWidget(logo_lbl)

        title_lbl = QLabel("Ginkgo App")
        title_lbl.setFont(qfont("SemiBold", 9))
        lay.addWidget(title_lbl)

        self.btn_menu = QPushButton("Menu")
        self.btn_menu.setCheckable(True)
        self.btn_menu.setChecked(True)
        self.btn_menu.setFixedHeight(24)
        self.btn_menu.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_menu.setFont(qfont("SemiBold", 8))
        self.btn_menu.setToolTip("Show / hide navigation sidebar")
        self.btn_menu.setStyleSheet(
            f"QPushButton {{ background-color: {theme.dialog_button.background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.dialog.input_border}; border-radius: 12px; padding: 0 14px; }}"
            f"QPushButton:hover {{ background-color: {theme.topbar.hover}; }}"
            f"QPushButton:checked {{ background-color: {theme.dialog_button.primary_background};"
            f" color: {theme.dialog_button.primary_text}; border-color: {theme.dialog_button.primary_background}; }}"
            f"QPushButton:checked:hover {{ background-color: {theme.dialog_button.primary_hover}; }}"
        )
        self.btn_menu.clicked.connect(on_toggle_rail)
        lay.addWidget(self.btn_menu)

        lay.addStretch(1)

        ctrl_style = (
            f"QPushButton {{ background: transparent; color: {theme.text.primary}; border: none; font-size: 11pt; }}"
            f"QPushButton:hover {{ background-color: {theme.topbar.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.topbar.pressed}; }}"
        )
        close_style = (
            f"QPushButton {{ background: transparent; color: {theme.text.primary}; border: none; font-size: 11pt; }}"
            "QPushButton:hover { background-color: #e81123; color: #ffffff; }"
            "QPushButton:pressed { background-color: #c50f1f; color: #ffffff; }"
        )

        self._ic_restore = icons.icon("restore", 12, tint=theme.text.primary)
        self._ic_max = self._ic_restore
        self._ic_close = icons.icon("close", 11, tint=theme.text.primary)

        self.btn_min = QPushButton("─")
        self.btn_max = QPushButton("" if self._ic_max else "□")
        self.btn_close = QPushButton("" if self._ic_close else "✕")
        if self._ic_max:
            self.btn_max.setIcon(self._ic_max)
            self.btn_max.setIconSize(QSize(12, 12))
        if self._ic_close:
            self.btn_close.setIcon(self._ic_close)
            self.btn_close.setIconSize(QSize(11, 11))
        self.btn_min.setToolTip("Minimize")
        self.btn_max.setToolTip("Maximize")
        self.btn_close.setToolTip("Close")
        for btn, st in ((self.btn_min, ctrl_style), (self.btn_max, ctrl_style), (self.btn_close, close_style)):
            btn.setFixedSize(44, TITLEBAR_HEIGHT)
            btn.setStyleSheet(st)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            lay.addWidget(btn)

        self.btn_min.clicked.connect(self._win.showMinimized)
        self.btn_max.clicked.connect(self._toggle_max)
        self.btn_close.clicked.connect(self._win.request_user_close)

    def _toggle_max(self):
        if self._win.isMaximized():
            self._win.showNormal()
        else:
            self._win.showMaximized()
        self.sync_max_icon()

    def sync_max_icon(self):
        is_max = self._win.isMaximized()
        self.btn_max.setToolTip("Restore" if is_max else "Maximize")
        if is_max:
            if self._ic_restore:
                self.btn_max.setText("")
                self.btn_max.setIcon(self._ic_restore)
                self.btn_max.setIconSize(QSize(12, 12))
            else:
                self.btn_max.setIcon(QIcon())
                self.btn_max.setText("❐")
        else:
            if self._ic_max:
                self.btn_max.setText("")
                self.btn_max.setIcon(self._ic_max)
                self.btn_max.setIconSize(QSize(12, 12))
            else:
                self.btn_max.setIcon(QIcon())
                self.btn_max.setText("□")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            wh = self._win.windowHandle()
            if wh is not None and wh.startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._toggle_max()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class NavRail(QFrame):

    SLIDE_DURATION_MS = 180

    def __init__(self, on_select_page, parent=None):
        super().__init__(parent)
        self._on_select = on_select_page
        self._buttons: dict[str, tuple] = {}
        self._expanded = True
        self.setObjectName("navRailClip")
        self.setStyleSheet("QFrame#navRailClip { background: transparent; border: none; }")
        self.setFixedWidth(NAV_RAIL_WIDTH)

        self._inner = QFrame(self)
        self._inner.setObjectName("navRail")
        self._inner.setStyleSheet(
            f"QFrame#navRail {{ background-color: {theme.topbar.background};"
            f" border-right: 1px solid {theme.border.default}; }}"
        )

        lay = QVBoxLayout(self._inner)
        lay.setContentsMargins(7, 10, 7, 10)
        lay.setSpacing(8)
        lay.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)

        top_items = [
            ("lan_chat", "chat", "💬", "Lan Chat"),
            ("discovery", "link", "🔗", "Discovery"),
        ]
        for key, icon_name, fallback, tip in top_items:
            btn = self._make_btn(key, icon_name, fallback, tip)
            lay.addWidget(btn, alignment=Qt.AlignmentFlag.AlignHCenter)

        lay.addStretch(1)

        btn_settings = self._make_btn("settings", "settings", "⚙", "Settings")
        lay.addWidget(btn_settings, alignment=Qt.AlignmentFlag.AlignHCenter)

        self._slide_anim = QVariantAnimation(self)
        self._slide_anim.setDuration(self.SLIDE_DURATION_MS)
        self._slide_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._slide_anim.valueChanged.connect(self._on_slide_value)
        self._slide_anim.finished.connect(self._on_slide_finished)

        self.set_active("lan_chat")

    def _sync_inner_geometry(self):
        self._inner.setGeometry(self.width() - NAV_RAIL_WIDTH, 0, NAV_RAIL_WIDTH, self.height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_inner_geometry()

    def _on_slide_value(self, value):
        w = max(0, min(NAV_RAIL_WIDTH, int(round(float(value)))))
        self.setFixedWidth(w)
        self._sync_inner_geometry()

    def _on_slide_finished(self):
        target = NAV_RAIL_WIDTH if self._expanded else 0
        self.setFixedWidth(target)
        self._sync_inner_geometry()
        if not self._expanded:
            self.hide()

    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool, animate: bool = True):
        self._expanded = bool(expanded)
        target = NAV_RAIL_WIDTH if self._expanded else 0
        self._slide_anim.stop()
        if not animate or configreader.remove_animations:
            self.setFixedWidth(target)
            self._sync_inner_geometry()
            self.setVisible(self._expanded)
            return
        start = self.width() if self.isVisible() else 0
        if self._expanded and not self.isVisible():
            self.setFixedWidth(start)
            self._sync_inner_geometry()
            self.show()
        if start == target:
            self._on_slide_finished()
            return
        self._slide_anim.setStartValue(start)
        self._slide_anim.setEndValue(target)
        self._slide_anim.start()

    def _make_btn(self, key: str, icon_name: str, fallback: str, tooltip: str) -> QPushButton:
        ic_normal = icons.icon(icon_name, NAV_ICON_SIZE, tint=theme.text.primary)
        ic_active = icons.icon(icon_name, NAV_ICON_SIZE, tint=theme.dialog_button.primary_text)
        btn = QPushButton("" if ic_normal else fallback)
        if ic_normal:
            btn.setIcon(ic_normal)
            btn.setIconSize(QSize(NAV_ICON_SIZE, NAV_ICON_SIZE))
        btn.setFixedSize(NAV_BTN_SIZE, NAV_BTN_SIZE)
        btn.setCheckable(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tooltip)
        btn.setStyleSheet(
            f"QPushButton {{ background-color: transparent; color: {theme.text.primary};"
            f" border: none; border-radius: 10px; font-size: 13pt; }}"
            f"QPushButton:hover {{ background-color: {theme.topbar.hover}; }}"
            f"QPushButton:pressed {{ background-color: {theme.topbar.pressed}; }}"
            f"QPushButton:checked {{ background-color: {theme.dialog_button.primary_background};"
            f" color: {theme.dialog_button.primary_text}; border: none; }}"
            f"QPushButton:checked:hover {{ background-color: {theme.dialog_button.primary_hover}; }}"
        )
        btn.clicked.connect(lambda _c=False, k=key: self._on_select(k))
        self._buttons[key] = (btn, ic_normal, ic_active)
        return btn

    def set_active(self, key: str):
        for k, (btn, ic_normal, ic_active) in self._buttons.items():
            active = (k == key)
            btn.setChecked(active)
            ic = ic_active if active else ic_normal
            if ic:
                btn.setIcon(ic)


class MainWindow(QMainWindow):
    def __init__(self, setup_mode: bool = False, *, on_stage=None, defer_network: bool = False):
        super().__init__()
        report = on_stage if callable(on_stage) else (lambda *_a: None)
        self._setup_mode = bool(setup_mode)
        self.username = configreader.username
        self.setWindowTitle("Ginkgo App - Setup" if self._setup_mode else "Ginkgo App")
        self._saved_state = window_state.restore_geometry(self, WINDOW_WIDTH, WINDOW_HEIGHT)

        icon_path = resource_path("assets/icons/icon.ico")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))

        self.setStyleSheet(theme.stylesheet_for("main_window"))
        self._shutdown_done = False
        self._tray = None
        self._tray_hint_shown = False
        self._was_minimized = False
        self.title_bar = None
        self.nav_rail = None
        self._win32_frame_installed = False

        if self._setup_mode:
            report("ui", "Preparing first-run setup...")
            from ui.pages.setup_wizard import SetupWizard
            self.setup_wizard = SetupWizard(self)
            self.setCentralWidget(self.setup_wizard)
            QApplication.instance().aboutToQuit.connect(self._shutdown)
            return

        self.setWindowFlags(self.windowFlags() | Qt.WindowType.FramelessWindowHint)
        self.setMouseTracking(True)

        central = QWidget()
        central.setMouseTracking(True)
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.title_bar = _TitleBar(self, self._toggle_nav_rail)
        self.btn_menu = self.title_bar.btn_menu
        root_layout.addWidget(self.title_bar)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.nav_rail = NavRail(self._on_select_page, central)
        body.addWidget(self.nav_rail)

        self.stack = QStackedWidget()
        body.addWidget(self.stack, stretch=1)
        root_layout.addLayout(body, stretch=1)

        self.chat_app = LanChatUI(username=self.username, on_stage=report, defer_network=True)
        self.settings_app = None
        self.discovery_app = None

        self.stack.addWidget(self.chat_app)
        self.stack.setCurrentWidget(self.chat_app)
        self.chat_app.apply_sidebar_width(self._saved_state.get("sidebar"))

        if sys.platform != "win32":
            QApplication.instance().installEventFilter(self)
        QApplication.instance().applicationStateChanged.connect(self._on_app_state_changed)

        self._setup_tray()
        self._locked_on_session = False
        self._sc_adv = QShortcut(QKeySequence("Ctrl+Shift+A"), self)
        self._sc_adv.activated.connect(self.open_advanced_settings)
        self._sc_sec = QShortcut(QKeySequence("Ctrl+Shift+M"), self)
        self._sc_sec.activated.connect(self.open_security_monitoring)
        self._sc_incog = QShortcut(QKeySequence("Ctrl+Shift+I"), self)
        self._sc_incog.activated.connect(self.open_incognito_selection)
        QApplication.instance().aboutToQuit.connect(self._shutdown)

        if not defer_network:
            self.start_network(on_stage=report)

    def start_network(self, on_stage=None):
        if self._setup_mode:
            return
        chat = getattr(self, "chat_app", None)
        if chat is None:
            return
        if hasattr(chat, "start_network"):
            if callable(on_stage):
                on_stage("network")
            chat.start_network()
        discovery = getattr(self, "discovery_app", None)
        if discovery is not None and hasattr(discovery, "_refresh_identity"):
            discovery._refresh_identity()

    def _toggle_nav_rail(self):
        if self.nav_rail is None:
            return
        expanded = not self.nav_rail.is_expanded()
        self.nav_rail.set_expanded(expanded, animate=True)
        if self.title_bar is not None:
            self.title_bar.btn_menu.setChecked(expanded)

    def _edge_at(self, pos) -> Qt.Edge:
        edges = Qt.Edge(0)
        if pos.x() <= RESIZE_MARGIN:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= self.width() - RESIZE_MARGIN:
            edges |= Qt.Edge.RightEdge
        if pos.y() <= RESIZE_MARGIN:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= self.height() - RESIZE_MARGIN:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _flush_before_export(self):
        history = getattr(self.chat_app, "history", None)
        if history is not None:
            history.flush()

    def _ensure_settings_app(self):
        if self.settings_app is None:
            cls = SettingUI
            if cls is None:
                from ui.pages.settings import SettingUI as cls
            self.settings_app = cls(
                get_net=lambda: getattr(self.chat_app, "net", None),
                get_avatar=lambda pid, name=None: self.chat_app.profile.get_pixmap(pid, name=name),
                on_peer_changed=self._on_security_peer_changed,
                on_before_export=self._flush_before_export,
                on_retention_changed=self.chat_app.apply_retention,
            )
            self.stack.addWidget(self.settings_app)
            self.settings_app.btn_back.clicked.connect(lambda: self._on_select_page("lan_chat"))
        return self.settings_app

    def _ensure_discovery_app(self):
        if self.discovery_app is None:
            cls = DiscoveryUI
            if cls is None:
                from ui.pages.discovery import DiscoveryUI as cls
            self.discovery_app = cls(
                get_net=lambda: getattr(self.chat_app, "net", None),
            )
            self.stack.addWidget(self.discovery_app)
            self.discovery_app.btn_back.clicked.connect(lambda: self._on_select_page("lan_chat"))
        return self.discovery_app

    def _switch_to_page_now(self, page_key: str):
        if page_key == "lan_chat":
            self.stack.setCurrentWidget(self.chat_app)
            self._mark_active_chat_seen()
        elif page_key == "theme":
            settings_app = self._ensure_settings_app()
            settings_app._select_category(settings_app.TAB_APPEARANCE)
            self.stack.setCurrentWidget(settings_app)
            page_key = "settings"
        elif page_key == "discovery":
            discovery_app = self._ensure_discovery_app()
            self.stack.setCurrentWidget(discovery_app)
        elif page_key == "settings":
            settings_app = self._ensure_settings_app()
            self.stack.setCurrentWidget(settings_app)
        if self.nav_rail is not None:
            self.nav_rail.set_active(page_key)

    def _on_select_page(self, page_key: str):
        current = self.stack.currentWidget()
        leaving_settings = (
            self.settings_app is not None
            and current is self.settings_app
            and page_key not in ("settings", "theme")
            and hasattr(self.settings_app, "play_close_animation")
        )
        leaving_chat = (
            self.chat_app is not None
            and current is self.chat_app
            and page_key != "lan_chat"
            and hasattr(self.chat_app, "play_close_animation")
        )
        leaving_discovery = (
            self.discovery_app is not None
            and current is self.discovery_app
            and page_key != "discovery"
            and hasattr(self.discovery_app, "play_close_animation")
        )
        if leaving_settings or leaving_chat or leaving_discovery:
            leaving_widget = (
                self.settings_app if leaving_settings
                else self.chat_app if leaving_chat
                else self.discovery_app
            )
            self._pending_page_key = page_key
            if self.nav_rail is not None:
                self.nav_rail.set_active("settings" if page_key == "theme" else page_key)
            if getattr(self, "_page_closing_widget", None) is leaving_widget:
                return
            self._page_closing_widget = leaving_widget

            def _finish(expected=leaving_widget):
                if getattr(self, "_page_closing_widget", None) is not expected:
                    return
                self._page_closing_widget = None
                target = getattr(self, "_pending_page_key", None)
                self._pending_page_key = None
                if target is not None:
                    self._switch_to_page_now(target)

            leaving_widget.play_close_animation(on_finished=_finish)
            return

        closing_widget = getattr(self, "_page_closing_widget", None)
        if closing_widget is not None:
            self._page_closing_widget = None
            self._pending_page_key = None
            if hasattr(closing_widget, "_stop_open_animation"):
                closing_widget._stop_open_animation()
            elif hasattr(closing_widget, "_stop_ui_animation"):
                closing_widget._stop_ui_animation()
            elif hasattr(closing_widget, "_stop_page_animation"):
                closing_widget._stop_page_animation()

        self._switch_to_page_now(page_key)

    def _mark_active_chat_seen(self):
        chat = getattr(self, "chat_app", None)
        if chat is None:
            return
        stack = getattr(self, "stack", None)
        if stack is not None and stack.currentWidget() is not chat:
            return
        unread = getattr(chat, "unread_peers", None)
        if unread is None:
            return
        active = getattr(chat, "active_peer_id", None)
        if active and active in unread:
            unread.discard(active)
            if hasattr(chat, "_refresh_peer_list"):
                chat._refresh_peer_list()
        if not unread:
            notif_helper.flash_taskbar(self, stop=True)

    def eventFilter(self, obj, event):
        if not self._setup_mode and not self.isMaximized() and self.isVisible():
            if not (obj is self or (isinstance(obj, QWidget) and obj.window() is self)):
                return super().eventFilter(obj, event)
            etype = event.type()
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                pos = self.mapFromGlobal(event.globalPosition().toPoint())
                if self.rect().contains(pos):
                    edges = self._edge_at(pos)
                    if edges != Qt.Edge(0):
                        wh = self.windowHandle()
                        if wh is not None and wh.startSystemResize(edges):
                            return True
        return super().eventFilter(obj, event)

    def _on_security_peer_changed(self, peer_id: str):
        if hasattr(self.chat_app, "on_peer_security_changed"):
            self.chat_app.on_peer_security_changed(peer_id)
        else:
            self.chat_app._refresh_peer_list(immediate=True)
            self.chat_app._update_private_header_status(peer_id)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.title_bar is not None:
            self.title_bar.sync_max_icon()

    def _on_app_state_changed(self, state):
        net = getattr(getattr(self, "chat_app", None), "net", None)
        focused = (
            state == Qt.ApplicationState.ApplicationActive
            and self.isVisible()
            and not self.isMinimized()
        )
        if net is not None and hasattr(net, "set_group_check_paused"):
            net.set_group_check_paused(not focused)
        if state != Qt.ApplicationState.ApplicationActive:
            return
        if net is not None:
            net.on_app_focused()
        self._mark_active_chat_seen()

    def _setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = self.windowIcon()
        if icon.isNull():
            logo_path = resource_path("assets/icons/icon_logo.png")
            if os.path.exists(logo_path):
                icon = QIcon(logo_path)
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip("Ginkgo App")

        menu = QMenu(self)
        act_open = QAction("Open Ginkgo App", menu)
        act_open.triggered.connect(self._show_from_tray)
        act_quit = QAction("Quit", menu)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_open)
        menu.addSeparator()
        menu.addAction(act_quit)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray
        QApplication.setQuitOnLastWindowClosed(False)

    def _close_to_tray_enabled(self) -> bool:
        if self._tray is None or not self._tray.isVisible():
            return False
        return configreader.get_close_to_tray()

    def _hide_to_tray(self):
        window_state.save(self, self.chat_app.sidebar_width())
        net = getattr(getattr(self, "chat_app", None), "net", None)
        if net is not None:
            net.set_presence_paused(True)
        self.hide()
        chat_app = getattr(self, "chat_app", None)
        if chat_app is not None and hasattr(chat_app, "wipe_sensitive_ram"):
            chat_app.wipe_sensitive_ram()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            self._tray.showMessage(
                "Ginkgo App",
                "Ginkgo App is still running in the system tray. "
                "Right-click the tray icon and choose Quit to exit.",
                QSystemTrayIcon.MessageIcon.Information, 4000)

    def _prompt_session_unlock_if_needed(self) -> bool:
        if not getattr(self, "_locked_on_session", False):
            return True
        from core import vault_lock, security_events
        if not vault_lock.is_vault_locked():
            self._locked_on_session = False
            return True
        from ui.components.lock_dialog import AppLockDialog
        dlg = AppLockDialog(
            reason="Session Locked — Re-authenticate",
            allow_cancel=True,
            parent=self,
        )
        if dlg.exec() == dlg.DialogCode.Accepted:
            dlg.passphrase = ""
            dlg.unlocked_blob = None
            self._locked_on_session = False
            security_events.emit("VAULT", "session_unlocked", "Re-authenticated after Windows session lock")
            return True
        return False

    def _show_from_tray(self):
        if not self._prompt_session_unlock_if_needed():
            return
        restoring = self.isMinimized() or not self.isVisible()
        net = getattr(getattr(self, "chat_app", None), "net", None)
        if net is not None:
            net.set_presence_paused(False)
            if restoring and hasattr(net, "announce_on_restore"):
                net.announce_on_restore()
        if self.isMinimized():
            self.showNormal()
        elif not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()
        self._apply_win11_rounded_corners()
        self.apply_screen_capture_protection()
        chat_app = getattr(self, "chat_app", None)
        if chat_app is not None and hasattr(chat_app, "restore_after_ram_wipe"):
            chat_app.restore_after_ram_wipe()
        if self.title_bar is not None:
            self.title_bar.sync_max_icon()

    def show_chat_page(self):
        self._show_from_tray()
        self.stack.setCurrentWidget(self.chat_app)
        if getattr(self, "nav_rail", None) is not None:
            self.nav_rail.set_active("lan_chat")
        notif_helper.bring_to_front(self)

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self._show_from_tray()

    def request_user_close(self):
        if not self._setup_mode and self._close_to_tray_enabled():
            self._hide_to_tray()
            return
        self.close()

    def _quit_app(self):
        self._shutdown()
        QApplication.quit()

    def closeEvent(self, event):
        if self._setup_mode:
            self._shutdown()
            super().closeEvent(event)
            QApplication.quit()
            return
        if event.spontaneous() and self._close_to_tray_enabled():
            event.ignore()
            self._hide_to_tray()
            return
        self._shutdown()
        super().closeEvent(event)
        QApplication.quit()

    def _shutdown(self):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        if getattr(self, "_wts_registered_hwnd", 0):
            try:
                from core import process_hardening
                process_hardening.unregister_session_notifications(self._wts_registered_hwnd)
            except Exception as exc:
                _log_warning("_shutdown | Failed to unregister WTS notifications", exc)
            self._wts_registered_hwnd = 0
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception as exc:
                _log_warning("_shutdown | Failed to remove event filter", exc)
        setup_wizard = getattr(self, "setup_wizard", None)
        if setup_wizard is not None and hasattr(setup_wizard, "stop_workers"):
            try:
                setup_wizard.stop_workers()
            except Exception as exc:
                _log_warning("_shutdown | Failed to stop setup workers", exc)
        try:
            from ui.chat import quick_reply
            quick_reply.close_all_quick_replies()
        except Exception as exc:
            _log_warning("_shutdown | Failed to close quick replies", exc)
        if "ui.sound_player" in sys.modules:
            try:
                from ui import sound_player
                sound_player.stop_all()
            except Exception as exc:
                _log_warning("_shutdown | Failed to stop sounds", exc)
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception as exc:
                _log_warning("_shutdown | Failed to hide tray icon", exc)
        chat_app = getattr(self, "chat_app", None)
        if chat_app is not None:
            try:
                window_state.save(self, chat_app.sidebar_width())
            except Exception as exc:
                _log_warning("_shutdown | Failed to save window state", exc)
            if hasattr(chat_app, "shutdown"):
                try:
                    chat_app.shutdown()
                except Exception as exc:
                    userdata.log_exception("[MAIN_WINDOW] _shutdown | Failed to shut down chat", exc)
            else:
                if hasattr(chat_app, "_call_stop_ringtone"):
                    try:
                        chat_app._call_stop_ringtone()
                    except Exception as exc:
                        _log_warning("_shutdown | Failed to stop ringtone", exc)
                call_audio = getattr(chat_app, "_call_audio", None)
                if call_audio is not None:
                    try:
                        call_audio.stop()
                    except Exception as exc:
                        _log_warning("_shutdown | Failed to stop call audio", exc)
                    chat_app._call_audio = None
                voice_rec = getattr(chat_app, "_voice_recorder", None)
                if voice_rec is not None:
                    try:
                        voice_rec.cancel()
                    except Exception as exc:
                        _log_warning("_shutdown | Failed to cancel voice recording", exc)
                if hasattr(chat_app, "_clear_all_staged"):
                    try:
                        chat_app._clear_all_staged()
                    except Exception as exc:
                        _log_warning("_shutdown | Failed to clear staged attachments", exc)
                if hasattr(chat_app, "_save_fixed_groups"):
                    try:
                        chat_app._save_fixed_groups()
                    except Exception as exc:
                        userdata.log_exception("[MAIN_WINDOW] _shutdown | Failed to save fixed groups", exc)
                if hasattr(chat_app, "net"):
                    try:
                        chat_app.net.stop()
                    except Exception as exc:
                        userdata.log_exception("[MAIN_WINDOW] _shutdown | Failed to stop network", exc)
                if hasattr(chat_app, "history"):
                    try:
                        chat_app._purge_group_history()
                    except Exception as exc:
                        userdata.log_exception("[MAIN_WINDOW] _shutdown | Failed to purge group history", exc)
                    try:
                        chat_app.history.stop()
                    except Exception as exc:
                        userdata.log_exception("[MAIN_WINDOW] _shutdown | Failed to stop history writer", exc)
        settings_app = getattr(self, "settings_app", None)
        if settings_app is not None and hasattr(settings_app, "stop_background_jobs"):
            try:
                settings_app.stop_background_jobs()
            except Exception as exc:
                _log_warning("_shutdown | Failed to stop settings jobs", exc)
        discovery_app = getattr(self, "discovery_app", None)
        if discovery_app is not None and hasattr(discovery_app, "stop_background_jobs"):
            try:
                discovery_app.stop_background_jobs()
            except Exception as exc:
                _log_warning("_shutdown | Failed to stop discovery jobs", exc)
        for attr in ("_advanced_settings_win", "_security_monitoring_win"):
            sub = getattr(self, attr, None)
            if sub is not None:
                try:
                    sub.close()
                except Exception:
                    pass
                setattr(self, attr, None)

    def showEvent(self, event):
        super().showEvent(event)
        self._install_win32_frame_styles()
        self._apply_win11_rounded_corners()
        chat_app = getattr(self, "chat_app", None)
        if chat_app is not None and hasattr(chat_app, "restore_after_ram_wipe"):
            chat_app.restore_after_ram_wipe()
        if self.title_bar is not None:
            self.title_bar.sync_max_icon()

    def _install_win32_frame_styles(self):
        if sys.platform != "win32" or getattr(self, "_setup_mode", False) or self._win32_frame_installed:
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            user32, _ = _get_win32_apis()
            GWL_STYLE = -16
            WS_THICKFRAME = 0x00040000
            WS_CAPTION = 0x00C00000
            WS_SYSMENU = 0x00080000
            WS_MINIMIZEBOX = 0x00020000
            WS_MAXIMIZEBOX = 0x00010000
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_NOZORDER = 0x0004
            SWP_FRAMECHANGED = 0x0020

            style = user32.GetWindowLongW(hwnd, GWL_STYLE)
            new_style = style | WS_THICKFRAME | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
            if new_style != style:
                user32.SetWindowLongW(hwnd, GWL_STYLE, new_style)
                user32.SetWindowPos(
                    hwnd, 0, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED,
                )
            self._win32_frame_installed = True
            self.apply_screen_capture_protection()
            if not getattr(self, "_wts_registered_hwnd", 0):
                from core import process_hardening
                if process_hardening.register_session_notifications(hwnd):
                    self._wts_registered_hwnd = hwnd
        except Exception as exc:
            _log_warning("_install_win32_frame_styles | Failed to apply window frame styles", exc)

    def apply_screen_capture_protection(self, enabled=None):
        if sys.platform != "win32":
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            from core import process_hardening
            flag = configreader.get_block_screen_capture() if enabled is None else bool(enabled)
            process_hardening.apply_screen_capture_protection(hwnd, flag)
            for attr in ("_advanced_settings_win", "_security_monitoring_win"):
                sub = getattr(self, attr, None)
                if sub is not None and hasattr(sub, "apply_screen_capture_protection"):
                    sub.apply_screen_capture_protection(flag)
        except Exception as exc:
            _log_warning("apply_screen_capture_protection | Failed to update display affinity", exc)

    def _close_history_for_migration(self):
        chat_app = getattr(self, "chat_app", None)
        history = getattr(chat_app, "history", None)
        if history is not None:
            try:
                history.flush()
            except Exception:
                pass
            store = getattr(history, "store", None)
            if store is not None:
                store.close()

    def _reopen_history_after_migration(self):
        chat_app = getattr(self, "chat_app", None)
        if chat_app is not None and hasattr(chat_app, "restore_after_ram_wipe"):
            chat_app.restore_after_ram_wipe()

    def open_incognito_selection(self):
        if getattr(self, "_setup_mode", False) or getattr(self, "_locked_on_session", False):
            return
        chat_app = getattr(self, "chat_app", None)
        if chat_app is None:
            return
        stack = getattr(self, "stack", None)
        if stack is not None and stack.currentWidget() is not chat_app:
            self._on_select_page("lan_chat")
        if hasattr(chat_app, "open_incognito_selection"):
            chat_app.open_incognito_selection()

    def open_advanced_settings(self):
        from core import security_events
        from ui.pages.advanced_settings import AdvancedSettingsWindow
        win = getattr(self, "_advanced_settings_win", None)
        if win is None:
            chat_app = getattr(self, "chat_app", None)
            win = AdvancedSettingsWindow(
                get_net=lambda: getattr(chat_app, "net", None),
                get_history=lambda: getattr(chat_app, "history", None),
                on_screen_capture_changed=self.apply_screen_capture_protection,
                on_strict_ram_changed=lambda enabled: (
                    chat_app.apply_strict_ram_mode(enabled)
                    if chat_app is not None and hasattr(chat_app, "apply_strict_ram_mode") else None
                ),
                on_adapter_bound=lambda: (
                    chat_app.rebind_network_adapter()
                    if chat_app is not None and hasattr(chat_app, "rebind_network_adapter") else None
                ),
                on_close_history=self._close_history_for_migration,
                on_reopen_history=self._reopen_history_after_migration,
                on_security_changed=self._refresh_security_views,
            )
            self._advanced_settings_win = win
        security_events.emit("UI", "open_advanced_settings", "Opened start:advancedsettings")
        win.refresh_all()
        if win.isMinimized():
            win.showNormal()
        win.show()
        win.raise_()
        win.activateWindow()

    def open_security_monitoring(self):
        from core import security_events
        from ui.pages.security_monitoring import SecurityMonitoringWindow
        win = getattr(self, "_security_monitoring_win", None)
        if win is None:
            chat_app = getattr(self, "chat_app", None)
            win = SecurityMonitoringWindow(
                get_net=lambda: getattr(chat_app, "net", None),
                get_history=lambda: getattr(chat_app, "history", None),
            )
            self._security_monitoring_win = win
        security_events.emit("UI", "open_security_monitoring", "Opened start:securitymonitoring")
        win.refresh_snapshot()
        if win.isMinimized():
            win.showNormal()
        win.show()
        win.raise_()
        win.activateWindow()

    def _refresh_security_views(self):
        mon = getattr(self, "_security_monitoring_win", None)
        if mon is not None and mon.isVisible():
            mon.refresh_snapshot()
        settings_app = getattr(self, "settings_app", None)
        if settings_app is not None and hasattr(settings_app, "vault_card"):
            try:
                settings_app.vault_card.refresh()
            except Exception:
                pass

    def nativeEvent(self, eventType, message):
        if sys.platform == "win32" and not getattr(self, "_setup_mode", False):
            try:
                user32, _ = _get_win32_apis()
                msg = _WIN32_MSG.from_address(int(message))
                if msg.message == 0x02B1 and msg.wParam == 0x7:
                    from core import vault_lock, security_events
                    chat_app = getattr(self, "chat_app", None)
                    if chat_app is not None and hasattr(chat_app, "wipe_sensitive_ram"):
                        chat_app.wipe_sensitive_ram()
                    if vault_lock.is_vault_locked():
                        self._locked_on_session = True
                        self.hide()
                        for attr in ("_advanced_settings_win", "_security_monitoring_win"):
                            sub = getattr(self, attr, None)
                            if sub is not None and sub.isVisible():
                                sub.hide()
                        security_events.emit("VAULT", "session_locked", "Windows session locked; UI hidden pending Argon2id unlock")
                    return False, 0
                if msg.message == 0x02B1 and msg.wParam == 0x8:
                    if getattr(self, "_locked_on_session", False):
                        if self._prompt_session_unlock_if_needed():
                            self.show()
                            self.raise_()
                            self.activateWindow()
                            chat_app = getattr(self, "chat_app", None)
                            if chat_app is not None and hasattr(chat_app, "restore_after_ram_wipe"):
                                chat_app.restore_after_ram_wipe()
                        return False, 0
                    if self.isVisible() and not self.isMinimized():
                        chat_app = getattr(self, "chat_app", None)
                        if chat_app is not None and hasattr(chat_app, "restore_after_ram_wipe"):
                            chat_app.restore_after_ram_wipe()
                    return False, 0
                if msg.message == 0x0083 and msg.wParam:
                    if user32.IsZoomed(msg.hWnd):
                        border_pad = user32.GetSystemMetrics(92)
                        pad_x = user32.GetSystemMetrics(32) + border_pad
                        pad_y = user32.GetSystemMetrics(33) + border_pad
                        params = _WIN32_NCCALCSIZE_PARAMS.from_address(msg.lParam)
                        params.rgrc[0].left += pad_x
                        params.rgrc[0].top += pad_y
                        params.rgrc[0].right -= pad_x
                        params.rgrc[0].bottom -= pad_y
                    return True, 0

                if msg.message == 0x0084:
                    rect = _wintypes.RECT()
                    user32.GetWindowRect(msg.hWnd, _ctypes.byref(rect))
                    x = _ctypes.c_short(msg.lParam & 0xFFFF).value
                    y = _ctypes.c_short((msg.lParam >> 16) & 0xFFFF).value
                    if not user32.IsZoomed(msg.hWnd):
                        b = int(RESIZE_MARGIN * self.devicePixelRatioF()) + 1
                        left = x < rect.left + b
                        right = x >= rect.right - b
                        top = y < rect.top + b
                        bottom = y >= rect.bottom - b
                        if top and left:
                            return True, 13
                        if top and right:
                            return True, 14
                        if bottom and left:
                            return True, 16
                        if bottom and right:
                            return True, 17
                        if left:
                            return True, 10
                        if right:
                            return True, 11
                        if top:
                            return True, 12
                        if bottom:
                            return True, 15
                    if self.title_bar is not None:
                        local = self.title_bar.mapFromGlobal(QCursor.pos())
                        if self.title_bar.rect().contains(local):
                            child = self.title_bar.childAt(local)
                            if child is None or isinstance(child, QLabel):
                                return True, 2
            except Exception as exc:
                _log_warning("nativeEvent | Failed to handle native window event", exc)
        return super().nativeEvent(eventType, message)

    def _apply_win11_rounded_corners(self):
        if sys.platform != "win32" or getattr(self, "_setup_mode", False):
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            _, dwmapi = _get_win32_apis()
            if dwmapi is None:
                return
            DWMWA_WINDOW_CORNER_PREFERENCE = 33
            DWMWCP_DONOTROUND = 1
            DWMWCP_ROUND = 2
            pref = _ctypes.c_int(DWMWCP_DONOTROUND if self.isMaximized() else DWMWCP_ROUND)
            dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, _ctypes.byref(pref), _ctypes.sizeof(pref)
            )
        except Exception as exc:
            _log_warning("_apply_win11_rounded_corners | Failed to apply rounded corners", exc)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._apply_win11_rounded_corners()
            if getattr(self, "title_bar", None) is not None:
                self.title_bar.sync_max_icon()
            is_min = self.isMinimized()
            was_min = getattr(self, "_was_minimized", False)
            self._was_minimized = is_min
            net = getattr(getattr(self, "chat_app", None), "net", None)
            if net is not None:
                net.set_presence_paused(is_min)
                if not is_min and hasattr(net, "set_group_check_paused"):
                    app = QApplication.instance()
                    is_active = (
                        app is not None
                        and app.applicationState() == Qt.ApplicationState.ApplicationActive
                    )
                    net.set_group_check_paused(not is_active)
                if was_min and not is_min and hasattr(net, "announce_on_restore"):
                    net.announce_on_restore()
