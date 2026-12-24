"""Regression suite for P0 UI stability fixes (offscreen PySide6).

Covers:
- P0.1: SetupWizard HTML escaping (import html) & NetworkTab error logging (import userdata)
- P0.2: MainWindow custom close button -> hide to tray, and isolated _shutdown()
- P0.3: HistoryManager.load() vs _writer_loop() race and write-failure backoff
- P0.4: Per-chat draft isolation & automatic voice note cancellation on chat switch/deactivate
- P0.5: active_groups RLock discipline preventing torn heartbeat reads
- P0.6: CallMixin deleted CallWindow guard, audio failure hangup order, permission queue,
        and CallAudio short-write / negative-queued protection
- P0.7: _OverlayDialog Enter-on-Cancel & null host, ChatBubble emoji cache / UTF-16 copy /
        context menu safety, ReactionMixin malformed packets & no broadcast disk DoS,
        and ScrollingMixin exception recovery
"""
import os
import threading
import time
import types
from unittest import mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, Qt, QTimer                                       # noqa: E402
from PySide6.QtGui import QFont, QKeyEvent                                          # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton, QWidget                    # noqa: E402

from networking.call_media import FRAME_BYTES                                       # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ======================================================================
# P0.1: Missing imports (NameError regressions)

def test_setup_wizard_enter_finish_page_escapes_html_without_name_error(qapp):
    from ui.pages.setup_wizard import SetupWizard

    shown_html = []
    switched = []
    stub = types.SimpleNamespace(
        PAGE_FINISH=6,
        _security_level="high",
        _selected_ip="192.168.1.10",
        rb_theme_white=types.SimpleNamespace(isChecked=lambda: False),
        edit_username=types.SimpleNamespace(text=lambda: "Alice <Admin> & Co"),
        combo_unc_mode=types.SimpleNamespace(currentText=lambda: "Prompt"),
        combo_qr_mode=types.SimpleNamespace(currentText=lambda: "Off"),
        sw_notif_enabled=types.SimpleNamespace(isChecked=lambda: True),
        lbl_summary=types.SimpleNamespace(setText=shown_html.append),
        _stack=types.SimpleNamespace(setCurrentIndex=switched.append),
    )

    SetupWizard._enter_finish_page(stub)

    assert switched == [6]
    assert len(shown_html) == 1
    assert "Alice &lt;Admin&gt; &amp; Co" in shown_html[0]
    assert "<Admin>" not in shown_html[0]


def test_network_tab_primary_ip_refresh_error_logs_without_name_error(qapp, monkeypatch):
    from ui.pages.settings_tabs import network_tab

    logged = []
    monkeypatch.setattr(network_tab.configreader, "set_preferred_ip", lambda _ip: None)
    monkeypatch.setattr(network_tab.userdata, "log_ignored", lambda tag, exc: logged.append((tag, str(exc))))

    class _BadNet:
        def refresh_network(self):
            raise RuntimeError("socket bind failed")

    refreshed = []
    stub = types.SimpleNamespace(
        combo_primary_ip=types.SimpleNamespace(currentData=lambda: "10.0.0.5"),
        _run_config_setter=lambda _sec, _key, fn: fn(),
        _refresh_primary_ip_combo=lambda: None,
        _net=lambda: _BadNet(),
        _refresh_network_info=lambda: refreshed.append(True),
    )

    network_tab.NetworkTabMixin._on_primary_ip_changed(stub, 0)

    assert refreshed == [True]
    assert logged == [("_on_primary_ip_changed.refresh_network", "socket bind failed")]


# ======================================================================
# P0.2: MainWindow custom close button -> tray & shutdown isolation

def test_main_window_titlebar_close_hides_to_tray_when_enabled(qapp, monkeypatch):
    from ui import main_window

    class _DummyPage(QWidget):
        def __init__(self, *a, **kw):
            super().__init__()
            self.btn_back = QPushButton()
            self.net = types.SimpleNamespace(set_presence_paused=lambda _v: None, on_app_focused=lambda: None, stop=lambda: None)

        def apply_sidebar_width(self, _w):
            pass

        def apply_retention(self, *_a):
            pass

        def sidebar_width(self):
            return 240

    for name in ("LanChatUI", "SettingUI", "ThemeUI", "DiscoveryUI"):
        monkeypatch.setattr(main_window, name, _DummyPage)
    monkeypatch.setattr(main_window.MainWindow, "_setup_tray", lambda self: None)

    win = main_window.MainWindow()
    try:
        hidden = []
        closed = []
        monkeypatch.setattr(win, "_close_to_tray_enabled", lambda: True)
        monkeypatch.setattr(win, "_hide_to_tray", lambda: hidden.append(True))
        monkeypatch.setattr(win, "close", lambda: closed.append(True))

        win.title_bar.btn_close.click()
        assert hidden == [True]
        assert closed == []

        monkeypatch.setattr(win, "_close_to_tray_enabled", lambda: False)
        win.title_bar.btn_close.click()
        assert closed == [True]
    finally:
        win._shutdown_done = True
        win.deleteLater()


def test_main_window_shutdown_isolates_failures_and_stops_history_and_jobs(qapp, monkeypatch):
    from ui import main_window, sound_player

    events = []
    monkeypatch.setattr(main_window.window_state, "save", lambda *_a: events.append("save_state"))
    monkeypatch.setattr(sound_player, "stop_all", lambda: events.append("stop_sound"))

    stub = types.SimpleNamespace(
        _shutdown_done=False,
        _tray=types.SimpleNamespace(hide=lambda: events.append("hide_tray")),
        chat_app=types.SimpleNamespace(
            sidebar_width=lambda: 200,
            _call_stop_ringtone=lambda: events.append("stop_ringtone"),
            _call_window=None,
            _call_audio=types.SimpleNamespace(stop=lambda: (_ for _ in ()).throw(RuntimeError("audio"))),
            _voice_recorder=types.SimpleNamespace(cancel=lambda: events.append("cancel_voice")),
            _clear_all_staged=lambda: events.append("clear_staged"),
            _save_fixed_groups=lambda: events.append("save_groups"),
            net=types.SimpleNamespace(stop=lambda: (_ for _ in ()).throw(RuntimeError("net boom"))),
            _purge_group_history=lambda: events.append("purge_groups"),
            history=types.SimpleNamespace(stop=lambda: events.append("history_stop")),
        ),
        settings_app=types.SimpleNamespace(stop_background_jobs=lambda: events.append("stop_jobs")),
    )

    main_window.MainWindow._shutdown(stub)

    assert "stop_sound" in events
    assert "stop_ringtone" in events
    assert "history_stop" in events
    assert "stop_jobs" in events


# ======================================================================
# P0.3: HistoryManager load() vs _writer_loop() race & backoff

def test_history_load_waits_for_active_writer_and_preserves_new_message(tmp_path, monkeypatch):
    from ui.chat import history as history_mod
    from data import history_crypto

    monkeypatch.setattr(history_mod, "SAVE_DELAY", 0.02)
    mgr = history_mod.HistoryManager(base_dir=str(tmp_path))
    mgr.append("peerA", {"msg_id": "m1", "content": "first"})
    mgr.flush()

    writer_entered = threading.Event()
    allow_write = threading.Event()
    real_write = history_crypto.write_serialized

    def slow_write(path, payload):
        writer_entered.set()
        allow_write.wait(timeout=2.0)
        return real_write(path, payload)

    monkeypatch.setattr(history_crypto, "write_serialized", slow_write)

    try:
        mgr.append("peerA", {"msg_id": "m2", "content": "second"})
        assert writer_entered.wait(timeout=2.0), "background writer did not start"

        loader_done = threading.Event()

        def run_load():
            mgr.load("peerA")
            loader_done.set()

        t = threading.Thread(target=run_load)
        t.start()
        time.sleep(0.05)
        assert not loader_done.is_set(), "load() must wait while peerA is in _writing_ids"

        allow_write.set()
        t.join(timeout=3.0)
        assert loader_done.is_set()

        ids = [m["msg_id"] for m in mgr.cached_messages("peerA")]
        assert ids == ["m1", "m2"]
    finally:
        allow_write.set()
        mgr.stop()


def test_history_writer_backs_off_on_persistent_disk_error(tmp_path, monkeypatch):
    from ui.chat import history as history_mod
    from data import history_crypto

    monkeypatch.setattr(history_mod, "SAVE_DELAY", 0.01)
    attempts = []

    def fail_write(_path, _payload):
        attempts.append(time.monotonic())
        raise OSError("disk full")

    monkeypatch.setattr(history_crypto, "write_serialized", fail_write)
    mgr = history_mod.HistoryManager(base_dir=str(tmp_path))
    try:
        mgr.append("peerErr", {"msg_id": "m1", "content": "hi"})
        time.sleep(0.25)
        # Initial attempt fails; backoff (0.5s) prevents a 3x+/sec tight retry loop
        assert len(attempts) == 1
    finally:
        mgr.stop()


# ======================================================================
# P0.4: Per-chat drafts & voice note cancellation on chat switch

def _make_lan_chat(qapp, monkeypatch):
    import ui.pages.lan_chat as lan_chat
    from ui.chat.mixins import calls as calls_mixin

    net = mock.MagicMock()
    net.my_id = "ME"
    net.start.return_value = []
    net.get_peers.return_value = {
        "ALICE": {"username": "Alice", "ip": "10.0.0.2", "status": "online", "key_state": "trusted"},
        "BOB": {"username": "Bob", "ip": "10.0.0.3", "status": "online", "key_state": "trusted"},
    }
    monkeypatch.setattr(calls_mixin.notif_helper, "show_toast", lambda **kw: None)
    monkeypatch.setattr(calls_mixin, "safe_message_box", lambda *a, **k: None)
    with mock.patch.object(lan_chat, "LANMessenger", return_value=net):
        ui = lan_chat.LanChatUI("tester")
    ui.net = net
    ui._warn_unverified_peer = lambda _pid: None
    return ui


def test_chat_switch_isolates_text_drafts_and_cancels_voice_recording(qapp, monkeypatch):
    ui = _make_lan_chat(qapp, monkeypatch)
    try:
        ui._open_chat_with("ALICE")
        ui.text_input.setPlainText("secret draft for Alice")

        # Simulate active voice recording in Alice's chat
        cancelled = []
        ui._voice_recording = True
        ui._voice_target = "ALICE"
        monkeypatch.setattr(ui._voice_recorder, "cancel", lambda: cancelled.append("cancelled"))

        # Switch to Bob -> recording must cancel and Alice's draft must NOT appear in Bob's input
        ui._open_chat_with("BOB")
        assert cancelled == ["cancelled"]
        assert ui._voice_recording is False
        assert ui.text_input.toPlainText() == ""

        # Type draft for Bob, then switch back to Alice -> Alice's draft is restored
        ui.text_input.setPlainText("hello Bob")
        ui._open_chat_with("ALICE")
        assert ui.text_input.toPlainText() == "secret draft for Alice"

        # Deactivate chat -> clears input and cancels voice if active
        ui._voice_recording = True
        ui._deactivate_chat()
        assert ui.text_input.toPlainText() == ""
        assert ui._voice_recording is False
        assert len(cancelled) == 2
    finally:
        ui.close()
        ui.deleteLater()


def test_finish_voice_drops_audio_if_private_peer_removed(qapp, monkeypatch, tmp_path):
    ui = _make_lan_chat(qapp, monkeypatch)
    try:
        wav = tmp_path / "rec.wav"
        wav.write_bytes(b"RIFF")
        sent = []
        ui._voice_recording = True
        ui._voice_target = "GONE-PEER"
        monkeypatch.setattr(ui._voice_recorder, "finish", lambda: str(wav))
        monkeypatch.setattr(ui, "_send_non_image_file", lambda *a, **k: sent.append(a))

        ui._finish_voice()
        assert sent == []
        assert not wav.exists()
    finally:
        ui.close()
        ui.deleteLater()


# ======================================================================
# P0.5: active_groups RLock consistency (no torn heartbeat reads)

def test_active_groups_heartbeat_updates_are_atomic_with_lookup_group(qapp, monkeypatch):
    from ui.chat.mixins.sidebar import SidebarMixin

    stub = types.SimpleNamespace(
        _groups_lock=threading.RLock(),
        active_groups={
            "GROUP-1": {
                "name": "Team",
                "members": ["ME", "A", "B"],
                "absent": set(),
                "left": set(),
                "group_type": "fixed",
                "admin_id": "ME",
                "settings": {},
                "admin_hb_ts": 1.0,
                "admin_hb_sig": "sig-1",
            }
        },
        net=types.SimpleNamespace(my_id="ME"),
    )
    stub._lookup_group = types.MethodType(SidebarMixin._lookup_group, stub)

    errors = []
    stop = threading.Event()

    def writer():
        for i in range(2, 400):
            with stub._groups_lock:
                g = stub.active_groups["GROUP-1"]
                g["admin_hb_ts"] = float(i)
                g["admin_hb_sig"] = f"sig-{i}"
        stop.set()

    def reader():
        while not stop.is_set():
            snap = stub._lookup_group("GROUP-1")
            ts_int = int(snap["admin_hb_ts"])
            if snap["admin_hb_sig"] != f"sig-{ts_int}":
                errors.append((snap["admin_hb_ts"], snap["admin_hb_sig"]))

    t_r = threading.Thread(target=reader)
    t_w = threading.Thread(target=writer)
    t_r.start()
    t_w.start()
    t_w.join()
    t_r.join()
    assert errors == []


# ======================================================================
# P0.6: CallMixin deleted window safety, hangup order, perm queue, CallAudio short write

def test_call_on_ended_survives_deleted_call_window_and_logs_history(qapp, monkeypatch):
    from ui.chat.mixins.calls import CallMixin
    from ui.chat.mixins import calls as calls_mixin

    toasts = []
    appended = []
    monkeypatch.setattr(calls_mixin.notif_helper, "show_toast", lambda **kw: toasts.append(kw))

    class _DeletedWindow:
        def show_ended(self, *_a, **_kw):
            raise RuntimeError("Internal C++ object (CallWindow) already deleted.")

    stub = types.SimpleNamespace(
        _call_ui_id="call-1",
        _call_window=_DeletedWindow(),
        _call_stop_ringtone=lambda: None,
        _call_stop_audio=lambda: None,
        _refresh_call_button=lambda: None,
        _append_message=lambda *a, **kw: appended.append((a, kw)),
        _toast_avatar_path=lambda _pid: None,
    )
    stub._ended_calls = types.MethodType(CallMixin._ended_calls, stub)
    stub._call_history_line = CallMixin._call_history_line

    CallMixin._call_on_ended(stub, {
        "event": "ended", "call_id": "call-1", "peer_id": "ALICE", "name": "Alice",
        "reason": "missed", "message": "Missed", "warning": False, "silent": False,
    })

    assert stub._call_window is None
    assert stub._call_ui_id is None
    assert len(appended) == 1
    assert appended[0][0][3] == "Missed voice call"
    assert len(toasts) == 1 and toasts[0]["message"] == "Missed voice call"


def test_call_audio_failed_hangs_up_before_showing_warning_modal():
    from ui.chat.mixins.calls import CallMixin

    order = []
    stub = types.SimpleNamespace(
        _call_hang_up=lambda: order.append("hangup"),
        _warn_call=lambda msg: order.append(("warn", msg)),
    )
    CallMixin._call_audio_failed(stub, "mic died")
    assert order == ["hangup", ("warn", "mic died")]


def test_ensure_call_audio_ready_queues_incoming_accept_when_busy(monkeypatch):
    from ui.chat.mixins import calls as calls_mixin
    from ui.chat.mixins.calls import CallMixin

    pending_callbacks = []
    monkeypatch.setattr(calls_mixin, "resolve_device", lambda _k: mock.MagicMock(isNull=lambda: False))
    monkeypatch.setattr(
        calls_mixin,
        "ensure_microphone_permission",
        lambda _ctx, ok, denied: pending_callbacks.append((ok, denied)),
    )

    events = []
    stub = types.SimpleNamespace(
        _refresh_call_button=lambda: None,
        _warn_call=lambda m: events.append(("warn", m)),
    )

    # Outgoing call triggers permission prompt
    CallMixin._ensure_call_audio_ready(stub, lambda: events.append("out_ready"))
    assert stub._call_perm_busy is True

    # Incoming call accept arrives while prompt is still open
    CallMixin._ensure_call_audio_ready(
        stub,
        lambda: events.append("in_ready"),
        on_denied=lambda: events.append("in_denied"),
    )

    # Permission denied -> call still proceeds without mic (both outgoing and queued incoming)
    pending_callbacks[0][1]("Mic denied")
    assert "out_ready" in events
    assert "in_ready" in events
    assert "in_denied" not in events
    assert stub._call_perm_busy is False


def test_call_audio_fill_speaker_handles_odd_short_write_and_negative_queued(qapp):
    pytest.importorskip("PySide6.QtMultimedia")
    from ui.chat.call_audio import CallAudio

    frames = [bytes([i % 256]) * FRAME_BYTES for i in range(1, 5)]
    pulled = iter(frames)
    audio = CallAudio(lambda _f: None, lambda: next(pulled))

    written_stream = bytearray()
    # First write only accepts 101 bytes (odd!), second accepts remaining 539, etc.
    write_limits = iter([101, 539, FRAME_BYTES, FRAME_BYTES])
    state = {"free": 4000, "buf": 3200}  # bufferSize < bytesFree initially -> must clamp queued >= 0

    def short_write(data: bytes) -> int:
        cap = next(write_limits, len(data))
        n = min(len(data), cap)
        written_stream.extend(data[:n])
        state["free"] = max(0, state["free"] - n)
        return n

    audio._sink = types.SimpleNamespace(bytesFree=lambda: state["free"], bufferSize=lambda: state["buf"])
    audio._out = types.SimpleNamespace(write=short_write)

    audio._fill_speaker()
    # Remainder from 101-byte short write is buffered (539 bytes left), NOT dropped!
    assert len(audio._out_pending) == FRAME_BYTES - 101
    assert bytes(written_stream) == frames[0][:101]

    # Next tick drains remainder first so frame 0 stays byte-aligned
    audio._fill_speaker()
    assert bytes(written_stream[:FRAME_BYTES]) == frames[0]
    assert len(written_stream) % FRAME_BYTES == 0


# ======================================================================
# P0.7: _OverlayDialog, ChatBubble, ReactionMixin, ScrollingMixin

def test_overlay_dialog_enter_on_cancel_cancels_instead_of_submitting(qapp):
    from ui.chat.crop_dialog import NameDialog

    host = QWidget()
    host.resize(500, 400)
    host.show()
    qapp.processEvents()
    try:
        dlg = NameDialog(host, "Alice")
        cancel_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "Cancel")
        dlg.show()
        cancel_btn.setFocus()
        qapp.processEvents()

        # Simulate pressing Enter while Cancel has focus
        ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        dlg.keyPressEvent(ev)
        assert dlg._done is True
        assert dlg._result is None
    finally:
        host.close()
        host.deleteLater()


def test_overlay_dialog_handles_none_host_cleanly(qapp):
    from ui.chat.crop_dialog import NameDialog

    dlg = NameDialog(None, "Alice")
    assert dlg.exec() is None


def test_bubble_emoji_cache_and_utf16_aligned_copy(qapp):
    from ui.chat.bubble import _MessageLabel, _emoji_img, _emoji_img_cached

    _emoji_img_cached.cache_clear()
    font = QFont()
    html1 = _emoji_img("😀", font, 1.0)
    html2 = _emoji_img("😀", font, 1.0)
    assert html1 == html2
    assert _emoji_img_cached.cache_info().hits >= 1

    # U+FC00 (LE: 00 FC) followed by U+00FF (LE: FF 00) contains raw bytes FC FF across char boundary!
    lbl = _MessageLabel()
    lbl.setTextFormat(Qt.TextFormat.RichText)
    lbl.setText(f"\ufc00\u00ff {html1} end")
    lbl.setSelection(3, 5)
    copied = lbl._with_emoji("\ufffc end")
    assert copied == "😀 end"


def test_reaction_mixin_ignores_malformed_packet_and_avoids_broadcast_disk_scan():
    from ui.chat.mixins.reactions import ReactionMixin

    disk_calls = []
    sent = []

    stub = types.SimpleNamespace(
        active_groups={},
        active_broadcasts={"BCAST-1": {"name": "All", "members": ["10.0.0.2"]}},
        history=types.SimpleNamespace(
            find_message=lambda tid, mid: disk_calls.append((tid, mid)) or None,
            cached_messages=lambda tid: [],
        ),
        net=types.SimpleNamespace(my_id="ME", send_reaction=lambda *a: sent.append(a)),
    )
    stub._pending_reactions = types.MethodType(ReactionMixin._pending_reactions, stub)

    # Malformed packets must not raise KeyError/TypeError
    ReactionMixin._handle_reaction(stub, None)
    ReactionMixin._handle_reaction(stub, {})
    ReactionMixin._handle_reaction(stub, {"id": "ALICE"})
    ReactionMixin._handle_reaction(stub, {"id": "ALICE", "msg_id": "m1"})

    # Unknown private reaction must ONLY check disk for sender, never BROADCAST-ALL or BCAST-1
    disk_calls.clear()
    ReactionMixin._handle_reaction(stub, {"id": "ALICE", "msg_id": "missing", "emoji": "👍", "group_id": "", "req": ""})
    assert disk_calls == [("ALICE", "missing")]


def test_scrolling_load_older_resets_flag_when_bubble_creation_raises(qapp):
    from ui.chat.mixins.scrolling import ScrollingMixin

    btn = QPushButton("Load older messages")
    scroll = QWidget()
    bar = types.SimpleNamespace(value=lambda: 0)
    scroll.verticalScrollBar = lambda: bar

    stub = QWidget()
    stub.active_peer_id = "ALICE"
    stub.is_loading_older = False
    stub.BATCH_SIZE = 2
    stub.BUBBLE_START_INDEX = 2
    stub.rendered_msg_count = {"ALICE": 2}
    stub.load_more_btn = btn
    stub.load_more_row = QWidget()
    stub.chat_scroll = scroll
    stub.chat_layout = types.SimpleNamespace(itemAt=lambda _i: None, activate=lambda: None)
    stub.history = types.SimpleNamespace(
        cached_messages=lambda _tid: [{"msg_id": f"m{i}", "content": "x"} for i in range(5)]
    )
    stub._iter_with_days = lambda batch, _tid: [(m, False, None) for m in batch]
    stub._create_bubble = lambda *_a, **_kw: (_ for _ in ()).throw(KeyError("corrupt poll"))

    try:
        with pytest.raises(KeyError):
            ScrollingMixin._load_older_messages(stub)

        assert stub.is_loading_older is False
        assert btn.isEnabled() is True
        assert btn.text() == "Load older messages"
    finally:
        stub.deleteLater()
