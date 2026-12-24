"""Startup jendela utama + penyimpanan posisi jendela (core/window_state.py, ui/main_window.py).

Regresi bug "Startup Failed ... 'MainWindow' object has no attribute 'chat_app'": restore_geometry() dipanggil di awal
MainWindow.__init__ dan, bila window_state.json (di %TEMP%\\GinkgoApp) mencatat jendela dimaksimalkan, memanggil
setWindowState(). Qt langsung mengirim changeEvent(WindowStateChange) saat itu juga, padahal chat_app baru dibuat
beberapa baris kemudian, sehingga AttributeError menutupi penyebab sebenarnya dan aplikasi tidak mau start sampai
file di %TEMP% dihapus.

Membutuhkan PySide6; dijalankan tanpa layar (platform 'offscreen'), jadi aman di server/CI."""
import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt                                     # noqa: E402
from PySide6.QtGui import QGuiApplication                         # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton, QWidget  # noqa: E402

from core import window_state                                     # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    path = tmp_path / "GinkgoApp" / "window_state.json"
    monkeypatch.setattr(window_state, "STATE_FILE", str(path))
    return path


def _write_state(path, **fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields), encoding="utf-8")


def _visible_origin():
    rect = QGuiApplication.primaryScreen().availableGeometry()
    return rect.x() + 20, rect.y() + 20


# ---------------------------------------------------------------- load / save
def test_load_missing_corrupt_or_wrong_type_gives_empty_dict(state_file):
    assert window_state.load() == {}
    state_file.parent.mkdir(parents=True)
    for content in (b"", b"\x00\xff bukan json", b"[1, 2, 3]", b'"teks"', b"null", b"42"):
        state_file.write_bytes(content)
        assert window_state.load() == {}, content


def test_save_then_load_roundtrip(qapp, state_file):
    window = QWidget()
    window.setGeometry(*_visible_origin(), 640, 480)
    window_state.save(window, 275)
    data = window_state.load()
    assert (data["w"], data["h"]) == (640, 480) and data["maximized"] is False and data["sidebar"] == 275


def test_save_without_sidebar_width_stores_none(qapp, state_file):
    window_state.save(QWidget(), None)
    assert window_state.load()["sidebar"] is None


def test_save_failure_never_raises(qapp, tmp_path, monkeypatch):
    blocker = tmp_path / "bukan-folder"
    blocker.write_text("file biasa, bukan folder")
    monkeypatch.setattr(window_state, "STATE_FILE", str(blocker / "sub" / "window_state.json"))
    window_state.save(QWidget(), 100)                 # makedirs gagal: harus ditelan, bukan menjatuhkan aplikasi


# ---------------------------------------------------------------- restore_geometry
def test_restore_without_state_uses_defaults(qapp, state_file):
    window = QWidget()
    assert window_state.restore_geometry(window, 900, 700) == {}
    assert (window.width(), window.height()) == (900, 700)


def test_restore_applies_a_sane_saved_geometry(qapp, state_file):
    x, y = _visible_origin()
    _write_state(state_file, x=x, y=y, w=500, h=420, maximized=False, sidebar=300)
    window = QWidget()
    state = window_state.restore_geometry(window, 900, 700)
    assert state["sidebar"] == 300
    assert (window.width(), window.height()) == (500, 420)
    assert window.isMaximized() is False


@pytest.mark.parametrize("w, h", [(10, 10), (399, 600), (600, 299), (-5, 500), (None, 500), ("500", 500), (True, 500)])
def test_restore_ignores_absurd_sizes(qapp, state_file, w, h):
    _write_state(state_file, x=0, y=0, w=w, h=h)
    window = QWidget()
    window_state.restore_geometry(window, 900, 700)
    assert (window.width(), window.height()) == (900, 700)


def test_restore_ignores_position_on_a_vanished_monitor(qapp, state_file):
    _write_state(state_file, x=100000, y=100000, w=500, h=420)
    window = QWidget()
    window_state.restore_geometry(window, 900, 700)
    screen = QGuiApplication.screens()[0].availableGeometry()
    assert window.x() < 100000 and window.width() <= screen.width()


def test_restore_applies_maximized_flag(qapp, state_file):
    x, y = _visible_origin()
    _write_state(state_file, x=x, y=y, w=500, h=420, maximized=True)
    window = QWidget()
    window_state.restore_geometry(window, 900, 700)
    assert window.windowState() & Qt.WindowState.WindowMaximized


# ---------------------------------------------------------------- regresi startup MainWindow
class _Net:
    def __init__(self):
        self.paused = []
        self.group_paused = []
        self.restored = 0

    def set_presence_paused(self, value):
        self.paused.append(value)

    def set_group_check_paused(self, value):
        self.group_paused.append(value)

    def announce_on_restore(self):
        self.restored += 1

    def on_app_focused(self):
        pass


class _Page(QWidget):
    """Pengganti halaman UI berat (jaringan, riwayat, dll.): hanya yang dipakai MainWindow.__init__."""

    def __init__(self, *args, **kwargs):
        super().__init__()
        self.btn_back = QPushButton()
        self.net = _Net()

    def apply_sidebar_width(self, _width):
        pass

    def apply_retention(self, *_args):
        pass

    def sidebar_width(self):
        return 250


@pytest.fixture
def main_window_module(qapp, monkeypatch):
    from ui import main_window
    for name in ("LanChatUI", "SettingUI", "ThemeUI", "DiscoveryUI"):
        monkeypatch.setattr(main_window, name, _Page)
    return main_window


def _build(main_window_module):
    window = main_window_module.MainWindow()
    return window


def test_startup_with_saved_maximized_state_does_not_crash(main_window_module, state_file):
    """Inilah skenario bug: window_state.json berisi maximized=true."""
    x, y = _visible_origin()
    _write_state(state_file, x=x, y=y, w=800, h=600, maximized=True, sidebar=260)
    window = _build(main_window_module)
    try:
        assert window.windowState() & Qt.WindowState.WindowMaximized
        assert hasattr(window, "chat_app")
    finally:
        window.deleteLater()


@pytest.mark.parametrize("content", [None, b"", b"\x00\xff rusak", b"[1]", b'{"maximized": true}',
                                     b'{"w": 800, "h": 600, "maximized": "ya"}'])
def test_startup_survives_any_content_of_window_state_file(main_window_module, state_file, content):
    if content is not None:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_bytes(content)
    window = _build(main_window_module)
    window.deleteLater()


def test_minimising_after_startup_still_pauses_presence(main_window_module, state_file):
    """Perbaikan tidak boleh mematikan fungsi aslinya: minimize -> presence dijeda."""
    window = _build(main_window_module)
    try:
        net = window.chat_app.net
        window.setWindowState(Qt.WindowState.WindowMinimized)
        assert net.paused and net.paused[-1] is True
        window.setWindowState(Qt.WindowState.WindowNoState)
        assert net.paused[-1] is False
    finally:
        window.deleteLater()


def test_unfocused_app_pauses_group_checks_and_focus_resumes(main_window_module, state_file, qapp):
    window = _build(main_window_module)
    try:
        window.show()
        qapp.processEvents()
        net = window.chat_app.net
        window._on_app_state_changed(Qt.ApplicationState.ApplicationInactive)
        assert net.group_paused[-1] is True
        window._on_app_state_changed(Qt.ApplicationState.ApplicationActive)
        assert net.group_paused[-1] is False
    finally:
        window.deleteLater()


def test_restore_from_minimize_and_tray_triggers_announce_on_restore(main_window_module, state_file, qapp):
    window = _build(main_window_module)
    try:
        net = window.chat_app.net
        assert net.restored == 0

        # Maximize / unmaximize alone should NOT trigger restore broadcast
        window.setWindowState(Qt.WindowState.WindowMaximized)
        window.setWindowState(Qt.WindowState.WindowNoState)
        assert net.restored == 0

        # Minimize -> restore SHOULD trigger once
        window.setWindowState(Qt.WindowState.WindowMinimized)
        assert net.restored == 0
        window.setWindowState(Qt.WindowState.WindowNoState)
        assert net.restored == 1

        # Restore from hidden tray SHOULD trigger
        window.hide()
        window._show_from_tray()
        assert net.restored == 2
    finally:
        window.deleteLater()
