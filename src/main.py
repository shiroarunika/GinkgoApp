import os
import sys
import traceback

_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from data.handled_log import log_handled as _log_handled

if len(sys.argv) > 1 and sys.argv[1] == "--verify-update":
    from core.release_trust import verify_update
    from PySide6.QtWidgets import QApplication, QMessageBox
    _app = QApplication(sys.argv)
    try:
        _fingerprint = verify_update(sys.argv[2])
    except Exception as exc:
        QMessageBox.critical(None, "Update not verified", str(exc))
        sys.exit(1)
    QMessageBox.information(None, "Verified update", f"Ed25519 release key SHA-256:\n{_fingerprint}")
    sys.exit(0)

if len(sys.argv) > 1 and sys.argv[1] == "--copy-explorer-link":
    from core import explorer_menu
    sys.exit(explorer_menu.run_cli(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "--clear-firewall":
    from core import firewall
    sys.exit(firewall.run_elevated_firewall_fix(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "--net-profile-action":
    from core import network_profiles
    sys.exit(network_profiles.run_elevated_cli(sys.argv[2:]))

try:
    _release_install = False
    if os.name == "nt" and ("__compiled__" in globals() or getattr(sys, "frozen", False)):
        from pathlib import Path
        from core.release_trust import check_startup
        _release_install = check_startup(Path(sys.executable).parent)
    if _release_install:
        from data import _history_native
        if not getattr(_history_native, "BOUND_BUILD", False):
            raise RuntimeError("Missing release vault module.")
    from core import process_hardening as _process_hardening
    _process_hardening.harden_current_process()
    from data import userdata as _profile
    from core import single_instance
    if not single_instance.acquire():
        from PySide6.QtWidgets import QApplication, QMessageBox
        _app = QApplication.instance() or QApplication(sys.argv)
        QMessageBox.information(None, "Ginkgo App", "Ginkgo App is already running. Check the system tray.")
        sys.exit(0)
    from core import vault as _vault
    from core import vault_lock as _vault_lock
    if _vault_lock.is_vault_locked(_vault.VAULT_FILE):
        from PySide6.QtWidgets import QApplication
        from ui.components.lock_dialog import AppLockDialog
        _unlock_app = QApplication.instance() or QApplication(sys.argv)
        _dlg = AppLockDialog(reason="Unlock Ginkgo App", allow_cancel=True)
        if _dlg.exec() != _dlg.DialogCode.Accepted or _dlg.unlocked_blob is None:
            sys.exit(0)
        _vault.provide_unlocked_vault(_dlg.unlocked_blob, rewrap_passphrase=_dlg.passphrase)
        _dlg.passphrase = ""
        _dlg.unlocked_blob = None
        _vault.ensure_available()
    elif _profile.BOUND_BUILD or _vault._read_device_flag("advanced", "force_tpm", False):
        _vault.ensure_available()
except Exception as exc:
    from PySide6.QtWidgets import QApplication, QMessageBox
    _app = QApplication.instance() or QApplication(sys.argv)
    QMessageBox.critical(None, "GinkgoApp - Profile unavailable",
                         f"Profile startup stopped. No new identity was created.\n\n{exc}")
    sys.exit(1)

try:
    from core import crashlog as crashlog
    crashlog.install()
    crashlog.install_qt_logging()
except Exception as _log_exc:
    print(f"[WARN] Failure logging could not be installed: {type(_log_exc).__name__}: {_log_exc}")
    crashlog = None

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMessageBox, QVBoxLayout, QWidget,
)

try:
    from data import data_transfer as data_transfer
    data_transfer.apply_pending_import_early()
except Exception as _exc: 
    try:
        from data import userdata as _userdata
        _userdata.log_exception("Applying the pending data import failed", _exc)
    except Exception:
        _log_handled("[MAIN] startup | Could not log import failure", console_only=True)

try:
    from data import userdata as _ud_setup_check
    _secrets_dat = os.path.join(_ud_setup_check.DATA_DIR, "secrets.dat")
    if not os.path.exists(_secrets_dat):
        os.environ["GINKGO_SETUP_MODE"] = "1"
    else:
        os.environ.pop("GINKGO_SETUP_MODE", None)
except Exception:
    _log_handled("[MAIN] startup | Setup mode check failed")

try:
    from config import reader as configreader
    from data import userdata as userdata
    from appearance import theme, qfont, load_app_fonts, resource_path
except Exception as _exc:
    try:
        from data import userdata as _ud
        _ud.log_exception("Startup failed while loading config/data/theme", _exc)
    except Exception:
        _log_handled("[MAIN] startup | Could not log startup failure", console_only=True)
    _app = QApplication(sys.argv)
    _box = QMessageBox()
    _box.setIcon(QMessageBox.Icon.Critical)
    _box.setWindowTitle("Ginkgo App - Startup Failed")
    _box.setText("The application settings or data could not be loaded.")
    _box.setInformativeText(f"{type(_exc).__name__}: {_exc}")
    _box.setDetailedText(traceback.format_exc())
    _box.exec()
    sys.exit(1)

STEPS = [
    "Loading fonts...",
    "Loading application components...",
    "Loading history and data...",
    "Building interface...",
    "Starting network...",
    "Opening window...",
]

_STAGE_INDEX = {
    "data": 2,
    "ui": 3,
    "network": 4,
}


class SplashWindow(QWidget):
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
        self.title_label.setFont(qfont("SemiBold", 18))
        self.status_label.setFont(qfont("Regular", 9))

    def set_step(self, index: int, text: str = None):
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
    widget.repaint()
    app.processEvents()

def main() -> int:
    zoom = configreader.get_zoom_level()
    configreader.applied_zoom_level = zoom
    if zoom != 100:
        os.environ["QT_SCALE_FACTOR"] = f"{zoom / 100.0:g}"
        if QApplication.instance() is None:
            QApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
            )
    else:
        os.environ.pop("QT_SCALE_FACTOR", None)

    app = QApplication.instance() or QApplication(sys.argv)

    if crashlog is not None:
        crashlog.mark_session_start()

    splash = SplashWindow()
    splash.center_on_screen(app)
    splash.show()
    _paint_now(app, splash)

    stage = STEPS[0]

    def _advance(index: int, text: str = None):
        nonlocal stage
        stage = text or STEPS[index]
        splash.set_step(index, text)
        _paint_now(app, splash)

    def _on_stage(key: str, text: str = None):
        idx = _STAGE_INDEX.get(key)
        if idx is not None:
            _advance(idx, text)

    try:
        userdata.log("Startup: loading fonts", "INFO")
        load_app_fonts(app)
        splash.apply_fonts()

        _advance(1)
        try:
            from core import explorer_menu
            explorer_menu.repair()
        except Exception as exc:
            userdata.log_exception("Repairing the Explorer menu entries failed", exc)

        userdata.log("Startup: importing application components", "INFO")
        from ui.main_window import MainWindow

        is_setup = os.environ.get("GINKGO_SETUP_MODE") == "1"
        userdata.log("Startup: opening first-run setup" if is_setup
                     else "Startup: loading data and building the main window", "INFO")
        window = MainWindow(setup_mode=is_setup, on_stage=_on_stage, defer_network=True)

        if not is_setup:
            _advance(4)
            userdata.log("Startup: starting network services", "INFO")
            window.start_network()

        _advance(5)
        window.show()
        window.raise_()
        window.activateWindow()
        app.processEvents()
        userdata.log("Startup finished: main window is visible", "INFO")
    except Exception as exc:
        splash.close()
        _show_startup_error(stage.rstrip("."), exc)
        if crashlog is not None:
            crashlog.mark_clean_exit(1)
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
