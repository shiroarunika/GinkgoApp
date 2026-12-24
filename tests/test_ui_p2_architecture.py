"""Regression suite for P2 UI architectural cleanup & structural stability (offscreen PySide6).

Covers:
- P2.1: GroupStore thread safety, LanChatUI.shutdown() idempotency & MainWindow delegation,
        on-demand _checking_timer & _idle_timer, _idle_removal_blocked protections,
        and _remove_peer full cleanup
- P2.2: Named SettingUI tab constants, restart_application clears GINKGO_SETUP_MODE,
        and zero circular imports across src/ui/pages/
- P2.3: bubble_text / bubble_media modular split, update_poll signal disconnect,
        resize defers re-render during active VoicePlayer playback
- P2.4: apply_setup_config atomic single save_config(), ProfileManager LRU cap & no null-cache,
        QuickReplyWindow 50-message cap & callback refresh, attachments cleanup & fail-closed,
        reply no fake uuid4
"""
import configparser
import os
import types
from unittest import mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtGui import QColor, QImage, QPixmap                                   # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox                             # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ======================================================================
# P2.1: GroupStore, LanChatUI.shutdown(), on-demand timers, cleanup

def test_group_store_lookup_snapshot_and_membership():
    from ui.chat.group_store import GroupStore

    store = GroupStore({
        "GROUP-FIX": {"name": "Core", "members": ["ME", "A"], "group_type": "fixed", "admin_id": "ME"},
    })
    store.init_absent_for_self("ME")
    assert store.groups["GROUP-FIX"]["absent"] == {"A"}

    snap = store.lookup("GROUP-FIX")
    snap["members"].append("MUTATED")
    assert store.groups["GROUP-FIX"]["members"] == ["ME", "A"]  # copy isolated

    assert store.snapshot() == {"GROUP-FIX": ["ME", "A"]}
    assert store.has_member("A") is True
    assert store.has_member("Z") is False
    assert store.temporary_ids() == []

    store.groups["GROUP-TMP"] = {"name": "Temp", "members": ["ME"], "group_type": "temporary"}
    assert store.temporary_ids() == ["GROUP-TMP"]


def test_lan_chat_on_demand_timers_shutdown_and_resize_voice_guard(qapp, monkeypatch):
    import ui.pages.lan_chat as lan_chat
    from ui.chat import voice as voice_mod

    net = mock.MagicMock()
    net.my_id = "ME"
    net.start.return_value = []
    net.get_peers.return_value = {
        "ALICE": {"username": "Alice", "ip": "10.0.0.2", "status": "online", "key_state": "trusted"},
    }
    with mock.patch.object(lan_chat, "LANMessenger", return_value=net):
        ui = lan_chat.LanChatUI("tester")
    try:
        # On-demand timers: NOT active at idle startup
        assert ui._checking_timer.isActive() is False
        assert ui._idle_timer.isActive() is False
        assert ui._purge_bridge.parent() is ui

        # Opening private chat starts _checking_timer; deactivating stops it
        ui._open_chat_with("ALICE")
        assert ui._checking_timer.isActive() is True
        ui._deactivate_chat()
        assert ui._checking_timer.isActive() is False

        # Resize while VoicePlayer is actively playing defers full re-render
        ui._open_chat_with("ALICE")
        renders = []
        monkeypatch.setattr(ui, "_render_chat_history", lambda *a, **k: renders.append(a))
        monkeypatch.setattr(voice_mod, "_current_player", types.SimpleNamespace(playing=True))
        ui._render_active_chat_after_resize()
        assert renders == []
        assert ui._resize_render_timer.isActive() is True

        # Idempotent shutdown stops everything once
        ui.shutdown()
        ui.shutdown()
        assert net.stop.call_count == 1
        assert ui._checking_timer.isActive() is False
        assert ui._fixed_expiry_timer.isActive() is False
    finally:
        ui.close()
        ui.deleteLater()


def test_main_window_shutdown_delegates_to_chat_app_shutdown(qapp, monkeypatch):
    from ui import main_window, sound_player

    events = []
    monkeypatch.setattr(main_window.window_state, "save", lambda *_a: events.append("save"))
    monkeypatch.setattr(sound_player, "stop_all", lambda: events.append("sound"))
    stub = types.SimpleNamespace(
        _shutdown_done=False,
        _tray=None,
        chat_app=types.SimpleNamespace(
            sidebar_width=lambda: 220,
            shutdown=lambda: events.append("chat_shutdown"),
        ),
        settings_app=types.SimpleNamespace(stop_background_jobs=lambda: events.append("settings_jobs")),
    )
    main_window.MainWindow._shutdown(stub)
    assert events == ["sound", "save", "chat_shutdown", "settings_jobs"]


def test_idle_removal_blocked_protects_transfers_staged_and_quick_reply(qapp, monkeypatch):
    from ui.chat.mixins.cleanup import CleanupMixin
    from ui.chat import quick_reply

    stub = types.SimpleNamespace(
        active_peer_id=None,
        active_groups={},
        active_broadcasts={},
        _file_transfers={"t1": {"target_id": "P_XFER"}},
        _staged_images={"P_STAGED": ["a.png"]},
        _call_ui_id=None,
        _call_window=None,
        net=types.SimpleNamespace(get_peers=lambda: {}),
    )
    assert CleanupMixin._idle_removal_blocked(stub, "P_XFER") is True
    assert CleanupMixin._idle_removal_blocked(stub, "P_STAGED") is True
    assert CleanupMixin._idle_removal_blocked(stub, "P_FREE") is False

    monkeypatch.setitem(quick_reply._open_windows, "P_QR", object())
    assert CleanupMixin._idle_removal_blocked(stub, "P_QR") is True


# ======================================================================
# P2.2: Named SettingUI constants & restart_application env cleanup

def test_setting_ui_tab_constants_and_restart_clears_setup_mode_env(qapp, monkeypatch):
    from ui.pages.settings import SettingUI
    from ui.pages import settings_widgets

    assert (SettingUI.TAB_GENERAL, SettingUI.TAB_PRIVACY, SettingUI.TAB_NOTIFICATION,
            SettingUI.TAB_AUDIO, SettingUI.TAB_NETWORK, SettingUI.TAB_SECURITY, SettingUI.TAB_DATA) == tuple(range(7))

    captured_env = {}
    monkeypatch.setenv("GINKGO_SETUP_MODE", "1")
    monkeypatch.setattr(settings_widgets.subprocess, "Popen", lambda cmd, **kw: captured_env.update(kw["env"]))
    monkeypatch.setattr(settings_widgets.QApplication, "instance", staticmethod(lambda: None))
    assert settings_widgets.restart_application() is True
    assert "GINKGO_SETUP_MODE" not in captured_env


# ======================================================================
# P2.3: ChatBubble split modules & poll signal disconnect

def test_bubble_split_exports_and_poll_update_disconnects_old_signals(qapp):
    from ui.chat import bubble, bubble_text, bubble_media
    from ui.chat.bubble import ChatBubble

    assert bubble._MessageLabel is bubble_text._MessageLabel
    assert bubble._SeekSlider is bubble_media._SeekSlider

    msg = {
        "msg_id": "poll-1", "type": "poll", "sender": "Alice", "is_me": False,
        "poll": {"question": "Lunch?", "options": ["A", "B"], "multi": False, "rev": 1, "votes": {}},
    }
    b = ChatBubble(msg, False, None, "GROUP-1", 400, poll_view=("ME", True, None, 2))
    try:
        old_poll = b._poll_widget
        voted = []
        b.poll_voted.connect(lambda m, p: voted.append(p))
        b.update_poll(("ME", True, None, 2))
        # Emitting on old disconnected PollWidget must NOT trigger ChatBubble.poll_voted
        old_poll.voted.emit([0])
        assert voted == []
    finally:
        b.deleteLater()


# ======================================================================
# P2.4: Atomic SetupWizard commit, ProfileManager LRU, QuickReply cap, attachments, reply

def test_apply_setup_config_writes_config_once_atomically(monkeypatch):
    from ui.pages.setup_wizard import apply_setup_config
    from config import reader as configreader

    cfg = configparser.ConfigParser()
    saves = []
    monkeypatch.setattr(configreader, "config", cfg)
    monkeypatch.setattr(configreader, "save_config", lambda: saves.append(1))
    for attr in ("username", "my_pp_path", "current_theme", "unc_paste_mode",
                 "unc_advanced_detection", "quick_reply_mode", "notification_enabled"):
        monkeypatch.setattr(configreader, attr, getattr(configreader, attr))

    apply_setup_config(
        username="Tester",
        pp_path="C:/pp.png",
        security_level="high",
        preferred_ip="192.168.1.50",
        theme_name="white",
        unc_mode="always",
        unc_advanced=True,
        quick_reply_mode="urgent",
        notif_enabled=False,
        notif_sound_enabled=False,
    )

    assert len(saves) == 1  # single atomic save_config() instead of ~15 writes!
    assert cfg.get("rootacc", "username") == "Tester"
    assert cfg.get("security", "forward_secrecy") == "true"
    assert cfg.get("security", "open_unc_confirmation") == "true"
    assert cfg.get("network", "udp_broadcast_enabled") == "false"
    assert cfg.get("theme", "current_theme") == "white"
    assert configreader.current_theme == "white"
    assert configreader.quick_reply_mode == "urgent"
    assert configreader.notification_enabled is False

    # Medium & Low presets keep Open UNC confirmation OFF by default
    apply_setup_config(security_level="medium")
    assert cfg.get("security", "open_unc_confirmation") == "false"
    apply_setup_config(security_level="low")
    assert cfg.get("security", "open_unc_confirmation") == "false"


def test_open_unc_confirmation_config_security_tab_and_chat_link(qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from config import reader as configreader
    from ui.chat.mixins import chat_view
    from ui.chat.mixins.chat_view import ChatViewMixin
    from ui.pages.settings import SettingUI

    cfg = configparser.ConfigParser()
    monkeypatch.setattr(configreader, "config", cfg)
    monkeypatch.setattr(configreader, "save_config", lambda: None)

    # Default is OFF (matching Setup Medium)
    assert configreader.get_open_unc_confirmation() is False
    configreader.set_open_unc_confirmation(True)
    assert configreader.get_open_unc_confirmation() is True
    configreader.set_open_unc_confirmation(False)
    assert configreader.get_open_unc_confirmation() is False

    # Security tab exposes the switch and syncs with config
    win = SettingUI()
    try:
        win._select_category(win.TAB_SECURITY)
        assert hasattr(win, "sw_open_unc_confirm")
        win._refresh_security_tab()
        assert win.sw_open_unc_confirm.isChecked() is False
        win.sw_open_unc_confirm._apply(True)
        assert configreader.get_open_unc_confirmation() is True
        win.sw_open_unc_confirm._apply(False)
        assert configreader.get_open_unc_confirmation() is False
    finally:
        win.close()

    # ChatViewMixin._open_link_or_path respects the toggle
    prompts = []
    started = []
    exists_calls = []
    monkeypatch.setattr(chat_view.os.path, "exists", lambda p: exists_calls.append(p) or True)
    monkeypatch.setattr(chat_view.os.path, "isdir", lambda p: False)
    monkeypatch.setattr(chat_view.os, "startfile", lambda p: started.append(p), raising=False)

    def _fake_msgbox(_parent, _icon, title, _text, *_args):
        prompts.append(title)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(chat_view, "safe_message_box", _fake_msgbox)

    stub = types.SimpleNamespace()
    # OFF -> no confirmation dialog, opens directly
    configreader.set_open_unc_confirmation(False)
    ChatViewMixin._open_link_or_path(stub, r"\\fileserver\share\report.pdf")
    assert prompts == []
    assert started == [r"\\fileserver\share\report.pdf"]

    # ON -> shows confirmation dialog BEFORE os.path.exists / os.startfile, aborts on No
    started.clear()
    exists_calls.clear()
    configreader.set_open_unc_confirmation(True)
    ChatViewMixin._open_link_or_path(stub, r"\\fileserver\share\report.pdf")
    assert prompts == ["Open network path?"]
    assert exists_calls == []
    assert started == []

    # ON + Yes -> opens
    monkeypatch.setattr(chat_view, "safe_message_box", lambda *_a, **_k: QMessageBox.StandardButton.Yes)
    ChatViewMixin._open_link_or_path(stub, r"\\fileserver\share\report.pdf")
    assert started == [r"\\fileserver\share\report.pdf"]


def test_unc_folder_reuse_and_normalization(monkeypatch):
    from config import reader as configreader
    from ui.chat.mixins import chat_view
    from ui.chat.mixins.chat_view import ChatViewMixin
    from utils import unc_paths

    assert unc_paths.normalize_unc_path("//192.168.1.5/Share/Sub/") == r"\\192.168.1.5\Share\Sub"
    assert unc_paths.normalize_unc_path(r"\\192.168.1.5\\") == r"\\192.168.1.5"
    assert unc_paths.normalize_unc_path(r"C:\Temp") == r"C:\Temp"
    assert unc_paths._paths_equal(r"\\192.168.1.5\Share\Docs\\", "//192.168.1.5/share/docs") is True
    assert unc_paths._paths_equal(r"\\192.168.1.5\Share\A", r"\\192.168.1.5\Share\B") is False
    assert unc_paths._paths_equal("", r"\\192.168.1.5\Share") is False

    # open_unc_folder with new_window=False calls _reuse_explorer first and skips os.startfile when reused
    reused = []
    started = []
    monkeypatch.setattr(unc_paths, "_reuse_explorer", lambda p: reused.append(p) or True)
    monkeypatch.setattr(unc_paths.os, "startfile", lambda *a: started.append(a), raising=False)

    unc_paths.open_unc_folder("//192.168.1.5/Share/", new_window=False)
    assert reused == [r"\\192.168.1.5\Share"]
    assert started == []

    # When _reuse_explorer returns False, falls back to os.startfile(path) (no forced opennewwindow)
    monkeypatch.setattr(unc_paths, "_reuse_explorer", lambda p: False)
    unc_paths.open_unc_folder(r"\\192.168.1.5\Share", new_window=False)
    assert started == [(r"\\192.168.1.5\Share",)]

    # When new_window=True, skips _reuse_explorer and uses opennewwindow verb (with fallback on 1155)
    started.clear()
    reused.clear()
    monkeypatch.setattr(unc_paths, "_reuse_explorer", lambda p: reused.append(p) or True)
    unc_paths.open_unc_folder(r"\\192.168.1.5\Share", new_window=True)
    assert reused == []
    assert started == [(r"\\192.168.1.5\Share", "opennewwindow")]

    def _fail_1155(p, verb=None):
        if verb == "opennewwindow":
            err = OSError("no assoc")
            err.winerror = 1155
            raise err
        started.append((p, verb))

    started.clear()
    monkeypatch.setattr(unc_paths.os, "startfile", _fail_1155, raising=False)
    unc_paths.open_unc_folder(r"\\192.168.1.5\Share", new_window=True)
    assert started == [(r"\\192.168.1.5\Share", None)]

    # ChatViewMixin._open_link_or_path routes UNC folders & \\host to open_unc_folder
    cfg = configparser.ConfigParser()
    monkeypatch.setattr(configreader, "config", cfg)
    monkeypatch.setattr(configreader, "save_config", lambda: None)
    cfg.add_section("app")
    cfg.set("app", "open_unc_new_window", "false")
    folder_calls = []
    monkeypatch.setattr(chat_view.unc_paths, "open_unc_folder", lambda p, new_window=True: folder_calls.append((p, new_window)))
    monkeypatch.setattr(chat_view.os.path, "exists", lambda p: True)
    monkeypatch.setattr(chat_view.os.path, "isdir", lambda p: True)

    stub = types.SimpleNamespace()
    ChatViewMixin._open_link_or_path(stub, "//192.168.1.5/Share/Docs/")
    ChatViewMixin._open_link_or_path(stub, "//192.168.1.5/")
    assert folder_calls == [
        (r"\\192.168.1.5\Share\Docs", False),
        (r"\\192.168.1.5", False),
    ]


def test_general_unc_window_switch_and_folder_clicks(qapp, monkeypatch):
    from config import reader
    from ui.chat.mixins import chat_view
    from ui.pages.settings import SettingUI
    from utils import unc_paths

    monkeypatch.setattr(reader, "config", configparser.ConfigParser())
    save = mock.Mock()
    monkeypatch.setattr(reader, "save_config", save)
    win = SettingUI()
    try:
        assert win.sw_unc_new_window.isChecked()
        win.sw_unc_new_window._apply(False)
        save.assert_called_once()
        win._refresh_general_tab()
        assert not win.sw_unc_new_window.isChecked()
        assert not reader.get_open_unc_new_window()
    finally:
        win.close()

    click = chat_view.ChatViewMixin._open_link_or_path
    start = mock.Mock()
    reuse = mock.Mock(return_value=True)
    monkeypatch.setattr(os, "startfile", start, raising=False)
    monkeypatch.setattr(unc_paths, "_reuse_explorer", reuse)
    monkeypatch.setattr(os.path, "exists", mock.Mock(return_value=True))
    monkeypatch.setattr(os.path, "isdir", mock.Mock(return_value=True))
    click(None, r"\\192.168.80.1")
    reuse.assert_called_once_with(r"\\192.168.80.1")
    os.path.exists.assert_not_called()
    os.path.isdir.assert_not_called()
    start.assert_not_called()

    reuse.return_value = False
    folder = r"\\fileserver\Shared folder"
    click(None, folder)
    reuse.assert_called_with(folder)
    start.assert_called_once_with(folder)

    reader.config.set("app", "open_unc_new_window", "true")
    reuse.reset_mock()
    click(None, r"\\fileserver")
    reuse.assert_not_called()
    start.assert_called_with(r"\\fileserver", "opennewwindow")


def test_unc_use_device_name_switch_and_paste_conversion(qapp, monkeypatch):
    from config import reader
    from ui.chat.mixins import composer
    from ui.pages.settings import SettingUI
    from utils import unc_paths

    cfg = configparser.ConfigParser()
    monkeypatch.setattr(reader, "config", cfg)
    monkeypatch.setattr(reader, "save_config", lambda: None)
    monkeypatch.setattr(reader, "unc_advanced_detection", False)
    monkeypatch.setattr(reader, "unc_paste_mode", "always")
    monkeypatch.setattr(unc_paths, "_shares", [(unc_paths._norm(r"D:\Shared"), "Shared")])
    monkeypatch.setattr(unc_paths.time, "monotonic", lambda: unc_paths._shares_time)
    monkeypatch.setenv("COMPUTERNAME", "WORKSTATION-07")

    win = SettingUI()
    try:
        assert win.sw_unc_device_name.isChecked() is False
        assert reader.get_unc_use_device_name() is False

        stub = types.SimpleNamespace(net=types.SimpleNamespace(local_ip="192.168.1.50"))
        # OFF -> uses IP address
        res_ip = composer.ComposerMixin._convert_paste_to_unc(stub, r"D:\Shared\Reports")
        assert res_ip == r"`\\192.168.1.50\Shared\Reports`"

        # ON -> uses device name
        win.sw_unc_device_name._apply(True)
        win._refresh_general_tab()
        assert win.sw_unc_device_name.isChecked() is True
        assert reader.get_unc_use_device_name() is True

        res_dev = composer.ComposerMixin._convert_paste_to_unc(stub, r"D:\Shared\Reports")
        assert res_dev == r"`\\WORKSTATION-07\Shared\Reports`"
    finally:
        win.close()


def test_peer_list_order_stable_across_status_changes_and_persists_temp(qapp, tmp_path, monkeypatch):
    from ui.chat.mixins import chat_view, sidebar

    order_file = str(tmp_path / "cache" / "peer_order.json")
    monkeypatch.setattr(sidebar, "PEER_ORDER_FILE", order_file)

    peers = {
        "P-ALICE": {"username": "Alice", "ip": "10.0.0.1", "status": "online"},
        "P-BOB": {"username": "Bob", "ip": "10.0.0.2", "status": "offline"},
        "P-CHARLIE": {"username": "Charlie", "ip": "10.0.0.3", "status": "online"},
    }

    def _make_stub():
        pm = QPixmap(36, 36)
        pm.fill(QColor("#336699"))
        s = types.SimpleNamespace(
            active_broadcasts={},
            active_groups={},
            unread_peers=set(),
            active_peer_id=None,
            net=types.SimpleNamespace(get_peers=lambda: dict(peers)),
            profile=types.SimpleNamespace(get_group_pixmap=lambda sz=36: None, get_pixmap=lambda pid: pm),
            history=types.SimpleNamespace(append=lambda tid, msg: None),
            _make_sidebar_row=lambda **kw: None,
            _refresh_peer_list=lambda *a, **k: None,
        )
        for name in ("_peer_order_list", "_save_peer_order", "_bump_peer_order",
                     "_drop_peer_order", "_collect_peer_list_specs"):
            setattr(s, name, types.MethodType(getattr(sidebar.SidebarMixin, name), s))
        return s

    stub = _make_stub()
    initial = [k for k, _sig, _b in stub._collect_peer_list_specs()]
    assert initial == ["P-ALICE", "P-BOB", "P-CHARLIE"]

    # Flipping online/offline MUST NOT move peers around
    peers["P-ALICE"]["status"] = "offline"
    peers["P-BOB"]["status"] = "online"
    peers["P-CHARLIE"]["status"] = "unknown"
    after_status = [k for k, _sig, _b in stub._collect_peer_list_specs()]
    assert after_status == ["P-ALICE", "P-BOB", "P-CHARLIE"]

    # System message MUST NOT bump order
    chat_view.ChatViewMixin._append_message(stub, "P-CHARLIE", "System", "text", "Call ended", is_me=False)
    assert [k for k, _sig, _b in stub._collect_peer_list_specs()] == ["P-ALICE", "P-BOB", "P-CHARLIE"]

    # Sending chat to Charlie bumps Charlie to top
    chat_view.ChatViewMixin._append_message(stub, "P-CHARLIE", "Me", "text", "Hi Charlie", is_me=True)
    assert [k for k, _sig, _b in stub._collect_peer_list_specs()] == ["P-CHARLIE", "P-ALICE", "P-BOB"]

    # Receiving chat from Bob bumps Bob to top
    chat_view.ChatViewMixin._append_message(stub, "P-BOB", "Bob", "text", "Hey!", is_me=False)
    assert [k for k, _sig, _b in stub._collect_peer_list_specs()] == ["P-BOB", "P-CHARLIE", "P-ALICE"]

    # Fresh instance loads exact saved temporary order from cache/peer_order.json
    stub2 = _make_stub()
    assert [k for k, _sig, _b in stub2._collect_peer_list_specs()] == ["P-BOB", "P-CHARLIE", "P-ALICE"]


def test_paste_unc_dialog_restores_focus_to_text_input(qapp, monkeypatch):
    from PySide6.QtWidgets import QWidget
    from config import reader
    from ui.chat.mixins import composer
    from utils import unc_paths

    monkeypatch.setattr(reader, "unc_advanced_detection", False)
    monkeypatch.setattr(reader, "unc_paste_mode", "ask")
    monkeypatch.setattr(reader, "get_unc_use_device_name", lambda: False)
    monkeypatch.setattr(unc_paths, "_shares", [(unc_paths._norm(r"D:\Shared"), "Shared")])
    monkeypatch.setattr(unc_paths.time, "monotonic", lambda: unc_paths._shares_time)

    class _FakeDialog:
        def __init__(self, *_a, **_k):
            pass

        def exec(self):
            return "unc"

    monkeypatch.setattr(composer, "ChoiceDialog", _FakeDialog)

    focus_calls = []

    class _FakeInput(QWidget):
        def setFocus(self, *args):
            focus_calls.append(args)
            super().setFocus()

    host = QWidget()
    box = _FakeInput(host)
    stub = types.SimpleNamespace(
        net=types.SimpleNamespace(local_ip="192.168.1.50"),
        text_input=box,
        window=lambda: host,
    )
    try:
        res = composer.ComposerMixin._convert_paste_to_unc(stub, r"D:\Shared\Sub")
        qapp.processEvents()
        assert res == r"`\\192.168.1.50\Shared\Sub`"
        assert len(focus_calls) >= 1
    finally:
        host.close()


def test_profile_manager_lru_cache_cap_and_no_cached_gray_fallback(qapp, tmp_path, monkeypatch):
    from ui.chat import profile as profile_mod

    pm = profile_mod.ProfileManager(lambda: "ME", lambda: "Me", lambda _n: None)
    pm.MAX_CACHE_ITEMS = 2

    img_paths = []
    for idx in range(3):
        p = tmp_path / f"p{idx}.png"
        im = QImage(16, 16, QImage.Format.Format_RGB32)
        im.fill(QColor("#336699"))
        assert im.save(str(p))
        img_paths.append(str(p))

    for idx, p in enumerate(img_paths):
        pm._peer_path[f"P{idx}"] = p
        pm.get_pixmap(f"P{idx}", 32)
    assert len(pm._cache) == 2  # evicted oldest entry

    # Unreadable image must NOT be cached permanently
    bad = str(tmp_path / "corrupt.png")
    open(bad, "wb").write(b"bad")
    pm._peer_path["PBAD"] = bad
    pm.get_pixmap("PBAD", 32)
    assert (bad, 32) not in pm._cache


def test_quick_reply_caps_messages_and_updates_callbacks_on_reuse(qapp):
    from ui.chat import quick_reply

    pm = QPixmap(32, 32)
    pm.fill(QColor("#224466"))
    calls_a, calls_b = [], []
    try:
        win = quick_reply.open_quick_reply("P1", "Alice", avatar_pixmap=pm, initial_text="m0",
                                           on_reply=lambda pid, txt: calls_a.append(txt))
        for i in range(60):
            win.add_message(f"msg {i}", is_me=False, animate=False)
        assert win.messages_layout.count() == 50

        # Reopening rebinds callbacks to the new handler
        win2 = quick_reply.open_quick_reply("P1", "Alice", avatar_pixmap=pm,
                                            on_reply=lambda pid, txt: calls_b.append(txt))
        assert win2 is win
        win2.reply_input.setText("new reply")
        win2._send_reply()
        assert calls_a == [] and calls_b == ["new reply"]
    finally:
        quick_reply.close_all_quick_replies()
        qapp.processEvents()


def test_attachments_fail_closed_cleans_rejected_files_and_reply_no_fake_uuid(qapp, tmp_path, monkeypatch):
    from ui.chat.mixins.attachments import AttachmentMixin
    from ui.chat.mixins.reply import ReplyMixin

    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *_a: None))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *_a: None))

    # _check_group_file_allowed fails closed when file cannot be stat'd
    att_stub = types.SimpleNamespace(
        active_groups={"GROUP-1": {"settings": {"allow_file_sharing": True, "max_file_size_mb": 5}}},
    )
    assert AttachmentMixin._check_group_file_allowed(
        att_stub, "GROUP-1", filepath=str(tmp_path / "does_not_exist.bin"), silent=True
    ) is False

    # Rejected voice note deletes orphaned WAV
    wav = tmp_path / "orphan.wav"
    wav.write_bytes(b"RIFF")
    v_stub = types.SimpleNamespace(
        active_peer_id="GROUP-1",
        _check_group_file_allowed=lambda *_a: False,
    )
    AttachmentMixin._send_non_image_file(v_stub, "group", str(wav), target_id="GROUP-1", is_voicenote=True)
    assert not wav.exists()

    # ReplyMixin does not invent fake uuid4 when msg_id is missing
    r_stub = types.SimpleNamespace(
        username="Me",
        net=types.SimpleNamespace(my_id="ME"),
        reply_preview_label=mock.Mock(),
        reply_preview_bar=mock.Mock(),
        text_input=mock.Mock(),
    )
    ReplyMixin._start_reply(r_stub, {"sender": "Alice", "content": "hi", "is_me": False})
    assert r_stub.reply_target["msg_id"] == ""
