import os
import sys

from PySide6.QtWidgets import (
    QApplication, QFrame, QMainWindow, QWidget, QLabel, QPushButton,
    QVBoxLayout, QHBoxLayout, QStackedWidget,
    QGraphicsScene, QGraphicsPixmapItem, QGraphicsBlurEffect, QMessageBox,
    QMenu, QSystemTrayIcon,
)
from PySide6.QtCore import Qt, QEvent, QRectF, QSize
from PySide6.QtGui import QCursor, QPixmap, QIcon, QImage, QPainter, QPainterPath, QColor, QPen, QAction

from config import reader as configreader
from utils import icons as icons
from utils import notif_helper as notif_helper
from core import single_instance as single_instance
from data import userdata as userdata
from core import window_state as window_state
from appearance import theme, qfont, load_app_fonts, resource_path
from ui.pages.lan_chat import LanChatUI
from ui.pages.settings import SettingUI
from ui.pages.theme import ThemeUI
from ui.pages.discovery import DiscoveryUI

WINDOW_WIDTH = 700
WINDOW_HEIGHT = 600
TITLEBAR_HEIGHT = 34
NAV_RAIL_WIDTH = 56
NAV_BTN_SIZE = 42
NAV_ICON_SIZE = 20
RESIZE_MARGIN = 5


class SideMenu:
    """Helper blur yang masih dipakai oleh blocked_overlay.py."""

    @staticmethod
    def _blur_pixmap(pixmap: QPixmap, radius: float) -> QImage:
        scene = QGraphicsScene()
        item = QGraphicsPixmapItem(pixmap)
        effect = QGraphicsBlurEffect()
        effect.setBlurRadius(radius)
        effect.setBlurHints(QGraphicsBlurEffect.BlurHint.QualityHint)
        item.setGraphicsEffect(effect)
        scene.addItem(item)

        img = QImage(pixmap.size(), QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        rect = QRectF(img.rect())
        scene.render(painter, rect, rect)
        painter.end()
        return img


class _TitleBar(QFrame):
    """Custom title bar dengan ikon aplikasi, tombol pill 'Menu' untuk hide/show sidebar, dan kontrol jendela."""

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

        # Tombol pill "Menu" di title bar untuk toggle (hide/show) sidebar kiri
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
        self.btn_close.clicked.connect(self._win.close)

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
    """Sidebar navigasi di sisi kiri dengan tombol kotak ikon saja (tanpa teks tambahan)."""

    def __init__(self, on_select_page, parent=None):
        super().__init__(parent)
        self._on_select = on_select_page
        self._buttons: dict[str, QPushButton] = {}
        self.setObjectName("navRail")
        self.setFixedWidth(NAV_RAIL_WIDTH)
        self.setStyleSheet(
            f"QFrame#navRail {{ background-color: {theme.topbar.background};"
            f" border-right: 1px solid {theme.border.default}; }}"
        )

        lay = QVBoxLayout(self)
        lay.setContentsMargins(7, 10, 7, 10)
        lay.setSpacing(8)
        lay.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)

        top_items = [
            ("lan_chat", "chat", "💬", "Lan Chat"),
            ("discovery", "security", "🔗", "Discovery"),
            ("theme", "theme", "🎨", "Theme"),
        ]
        for key, icon_name, fallback, tip in top_items:
            btn = self._make_btn(key, icon_name, fallback, tip)
            lay.addWidget(btn, alignment=Qt.AlignmentFlag.AlignHCenter)

        lay.addStretch(1)

        btn_settings = self._make_btn("settings", "settings", "⚙", "Settings")
        lay.addWidget(btn_settings, alignment=Qt.AlignmentFlag.AlignHCenter)

        self.set_active("lan_chat")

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
    def __init__(self, setup_mode: bool = False):
        super().__init__()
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
        self.side_menu = None
        self.title_bar = None
        self.nav_rail = None
        self._win32_frame_installed = False

        if self._setup_mode:
            from ui.pages.setup_wizard import SetupWizard
            self.setup_wizard = SetupWizard(self)
            self.setCentralWidget(self.setup_wizard)
            QApplication.instance().aboutToQuit.connect(self._shutdown)
            return

        # Frameless custom title bar agar tombol pill "Menu" menyatu di Title Bar
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.FramelessWindowHint)
        self.setMouseTracking(True)

        central = QWidget()
        central.setMouseTracking(True)
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # --- Custom Title Bar (dengan tombol pill "Menu") ---
        self.title_bar = _TitleBar(self, self._toggle_nav_rail)
        self.btn_menu = self.title_bar.btn_menu
        root_layout.addWidget(self.title_bar)

        # --- Body: Sidebar kotak ikon di kiri + Stacked pages di kanan ---
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.nav_rail = NavRail(self._on_select_page, central)
        body.addWidget(self.nav_rail)

        self.stack = QStackedWidget()
        body.addWidget(self.stack, stretch=1)
        root_layout.addLayout(body, stretch=1)

        self.chat_app = LanChatUI(username=self.username)
        self.settings_app = SettingUI(
            get_net=lambda: getattr(self.chat_app, "net", None),
            get_avatar=lambda pid: self.chat_app.profile.get_pixmap(pid),
            on_peer_changed=self._on_security_peer_changed,
            on_before_export=self._flush_before_export,
            on_retention_changed=self.chat_app.apply_retention,
        )
        self.theme_app = ThemeUI()
        self.discovery_app = DiscoveryUI(
            get_net=lambda: getattr(self.chat_app, "net", None),
        )
        # discovery/chat listener is created and chat/file-transfer remain intact.

        self.stack.addWidget(self.chat_app)             # index 0
        self.stack.addWidget(self.settings_app)         # index 1
        self.stack.addWidget(self.theme_app)            # index 2
        self.stack.addWidget(self.discovery_app)        # index 3
        self.stack.setCurrentWidget(self.chat_app)
        self.chat_app.apply_sidebar_width(self._saved_state.get("sidebar"))

        # Tombol back (←) di halaman Settings/Theme/Discovery kembali ke Lan Chat
        self.settings_app.btn_back.clicked.connect(lambda: self._on_select_page("lan_chat"))
        self.theme_app.btn_back.clicked.connect(lambda: self._on_select_page("lan_chat"))
        self.discovery_app.btn_back.clicked.connect(lambda: self._on_select_page("lan_chat"))

        QApplication.instance().installEventFilter(self)
        QApplication.instance().applicationStateChanged.connect(self._on_app_state_changed)

        # --- System tray: tombol silang menyembunyikan jendela, aplikasi tetap berjalan ---
        self._setup_tray()
        # Jaring pengaman: apa pun cara aplikasi berhenti (Quit di tray, restart, sesi Windows
        # berakhir), jaringan dihentikan dan data ditulis. _shutdown() aman dipanggil berulang.
        QApplication.instance().aboutToQuit.connect(self._shutdown)

    # ------------------------------------------------------------------
    def _toggle_nav_rail(self):
        if self.nav_rail is None:
            return
        visible = not self.nav_rail.isVisible()
        self.nav_rail.setVisible(visible)
        if self.title_bar is not None:
            self.title_bar.btn_menu.setChecked(visible)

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
        """Tulis histori yang masih tertunda di penulis latar, supaya ekspor memuat pesan terbaru."""
        history = getattr(self.chat_app, "history", None)
        if history is not None:
            history.flush()

    def _on_select_page(self, page_key: str):
        if page_key == "lan_chat":
            self.stack.setCurrentWidget(self.chat_app)
        elif page_key == "theme":
            self.stack.setCurrentWidget(self.theme_app)
        elif page_key == "discovery":
            self.stack.setCurrentWidget(self.discovery_app)
        elif page_key == "settings":
            self.stack.setCurrentWidget(self.settings_app)
        if self.nav_rail is not None:
            self.nav_rail.set_active(page_key)

    # ------------------------------------------------------------------
    def eventFilter(self, obj, event):
        """Tangani resize tepi jendela frameless saat mouse di pinggir jendela."""
        if not self._setup_mode and not self.isMaximized() and self.isVisible():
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
        """Halaman Security mengubah status peer (blokir / buka blokir / percayai kunci atau IP):
        segarkan daftar kontak dan header chat yang sedang terbuka."""
        self.chat_app._refresh_peer_list(immediate=True)
        self.chat_app._update_private_header_status(peer_id)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.title_bar is not None:
            self.title_bar.sync_max_icon()

    # ------------------------------------------------------------------
    def _on_app_state_changed(self, state):
        """Fokus kembali (termasuk dibuka dari minimize) -> segarkan jaringan + cek peer aktif.
        Saat minimize/kehilangan fokus tidak ada yang perlu dihentikan: tidak ada lagi
        pengumuman berkala, dan listener + balasan ack harus tetap jalan."""
        if state != Qt.ApplicationState.ApplicationActive:
            return
        net = getattr(self.chat_app, "net", None)
        if net is not None:
            net.on_app_focused()

    # ------------------------------------------------------------------
    # System tray
    def _setup_tray(self):
        """Ikon di system tray + menu (Open / Quit). Tanpa tray yang tersedia (sebagian desktop
        Linux), tombol silang tetap menutup aplikasi seperti biasa."""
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
        # Jendela utama yang tersembunyi + jendela mandiri (mis. dialog tanpa induk) yang ditutup tidak boleh
        # menghentikan aplikasi: keluar hanya lewat _quit_app() / restart / jendela ditutup tanpa tray.
        QApplication.setQuitOnLastWindowClosed(False)

    def _close_to_tray_enabled(self) -> bool:
        """Tombol silang -> sembunyi ke tray. Bisa dimatikan lewat config.conf: [app] close_to_tray = false."""
        if self._tray is None or not self._tray.isVisible():
            return False
        try:
            return configreader.config.getboolean("app", "close_to_tray", fallback=True)
        except Exception:
            return True

    def _hide_to_tray(self):
        window_state.save(self, self.chat_app.sidebar_width())
        net = getattr(getattr(self, "chat_app", None), "net", None)
        if net is not None:
            net.set_presence_paused(True)
        if getattr(self, "side_menu", None) is not None:
            self.side_menu.hide()
        self.hide()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            self._tray.showMessage(
                "Ginkgo App",
                "Ginkgo App is still running in the system tray. "
                "Right-click the tray icon and choose Quit to exit.",
                QSystemTrayIcon.MessageIcon.Information, 4000)

    def _show_from_tray(self):
        net = getattr(getattr(self, "chat_app", None), "net", None)
        if net is not None:
            net.set_presence_paused(False)
        if self.isMinimized():
            self.showNormal()
        elif not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()
        self._apply_win11_rounded_corners()
        if self.title_bar is not None:
            self.title_bar.sync_max_icon()

    def show_chat_page(self):
        """Dipakai klik toast: tampilkan jendela (dari tray / minimize / di belakang aplikasi lain) dan pindah ke
        halaman chat, apa pun halaman yang sedang terbuka (mis. Settings)."""
        self._show_from_tray()
        self.stack.setCurrentWidget(self.chat_app)
        if getattr(self, "nav_rail", None) is not None:
            self.nav_rail.set_active("lan_chat")
        if getattr(self, "side_menu", None) is not None:
            self.side_menu.hide()
        notif_helper.bring_to_front(self)

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self._show_from_tray()

    def _quit_app(self):
        """Keluar sungguhan (menu tray -> Quit)."""
        self._shutdown()
        QApplication.quit()

    def closeEvent(self, event):
        """Tombol silang / Alt+F4 dari user (event spontan) menyembunyikan jendela ke system tray
        dan aplikasi tetap berjalan (pesan tetap diterima, notifikasi tetap muncul). Penutupan dari
        kode (restart, Quit) dan penutupan saat tray tidak ada/dimatikan benar-benar keluar."""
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
        QApplication.quit()      # quitOnLastWindowClosed dimatikan saat ada tray, jadi keluar eksplisit

    def _shutdown(self):
        """Setara on_closing() di versi Tkinter - hentikan LANMessenger dengan bersih sebelum
        aplikasi benar-benar keluar. Idempoten: dipanggil dari closeEvent, menu tray Quit, dan
        sinyal aboutToQuit."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        from ui.chat import quick_reply
        quick_reply.close_all_quick_replies()
        if self._tray is not None:
            self._tray.hide()          # ikon tidak tertinggal di tray sesudah proses berakhir
        chat_app = getattr(self, "chat_app", None)
        if chat_app is not None:
            window_state.save(self, chat_app.sidebar_width())
            if hasattr(chat_app, "net"):
                chat_app.net.stop()
            if hasattr(chat_app, "history"):
                chat_app._purge_group_history()
                chat_app.history.stop()    # tulis histori yang masih tertunda di penulis latar
        settings_app = getattr(self, "settings_app", None)
        if settings_app is not None and hasattr(settings_app, "_running"):
            settings_app._running = False

    def showEvent(self, event):
        super().showEvent(event)
        self._install_win32_frame_styles()
        self._apply_win11_rounded_corners()
        if self.title_bar is not None:
            self.title_bar.sync_max_icon()

    def _install_win32_frame_styles(self):
        """Aktifkan gaya Win32 native (WS_THICKFRAME | WS_CAPTION | WS_MINIMIZEBOX | WS_MAXIMIZEBOX)
        supaya animasi minimize/maximize Windows, Aero Snap, dan klik taskbar berjalan normal
        meski memakai custom title bar."""
        if sys.platform != "win32" or getattr(self, "_setup_mode", False) or self._win32_frame_installed:
            return
        try:
            import ctypes
            hwnd = int(self.winId())
            if not hwnd:
                return
            user32 = ctypes.windll.user32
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
        except Exception:
            pass

    def nativeEvent(self, eventType, message):
        """Tangani WM_NCCALCSIZE & WM_NCHITTEST di Windows agar frame native tak digambar
        tetapi animasi minimize/maximize, Aero Snap, dan resize tepi tetap 100% native."""
        if sys.platform == "win32" and not getattr(self, "_setup_mode", False):
            try:
                import ctypes
                from ctypes import wintypes

                class _MSG(ctypes.Structure):
                    _fields_ = [
                        ("hWnd", wintypes.HWND),
                        ("message", wintypes.UINT),
                        ("wParam", wintypes.WPARAM),
                        ("lParam", wintypes.LPARAM),
                        ("time", wintypes.DWORD),
                        ("pt", wintypes.POINT),
                    ]

                class _NCCALCSIZE_PARAMS(ctypes.Structure):
                    _fields_ = [("rgrc", wintypes.RECT * 3), ("lppos", ctypes.c_void_p)]

                msg = _MSG.from_address(int(message))
                if msg.message == 0x0083 and msg.wParam:  # WM_NCCALCSIZE
                    user32 = ctypes.windll.user32
                    if user32.IsZoomed(msg.hWnd):
                        # Saat maximized, Windows melebihkan frame resize keluar layar: potong agar pas
                        pad = user32.GetSystemMetrics(32) + user32.GetSystemMetrics(92)  # SM_CXSIZEFRAME + SM_CXPADDEDBORDER
                        params = _NCCALCSIZE_PARAMS.from_address(msg.lParam)
                        params.rgrc[0].left += pad
                        params.rgrc[0].top += pad
                        params.rgrc[0].right -= pad
                        params.rgrc[0].bottom -= pad
                    return True, 0

                if msg.message == 0x0084:  # WM_NCHITTEST
                    user32 = ctypes.windll.user32
                    rect = wintypes.RECT()
                    user32.GetWindowRect(msg.hWnd, ctypes.byref(rect))
                    x = ctypes.c_short(msg.lParam & 0xFFFF).value
                    y = ctypes.c_short((msg.lParam >> 16) & 0xFFFF).value
                    if not user32.IsZoomed(msg.hWnd):
                        b = int(RESIZE_MARGIN * self.devicePixelRatioF()) + 1
                        left = x < rect.left + b
                        right = x >= rect.right - b
                        top = y < rect.top + b
                        bottom = y >= rect.bottom - b
                        if top and left:
                            return True, 13    # HTTOPLEFT
                        if top and right:
                            return True, 14    # HTTOPRIGHT
                        if bottom and left:
                            return True, 16    # HTBOTTOMLEFT
                        if bottom and right:
                            return True, 17    # HTBOTTOMRIGHT
                        if left:
                            return True, 10    # HTLEFT
                        if right:
                            return True, 11    # HTRIGHT
                        if top:
                            return True, 12    # HTTOP
                        if bottom:
                            return True, 15    # HTBOTTOM
                    if self.title_bar is not None:
                        local = self.title_bar.mapFromGlobal(QCursor.pos())
                        if self.title_bar.rect().contains(local):
                            child = self.title_bar.childAt(local)
                            if child is None or isinstance(child, QLabel):
                                return True, 2  # HTCAPTION (drag, Aero Snap, double-click max, system menu)
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def _apply_win11_rounded_corners(self):
        """Terapkan sudut melengkung + bayangan native Windows 11 (DWMWA_WINDOW_CORNER_PREFERENCE)."""
        if sys.platform != "win32" or getattr(self, "_setup_mode", False):
            return
        try:
            import ctypes
            hwnd = int(self.winId())
            if not hwnd:
                return
            DWMWA_WINDOW_CORNER_PREFERENCE = 33
            DWMWCP_DONOTROUND = 1
            DWMWCP_ROUND = 2
            pref = ctypes.c_int(DWMWCP_DONOTROUND if self.isMaximized() else DWMWCP_ROUND)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref)
            )
        except Exception:
            pass

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._apply_win11_rounded_corners()
            if getattr(self, "title_bar", None) is not None:
                self.title_bar.sync_max_icon()
            # Event ini bisa datang SEBELUM UI selesai dibangun: window_state.restore_geometry() di awal
            # __init__ memaksimalkan jendela, dan Qt langsung memanggil changeEvent saat itu juga, padahal
            # chat_app baru dibuat beberapa baris kemudian. Tanpa getattr ganda, aplikasi gagal start.
            net = getattr(getattr(self, "chat_app", None), "net", None)
            if net is not None:
                net.set_presence_paused(self.isMinimized())

def main():
    app = QApplication(sys.argv)
    if not single_instance.acquire():
        QMessageBox.information(None, "Ginkgo App",
                                "Ginkgo App is already running. Look for it in the taskbar or the system tray.")
        return
    load_app_fonts(app)

    window = MainWindow()
    window.show()

    notices = userdata.pop_notices()
    if notices:
        box = QMessageBox(window)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Ginkgo App - Local Data")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText("\n\n".join(notices))
        box.setInformativeText(f"Data folder: {userdata.DATA_DIR}")
        box.exec()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
