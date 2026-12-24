"""Tests for Quick Reply floating widget, settings, urgent send wire flag, and toast rules."""
import configparser
import os
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import QApplication

from appearance import schema
from config import reader as configreader
from networking import messaging
from networking.context import Callbacks, NodeContext
from networking.messaging import MessageService
from networking.peers import PeerRegistry
from ui.chat import quick_reply
from ui.chat.mixins.composer import ComposerMixin
from ui.chat.mixins.net_events import NetEventsMixin


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _clean_quick_reply_windows(qapp):
    yield
    quick_reply.close_all_quick_replies()
    qapp.processEvents()


# ----------------------------------------------------------------------
# 1. Config & Theme Schema

def test_quick_reply_mode_get_and_set(monkeypatch):
    cfg = configparser.ConfigParser()
    monkeypatch.setattr(configreader, "config", cfg)
    monkeypatch.setattr(configreader, "save_config", lambda: None)
    monkeypatch.setattr(configreader, "quick_reply_mode", configreader.quick_reply_mode)

    assert configreader.get_quick_reply_mode() == "urgent"

    for mode in ("off", "always", "urgent", "toast"):
        configreader.set_quick_reply_mode(mode)
        assert configreader.get_quick_reply_mode() == mode

    cfg.set("quick_reply", "mode", "invalid_value")
    assert configreader.get_quick_reply_mode() == "urgent"

    with pytest.raises(ValueError):
        configreader.set_quick_reply_mode("bogus")


def test_new_setup_defaults_to_urgent_even_with_saved_off(qapp, monkeypatch):
    from ui.pages.setup_wizard import SetupWizard

    monkeypatch.setattr(configreader, "get_quick_reply_mode", lambda: "off")
    monkeypatch.setattr(configreader, "quick_reply_mode", "off")
    wizard = SetupWizard()
    try:
        assert wizard.combo_qr_mode.currentData() == "urgent"
        assert configreader.quick_reply_mode == "off"
    finally:
        wizard.deleteLater()


def test_theme_schema_includes_urgent_send_colors():
    composer_keys = {entry[0] for entry in schema.SCHEMA["composer"][1]}
    assert {"urgent_send_background", "urgent_send_hover", "urgent_send_pressed"} <= composer_keys
    for theme_name in schema.THEMES:
        for key in ("urgent_send_background", "urgent_send_hover", "urgent_send_pressed"):
            val = schema.default(theme_name, "composer", key)
            assert val.startswith("#")


# ----------------------------------------------------------------------
# 2. Wire Flag (urgent=True / False)

def test_send_message_urgent_wire_and_incoming_delivery(tmp_path, monkeypatch, make_party):
    delivered = []
    callbacks = Callbacks(on_message=lambda sid, text, **kw: delivered.append((sid, text, kw)))
    ctx = NodeContext("me", "ME", "192.168.1.2", "192.168.1.255", callbacks)
    registry = PeerRegistry(str(tmp_path / "peers.json"))
    alice = make_party("ALICE")
    registry.admit(alice.id, "Alice", "192.168.1.10", pk=alice.pk, ts=1000, xpk=alice.xpk)
    svc = MessageService(ctx, registry)
    enqueued = []
    monkeypatch.setattr(svc._delivery, "enqueue", lambda pid, item: enqueued.append((pid, item)) or True)
    monkeypatch.setattr(messaging, "require_signed_discovery", lambda: True)
    monkeypatch.setattr(messaging, "allow_ip_roaming", lambda: False)
    try:
        svc.send_message("ALICE", "normal msg")
        svc.send_message("ALICE", "urgent msg", urgent=True)
        assert "urgent" not in enqueued[0][1].payload
        assert enqueued[1][1].payload["urgent"] is True

        svc._on_message({"id": "ALICE", "text": "hi", "msg_id": "m1"}, ("192.168.1.10", 50000))
        svc._on_message({"id": "ALICE", "text": "help!", "msg_id": "m2", "urgent": True}, ("192.168.1.10", 50000))
        assert delivered[0][2]["urgent"] is False
        assert delivered[1][2]["urgent"] is True
    finally:
        svc.stop()


# ----------------------------------------------------------------------
# 3. NetEventsMixin quick-reply triggers & toast suppression

def _net_stub(qapp):
    top = types.SimpleNamespace(isActiveWindow=lambda: False, isMinimized=lambda: False)
    pm = QPixmap(36, 36)
    pm.fill(QColor("#336699"))
    opened_chats = []
    delivered = []
    histories = {"ALICE": [{"is_me": False, "type": "text", "content": "latest"}]}
    stub = types.SimpleNamespace(
        window=lambda: top,
        active_peer_id=None,
        isVisible=lambda: True,
        unread_peers=set(),
        last_notified={},
        active_groups={"GROUP-1": {"name": "Team", "members": ["ME", "ALICE"]}},
        active_broadcasts={},
        history=types.SimpleNamespace(cached_messages=lambda tid: list(histories.get(tid, []))),
        _refresh_peer_list=lambda *a, **k: None,
        _toast_avatar_path=lambda tid: None,
        _deliver_text=lambda pid, txt, rep: delivered.append((pid, txt)),
        _open_chat_with=lambda tid, is_group=False, is_broadcast=False: opened_chats.append((tid, is_group, is_broadcast)),
        net=types.SimpleNamespace(get_peers=lambda: {"ALICE": {"username": "Alice", "ip": "192.168.1.10"}}),
        profile=types.SimpleNamespace(get_pixmap=lambda pid, size=36: pm),
    )
    stub._open_quick_reply_for = types.MethodType(NetEventsMixin._open_quick_reply_for, stub)
    return stub, opened_chats, delivered


def test_notify_new_message_modes_and_toast_rules(qapp, monkeypatch):
    from ui.chat.mixins import net_events

    sent_toasts = []
    monkeypatch.setattr(net_events.notif_helper, "show_toast", lambda **kw: sent_toasts.append(kw))
    monkeypatch.setattr(net_events.notif_helper, "flash_taskbar", lambda *a, **k: None)
    monkeypatch.setattr(net_events.peer_prefs, "get", lambda tid: {"notify": True, "hide_toast": False, "sound": True})
    monkeypatch.setattr(net_events.configreader, "notification_enabled", True)

    # Mode: always -> opens quick reply for private, suppresses toast; group still shows toast
    monkeypatch.setattr(net_events.configreader, "quick_reply_mode", "always")
    stub, _, _ = _net_stub(qapp)
    NetEventsMixin._notify_new_message(stub, "ALICE", "Alice", "hello", urgent=False)
    assert "ALICE" in quick_reply._open_windows
    assert sent_toasts[-1]["popup"] is False

    NetEventsMixin._notify_new_message(stub, "GROUP-1", "Team", "group msg", urgent=False)
    assert "GROUP-1" not in quick_reply._open_windows
    assert sent_toasts[-1]["popup"] is True
    quick_reply.close_all_quick_replies()
    qapp.processEvents()

    # Mode: urgent -> non-urgent shows toast, urgent opens quick reply and suppresses toast
    monkeypatch.setattr(net_events.configreader, "quick_reply_mode", "urgent")
    NetEventsMixin._notify_new_message(stub, "ALICE", "Alice", "normal", urgent=False)
    assert "ALICE" not in quick_reply._open_windows
    assert sent_toasts[-1]["popup"] is True

    NetEventsMixin._notify_new_message(stub, "ALICE", "Alice", "urgent!", urgent=True)
    assert "ALICE" in quick_reply._open_windows
    assert sent_toasts[-1]["popup"] is False
    quick_reply.close_all_quick_replies()
    qapp.processEvents()

    # Mode: toast -> incoming message shows toast; clicking toast opens quick reply instead of main window
    monkeypatch.setattr(net_events.configreader, "quick_reply_mode", "toast")
    NetEventsMixin._notify_new_message(stub, "ALICE", "Alice", "ping", urgent=False)
    assert "ALICE" not in quick_reply._open_windows
    assert sent_toasts[-1]["popup"] is True

    win_calls = []
    stub.window = lambda: types.SimpleNamespace(show_chat_page=lambda: win_calls.append("show"))
    NetEventsMixin._handle_toast_clicked(stub, "ALICE")
    assert "ALICE" in quick_reply._open_windows
    assert win_calls == []


def test_quick_reply_does_not_open_when_main_window_is_focused(qapp, monkeypatch):
    from ui.chat.mixins import net_events

    sent_toasts = []
    monkeypatch.setattr(net_events.notif_helper, "show_toast", lambda **kw: sent_toasts.append(kw))
    monkeypatch.setattr(net_events.notif_helper, "flash_taskbar", lambda *a, **k: None)
    monkeypatch.setattr(net_events.peer_prefs, "get", lambda tid: {"notify": True, "hide_toast": False, "sound": True})
    monkeypatch.setattr(net_events.configreader, "notification_enabled", True)

    stub, _, _ = _net_stub(qapp)
    stub.window = lambda: types.SimpleNamespace(isActiveWindow=lambda: True, isMinimized=lambda: False)
    stub.active_peer_id = "OTHER_PEER"

    for mode in ("always", "urgent"):
        monkeypatch.setattr(net_events.configreader, "quick_reply_mode", mode)
        NetEventsMixin._notify_new_message(stub, "ALICE", "Alice", "hello", urgent=True)
        assert "ALICE" not in quick_reply._open_windows


# ----------------------------------------------------------------------
# 4. QuickReplyWindow UI & Multi-Peer Behavior

def test_quick_reply_window_ui_growth_and_signals(qapp):
    pm = QPixmap(36, 36)
    pm.fill(QColor("#4477aa"))
    replies = []
    maximizes = []

    w1 = quick_reply.open_quick_reply(
        peer_id="PEER-1",
        peer_name="Alice",
        peer_ip="192.168.1.10",
        avatar_pixmap=pm,
        initial_text="Hey there!",
        on_reply=lambda pid, txt: replies.append((pid, txt)),
        on_maximize=lambda pid: maximizes.append(pid),
    )
    qapp.processEvents()

    assert w1.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert w1.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    assert w1.name_label.text() == "Alice"
    assert not hasattr(w1, "ip_label")
    assert w1.reply_input.placeholderText() == "Type a reply..."
    assert not hasattr(w1, "btn_minimize")
    assert w1.minimumWidth() < w1.maximumWidth()
    assert w1.minimumHeight() < w1.maximumHeight()

    w1.resize(420, w1.height())
    qapp.processEvents()
    assert w1.width() == 420

    initial_h = w1.height()
    w1.reply_input.setText("On my way!")
    w1._send_reply()
    qapp.processEvents()
    assert replies == [("PEER-1", "On my way!")]
    assert w1.reply_input.text() == ""
    assert w1.messages_layout.count() == 2
    if w1._height_anim is not None:
        w1._height_anim.setCurrentTime(w1._height_anim.duration())
        qapp.processEvents()
    assert w1.height() > initial_h

    # Add several more messages to verify height grows and clamps at max
    for i in range(12):
        w1.add_message(f"Message line {i} with enough text to wrap nicely", is_me=(i % 2 == 0), animate=False)
    qapp.processEvents()
    assert w1.height() >= initial_h
    assert w1.height() <= quick_reply.MAX_CARD_HEIGHT + quick_reply.SHADOW_MARGIN * 2

    # Multi-peer: second peer opens a separate window
    w2 = quick_reply.open_quick_reply("PEER-2", "Bob", "192.168.1.20", pm, "Yo!")
    qapp.processEvents()
    assert len(quick_reply._open_windows) == 2
    assert w1 is not w2

    # Maximize closes quick reply and emits maximize_requested
    w1.btn_maximize.click()
    qapp.processEvents()
    assert maximizes == ["PEER-1"]
    assert "PEER-1" not in quick_reply._open_windows


# ----------------------------------------------------------------------
# 5. Right-click UrgentSendPopup Gating

def test_right_click_urgent_send_gating(qapp, monkeypatch):
    from PySide6.QtWidgets import QWidget
    shown = []
    monkeypatch.setattr(quick_reply.UrgentSendPopup, "show_above", lambda self, anchor: shown.append(anchor))

    class _DummyText:
        def __init__(self, value):
            self._v = value

        def toPlainText(self):
            return self._v

    stub = QWidget()
    stub.active_peer_id = "PEER-1"
    stub._send_mode = "send"
    stub._voice_recording = False
    stub._staged_images = {}
    stub.text_input = _DummyText("Urgent!")
    stub.btn_send = object()
    stub._send_current_message = lambda urgent=False: None

    # Empty text -> does not show
    stub.text_input = _DummyText("   ")
    ComposerMixin._on_send_button_right_clicked(stub, None)
    assert shown == []

    # Group target -> does not show
    stub.text_input = _DummyText("Urgent!")
    stub.active_peer_id = "GROUP-123"
    ComposerMixin._on_send_button_right_clicked(stub, None)
    assert shown == []

    # Private peer with text -> shows above btn_send
    stub.active_peer_id = "PEER-1"
    ComposerMixin._on_send_button_right_clicked(stub, None)
    assert shown == [stub.btn_send]
