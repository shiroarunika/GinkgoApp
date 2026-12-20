import os
import sys
import traceback

_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

# Dipanggil menu klik kanan File Explorer ("Copy folder link"): proses sesaat yang hanya menyalin link ke
# clipboard lalu keluar. Harus paling awal, sebelum crashlog dan Qt diimpor, supaya cepat dan tidak
# membuka jendela. Flag yang sama dengan core.explorer_menu.CLI_FLAG (dijaga oleh tests/test_explorer_menu.py).
if len(sys.argv) > 1 and sys.argv[1] == "--copy-explorer-link":
    from core import explorer_menu
    sys.exit(explorer_menu.run_cli(sys.argv[2:]))

# Failure logging comes first, so even an error while importing the rest ends up in logs/ginkgo.log.
try:
    from core import crashlog as crashlog
    crashlog.install()
    crashlog.install_qt_logging()
except Exception as _log_exc:   # noqa: BLE001 - logging problems must never stop the app
    print(f"[WARN] Failure logging could not be installed: {type(_log_exc).__name__}: {_log_exc}")
    crashlog = None

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMessageBox, QVBoxLayout, QWidget,
)

# Impor data yang menunggu (menu Import / Export) harus diterapkan SEBELUM configreader membaca
# config.conf, dan hanya bila tidak ada instance lain yang berjalan (lihat data_transfer.py).
try:
    from data import data_transfer as data_transfer
    data_transfer.apply_pending_import_early()
except Exception as _exc:   # noqa: BLE001 - ini tidak boleh menghalangi aplikasi terbuka
    try:
        from data import userdata as _userdata
        _userdata.log_exception("Applying the pending data import failed", _exc)
    except Exception:
        pass

# Deteksi instalasi baru (belum ada secrets.dat maupun secrets.conf lama) SEBELUM
# config.reader diimpor, supaya secrets.dat tidak langsung dibuat sebelum Setup Wizard selesai.
try:
    from data import userdata as _ud_setup_check
    _secrets_dat = os.path.join(_ud_setup_check.DATA_DIR, "secrets.dat")
    _legacy_sec = _ud_setup_check.SECRETS_FILE
    if (not os.path.exists(_secrets_dat)
            and not os.path.exists(_legacy_sec)
            and not os.path.exists(_legacy_sec + ".bak")):
        os.environ["GINKGO_SETUP_MODE"] = "1"
    else:
        os.environ.pop("GINKGO_SETUP_MODE", None)
except Exception:
    pass

# Dua modul ini ringan (hanya baca config dan definisi tema), jadi aman
# diimpor di awal supaya splash bisa memakai warna dan font aplikasi.
try:
    from config import reader as configreader  # noqa: F401  (dipakai oleh theme_qt)
    from core import single_instance as single_instance
    from data import userdata as userdata
    from appearance import theme, qfont, load_app_fonts, resource_path
except Exception as _exc:   # config/data could not be loaded: show the cause, do not die silently
    try:
        from data import userdata as _ud
        _ud.log_exception("Startup failed while loading config/data/theme", _exc)
    except Exception:
        pass
    _app = QApplication(sys.argv)
    _box = QMessageBox()
    _box.setIcon(QMessageBox.Icon.Critical)
    _box.setWindowTitle("Ginkgo App - Startup Failed")
    _box.setText("The application settings or data could not be loaded.")
    _box.setInformativeText(f"{type(_exc).__name__}: {_exc}")
    _box.setDetailedText(traceback.format_exc())
    _box.exec()
    sys.exit(1)


# Urutan tahap yang ditampilkan di splash (jumlah titik progres = jumlah tahap)
STEPS = [
    "Loading fonts...",
    "Loading application components...",
    "Preparing network and interface...",
    "Opening window...",
    "Showing window...",
]


class SplashWindow(QWidget):
    """Splash kecil di tengah layar: logo, nama aplikasi, status, dan progres."""

    WIDTH = 320
    HEIGHT = 260

    def __init__(self):
        super().__init__(
            None,
            Qt.WindowType.SplashScreen | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(self.WIDTH, self.HEIGHT)

        self._done_color = theme.status.delivered
        self._active_color = theme.text.secondary
        self._pending_color = theme.border.default

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        card = QFrame()
        card.setObjectName("splashCard")
        card.setStyleSheet(f"""
            QFrame#splashCard {{
                background-color: {theme.window.background};
                border: 1px solid {theme.border.default};
                border-radius: 12px;
            }}
        """)
        outer.addWidget(card)

        layout = QVBoxLayout(card)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(14)

        self.logo_label = QLabel()
        self.logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.logo_label.setStyleSheet("background: transparent; border: none;")
        logo_path = resource_path("assets/icons/icon_logo.png")
        if os.path.exists(logo_path):
            pixmap = QPixmap(logo_path).scaled(
                88, 88, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            self.logo_label.setPixmap(pixmap)
        else:
            self.logo_label.hide()
        layout.addWidget(self.logo_label)

        self.title_label = QLabel("Ginkgo App")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setStyleSheet(
            f"color: {theme.text.primary}; background: transparent; border: none;"
        )
        layout.addWidget(self.title_label)

        self.status_label = QLabel(STEPS[0])
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setStyleSheet(
            f"color: {theme.text.secondary}; background: transparent; border: none;"
        )
        layout.addWidget(self.status_label)

        bars_row = QHBoxLayout()
        bars_row.setSpacing(6)
        bars_row.addStretch(1)
        self.bars = []
        for _ in STEPS:
            bar = QLabel()
            bar.setFixedSize(30, 4)
            self.bars.append(bar)
            bars_row.addWidget(bar)
        bars_row.addStretch(1)
        layout.addLayout(bars_row)

        self.apply_fonts()
        self.set_step(0)

    def apply_fonts(self):
        """Dipanggil ulang setelah font aplikasi selesai dimuat. Sebelum itu
        splash memakai font sistem, supaya bisa tampil tanpa menunggu font."""
        self.title_label.setFont(qfont("SemiBold", 18))
        self.status_label.setFont(qfont("Regular", 9))

    def set_step(self, index: int, text: str = None):
        """Tahap sebelum `index` ditandai selesai, `index` sedang berjalan."""
        self.status_label.setText(text or STEPS[index])
        for i, bar in enumerate(self.bars):
            if i < index:
                color = self._done_color
            elif i == index:
                color = self._active_color
            else:
                color = self._pending_color
            bar.setStyleSheet(
                f"background-color: {color}; border-radius: 2px; border: none;"
            )

    def center_on_screen(self, app: QApplication):
        screen = app.primaryScreen().availableGeometry()
        self.move(screen.center() - self.rect().center())


def _show_startup_error(stage: str, exc: Exception):
    userdata.log_exception(f"Startup failed at stage: {stage}", exc)
    box = QMessageBox()
    box.setIcon(QMessageBox.Icon.Critical)
    box.setWindowTitle("Ginkgo App - Startup Failed")
    box.setText(f"The application failed to start at stage: {stage}")
    box.setInformativeText(f"{type(exc).__name__}: {exc}")
    box.setDetailedText(traceback.format_exc())
    box.exec()


def _show_data_notices(parent):
    """Beri tahu user tentang data lokal yang rusak/dipulihkan selama start (mis. histori
    tidak terbaca, identitas dibuat ulang). Teks polos."""
    notices = userdata.pop_notices()
    if not notices:
        return
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Ginkgo App - Local Data")
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText("\n\n".join(notices))
    box.setInformativeText(f"Data folder: {userdata.DATA_DIR}")
    box.exec()


def _paint_now(app: QApplication, widget: QWidget):
    """Pastikan widget benar-benar tergambar di layar sebelum pekerjaan
    berat berikutnya memblokir thread GUI."""
    widget.repaint()
    app.processEvents()

def main() -> int:
    zoom = configreader.get_zoom_level()
    configreader.applied_zoom_level = zoom
    if zoom != 100:
        os.environ["QT_SCALE_FACTOR"] = f"{zoom / 100.0:g}"
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
    else:
        os.environ.pop("QT_SCALE_FACTOR", None)

    app = QApplication(sys.argv)

    if not single_instance.acquire():
        userdata.log("Another instance is already running; this one exits.", "INFO")
        QMessageBox.information(None, "Ginkgo App",
                                "Ginkgo App is already running. Look for it in the taskbar or the system tray.")
        return 0

    if crashlog is not None:
        crashlog.mark_session_start()      # session header + "previous session crashed" check

    try:                                   # menu Explorer yang pernah dinyalakan tetapi menunjuk ke lokasi lama
        from core import explorer_menu
        explorer_menu.repair()
    except Exception as exc:               # noqa: BLE001 - tidak boleh menghalangi aplikasi terbuka
        userdata.log_exception("Repairing the Explorer menu entries failed", exc)

    # Stage 0: show the splash first, then load fonts.
    splash = SplashWindow()
    splash.center_on_screen(app)
    splash.show()
    _paint_now(app, splash)

    stage = STEPS[0]
    try:
        userdata.log("Startup: loading fonts", "INFO")
        load_app_fonts(app)
        splash.apply_fonts()

        # Tahap 1: impor modul besar (jaringan, enkripsi, UI chat, pengaturan).
        splash.set_step(1)
        _paint_now(app, splash)
        stage = STEPS[1]
        userdata.log("Startup: importing application components", "INFO")
        from ui.main_window import MainWindow

        # Tahap 2: bangun jendela utama. Di sini LANMessenger dijalankan
        # (termasuk listener Remote Desktop) dan UI dibuat, jadi ini bagian
        # paling berat. Thread GUI sibuk selama tahap ini, tetapi splash
        # tetap terlihat dengan keterangan yang jelas.
        splash.set_step(2)
        _paint_now(app, splash)
        stage = STEPS[2]
        is_setup = os.environ.get("GINKGO_SETUP_MODE") == "1"
        userdata.log("Startup: opening first-run setup" if is_setup
                     else "Startup: building the main window and starting the network", "INFO")
        window = MainWindow(setup_mode=is_setup)

        # Tahap 3: tampilkan jendela, lalu tutup splash.
        splash.set_step(3)
        _paint_now(app, splash)
        stage = STEPS[3]
        window.show()
        window.raise_()
        window.activateWindow()
        app.processEvents()  # give the main window a chance to paint
        userdata.log("Startup finished: main window is visible", "INFO")
    except Exception as exc:
        splash.close()
        _show_startup_error(stage.rstrip("."), exc)
        if crashlog is not None:
            crashlog.mark_clean_exit(1)    # a handled startup failure is not a crash; it is logged above
        return 1

    splash.close()
    splash.deleteLater()
    _show_data_notices(window)
    code = app.exec()
    if crashlog is not None:
        crashlog.mark_clean_exit(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
