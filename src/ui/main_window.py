import os
import sys

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QPushButton,
    QVBoxLayout, QHBoxLayout, QStackedWidget,
    QGraphicsScene, QGraphicsPixmapItem, QGraphicsBlurEffect, QMessageBox,
    QMenu, QSystemTrayIcon,
)
from PySide6.QtCore import Qt, QEvent, QRectF, QSize
from PySide6.QtGui import QPixmap, QIcon, QImage, QPainter, QPainterPath, QColor, QPen, QAction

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
TOPBAR_HEIGHT = 32
SIDEMENU_WIDTH = 300
MENU_MARGIN_LEFT = 5
MENU_MARGIN_TOP = 35
MENU_RADIUS = 8
MENU_ICON_SIZE = 17
MENU_BLUR_RADIUS = 14
MENU_TINT_ALPHA = 170


class SideMenu(QWidget):
    def __init__(self, parent, on_select_page):
        super().__init__(parent)
        self.on_select_page = on_select_page
        self._blur_bg = QPixmap()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)

        self.btn_lan_chat = self._make_menu_button("Lan Chat", "chat", "💬  ")
        self.btn_lan_chat.clicked.connect(lambda: self._select("lan_chat"))
        layout.addWidget(self.btn_lan_chat)

        self.btn_theme = self._make_menu_button("Theme", "theme", "🎨  ")
        self.btn_theme.clicked.connect(lambda: self._select("theme"))
        layout.addWidget(self.btn_theme)

        self.btn_discovery = self._make_menu_button("Discovery", "security", "🔗  ")
        self.btn_discovery.clicked.connect(lambda: self._select("discovery"))
        layout.addWidget(self.btn_discovery)

        self.btn_settings = self._make_menu_button("Settings", "settings", "⚙️  ")
        self.btn_settings.clicked.connect(lambda: self._select("settings"))
        layout.addWidget(self.btn_settings)

        # Tinggi mengikuti isi, bukan setinggi jendela lagi
        self.setFixedSize(SIDEMENU_WIDTH, layout.sizeHint().height())
        self.hide()

    def _make_menu_button(self, text: str, icon_name: str, fallback_prefix: str) -> QPushButton:
        # Ikon dari supportfile/<icon_name>.* (menyesuaikan ukuran sendiri); kalau tidak ada, emoji.
        ic = icons.icon(icon_name, MENU_ICON_SIZE, tint=theme.text.primary)
        btn = QPushButton(("  " + text) if ic else (fallback_prefix + text))
        if ic:
            btn.setIcon(ic)
            btn.setIconSize(QSize(MENU_ICON_SIZE, MENU_ICON_SIZE))
        btn.setFixedHeight(34)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(f"""
            QPushButton {{
                background-color: transparent;
                color: {theme.text.primary};
                border: none;
                border-radius: 6px;
                text-align: left;
                padding-left: 10px;
                font-size: 10pt;
            }}
            QPushButton:hover {{
                background-color: {theme.popup.item_hover};
            }}
            QPushButton:pressed {{
                background-color: {theme.popup.item_press};
            }}
        """)
        return btn

    def _select(self, page_key: str):
        self.on_select_page(page_key)
        self.hide()

    # --- Latar blur ---------------------------------------------------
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

    def popup_at(self, x: int, y: int):
        """Ambil tampilan jendela di belakang popup, blur, lalu tampilkan."""
        parent = self.parentWidget()
        self.hide()  # supaya popup sendiri tidak ikut terambil

        source = parent.grab()
        dpr = source.devicePixelRatio()
        source.setDevicePixelRatio(1.0)  # kerja dalam piksel fisik agar tidak bergeser di layar HiDPI

        blurred = self._blur_pixmap(source, MENU_BLUR_RADIUS * dpr)
        crop = blurred.copy(int(x * dpr), int(y * dpr),
                            int(self.width() * dpr), int(self.height() * dpr))
        self._blur_bg = QPixmap.fromImage(crop)
        self._blur_bg.setDevicePixelRatio(dpr)

        self.move(x, y)
        self.show()
        self.raise_()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5),
                            MENU_RADIUS, MENU_RADIUS)

        p.setClipPath(path)
        if not self._blur_bg.isNull():
            p.drawPixmap(0, 0, self._blur_bg)

        tint = QColor(theme.popup.background)
        tint.setAlpha(MENU_TINT_ALPHA)
        p.fillPath(path, tint)

        p.setClipping(False)
        p.setPen(QPen(QColor(theme.border.default), 1))
        p.drawPath(path)
        p.end()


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

        if self._setup_mode:
            from ui.pages.setup_wizard import SetupWizard
            self.setup_wizard = SetupWizard(self)
            self.setCentralWidget(self.setup_wizard)
            QApplication.instance().aboutToQuit.connect(self._shutdown)
            return

        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # --- Topbar ---
        self.topbar = self._build_topbar()
        root_layout.addWidget(self.topbar)

        # --- Stacked pages: LanChatUI & SettingUI ---
        self.stack = QStackedWidget()
        root_layout.addWidget(self.stack, stretch=1)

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

        # Tombol back (←) di halaman Settings kembali ke Lan Chat
        self.settings_app.btn_back.clicked.connect(lambda: self.stack.setCurrentWidget(self.chat_app))
        self.theme_app.btn_back.clicked.connect(lambda: self.stack.setCurrentWidget(self.chat_app))
        self.discovery_app.btn_back.clicked.connect(lambda: self.stack.setCurrentWidget(self.chat_app))

                # --- Side menu (popup) ---
        self.side_menu = SideMenu(central, self._on_select_page)
        self.side_menu.raise_()

        QApplication.instance().installEventFilter(self)
        QApplication.instance().applicationStateChanged.connect(self._on_app_state_changed)

        # --- System tray: tombol silang menyembunyikan jendela, aplikasi tetap berjalan ---
        self._setup_tray()
        # Jaring pengaman: apa pun cara aplikasi berhenti (Quit di tray, restart, sesi Windows
        # berakhir), jaringan dihentikan dan data ditulis. _shutdown() aman dipanggil berulang.
        QApplication.instance().aboutToQuit.connect(self._shutdown)

    # ------------------------------------------------------------------
    def _build_topbar(self) -> QWidget:
        bar = QWidget()
        bar.setFixedHeight(TOPBAR_HEIGHT)
        bar.setStyleSheet(theme.stylesheet_for("topbar"))

        layout = QHBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.btn_menu = QPushButton(" MENU")
        self.btn_menu.setFixedSize(80, TOPBAR_HEIGHT - 6)
        self.btn_menu.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_menu.clicked.connect(self._toggle_side_menu)
        layout.addWidget(self.btn_menu)

        divider = QLabel("|")
        divider.setStyleSheet(f"color: {theme.text.primary}; background: transparent;")
        layout.addWidget(divider)

        logo_path = resource_path("assets/icons/icon_logo.png")
        logo_label = QLabel()
        if os.path.exists(logo_path):
            pixmap = QPixmap(logo_path).scaled(
                20, 20, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            logo_label.setPixmap(pixmap)
        layout.addWidget(logo_label)

        title_label = QLabel(" GinkgoApp Beta 0.1.48")
        title_label.setFont(qfont("Bold", 8))
        layout.addWidget(title_label)

        layout.addStretch(1)

        return bar

    # ------------------------------------------------------------------
    def _toggle_side_menu(self):
        if self.side_menu.isVisible():
            self.side_menu.hide()
        else:
            self.side_menu.popup_at(MENU_MARGIN_LEFT, MENU_MARGIN_TOP)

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

    # ------------------------------------------------------------------
    def eventFilter(self, obj, event):
        """Tutup popup kalau user klik di luar popup dan di luar tombol MENU."""
        if event.type() == QEvent.Type.MouseButtonPress and self.side_menu is not None and self.side_menu.isVisible():
            gp = event.globalPosition().toPoint()
            in_menu = self.side_menu.rect().contains(self.side_menu.mapFromGlobal(gp))
            in_menu_button = self.btn_menu.rect().contains(self.btn_menu.mapFromGlobal(gp))
            if not in_menu and not in_menu_button:
                self.side_menu.hide()
        return super().eventFilter(obj, event)

    def _on_security_peer_changed(self, peer_id: str):
        """Halaman Security mengubah status peer (blokir / buka blokir / percayai kunci atau IP):
        segarkan daftar kontak dan header chat yang sedang terbuka."""
        self.chat_app._refresh_peer_list(immediate=True)
        self.chat_app._update_private_header_status(peer_id)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.side_menu is not None and self.side_menu.isVisible():
            self.side_menu.resize(SIDEMENU_WIDTH, self.height() - TOPBAR_HEIGHT)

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
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def show_chat_page(self):
        """Dipakai klik toast: tampilkan jendela (dari tray / minimize / di belakang aplikasi lain) dan pindah ke
        halaman chat, apa pun halaman yang sedang terbuka (mis. Settings)."""
        self._show_from_tray()
        self.stack.setCurrentWidget(self.chat_app)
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

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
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
