r"""Telepon suara di sisi UI: jendela panggilan, audio (framing), tombol header, dan penanganan kejadian.

Berjalan tanpa layar (offscreen). Yang TIDAK diuji di sini: mikrofon dan speaker sungguhan, tampilan di
Windows, serta ikon asli (phone.png / close_phone.png belum ada di repo; tes memakai ikon palsu).
"""
import os
import types
from unittest import mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtMultimedia")

from PySide6.QtGui import QIcon, QPixmap                                   # noqa: E402
from PySide6.QtMultimedia import QAudioDevice                              # noqa: E402
from PySide6.QtTest import QTest                                           # noqa: E402
from PySide6.QtWidgets import QApplication                                 # noqa: E402

from networking.call_media import FRAME_BYTES                              # noqa: E402
from ui.chat import call_window                                            # noqa: E402
from ui.chat.call_window import CallWindow, format_duration                # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _hidden(window):
    return {name: getattr(window, name).isHidden() for name in
            ("btn_mute", "btn_decline", "btn_hangup", "btn_accept", "btn_close")}


# ======================================================================
# Jendela panggilan
def test_format_duration():
    assert [format_duration(s) for s in (0, 5, 65, 3599, 3600, 3725, -3)] == \
        ["00:00", "00:05", "01:05", "59:59", "1:00:00", "1:02:05", "00:00"]


def test_incoming_call_offers_decline_and_accept_only(qapp):
    w = CallWindow("Alice")
    w.show_incoming()
    assert w.lbl_status.text() == "Incoming voice call"
    assert _hidden(w) == {"btn_mute": True, "btn_decline": False, "btn_hangup": True,
                          "btn_accept": False, "btn_close": True}


def test_outgoing_stages_show_only_the_end_button(qapp):
    w = CallWindow("Alice")
    w.show_calling()
    assert w.lbl_status.text() == "Calling..." and _hidden(w)["btn_hangup"] is False
    assert _hidden(w)["btn_accept"] and _hidden(w)["btn_mute"]
    w.show_checking()
    assert "Checking" in w.lbl_status.text() and _hidden(w)["btn_hangup"] is False


def test_active_call_shows_mute_and_end_and_counts_the_time(qapp):
    w = CallWindow("Alice")
    w.show_active()
    assert w.lbl_status.text() == "00:00"
    assert (_hidden(w)["btn_mute"], _hidden(w)["btn_hangup"]) == (False, False)
    for _ in range(3):
        w._tick()
    assert w.lbl_status.text() == "00:03" and w.duration_seconds == 3
    w.hide()


def test_mute_button_toggles_the_caption_and_tells_the_call(qapp):
    w = CallWindow("Alice")
    w.show_active()
    seen = []
    w.mute_toggled.connect(seen.append)
    w.btn_mute.click()
    assert seen == [True] and w._cap_mute.text() == "Muted"
    w.btn_mute.click()
    assert seen == [True, False] and w._cap_mute.text() == "Mute"


def test_mute_icon_turns_dark_when_active_so_it_stays_visible_on_the_light_circle(qapp, monkeypatch):
    seen = []

    def fake_icon(name, size, tint=None):
        pixmap = QPixmap(8, 8)
        pixmap.fill()
        seen.append((name, tint))
        return QIcon(pixmap)
    monkeypatch.setattr(call_window.icons, "icon", fake_icon)
    w = CallWindow("Alice")
    mic_tints = [tint for name, tint in seen if name == "mic"]
    assert "#ffffff" in mic_tints and mic_tints[-1] != "#ffffff"              # putih biasa, gelap saat aktif
    w.show_active()
    w.btn_mute.click()
    assert not w.btn_mute.icon().isNull()


def test_a_failed_call_keeps_the_warning_on_screen_until_closed(qapp):
    w = CallWindow("Alice")
    w.show_active()
    w.show_ended("Call cancelled: the network is not good enough for a call (packet loss 20%, measured on your side).",
                 warning=True)
    assert w.lbl_status.text() == "Call failed"
    assert not w.lbl_warning.isHidden() and "packet loss 20%" in w.lbl_warning.text()
    assert _hidden(w)["btn_close"] is False and _hidden(w)["btn_hangup"] and _hidden(w)["btn_mute"]
    assert not w._auto_close.isActive() and not w._ticker.isActive()


def test_a_normal_ending_closes_itself_after_a_moment(qapp):
    w = CallWindow("Alice")
    w.show_calling()
    w.show_ended("Alice declined the call.", warning=False)
    assert w.lbl_status.text() == "Alice declined the call." and w.lbl_warning.isHidden()
    assert w._auto_close.isActive() and w._auto_close.interval() == call_window.AUTO_CLOSE_MS


def test_closing_with_the_x_declines_or_hangs_up_exactly_once(qapp):
    incoming, active, ended = CallWindow("A"), CallWindow("B"), CallWindow("C")
    log = []
    for tag, w in (("incoming", incoming), ("active", active), ("ended", ended)):
        w.decline_clicked.connect(lambda t=tag: log.append(("decline", t)))
        w.hangup_clicked.connect(lambda t=tag: log.append(("hangup", t)))
    incoming.show_incoming()
    active.show_active()
    ended.show_ended("done", warning=True)
    for w in (incoming, active, ended):
        w.close()
        w.close()
    assert log == [("decline", "incoming"), ("hangup", "active")]


def test_buttons_fall_back_to_text_without_icon_files_and_use_icons_when_present(qapp, monkeypatch):
    monkeypatch.setattr(call_window.icons, "icon", lambda *a, **k: None)
    plain = CallWindow("Alice")
    assert plain.btn_accept.text() == "Call" and plain.btn_hangup.text() == "End"
    pixmap = QPixmap(8, 8)
    pixmap.fill()
    monkeypatch.setattr(call_window.icons, "icon", lambda *a, **k: QIcon(pixmap))
    with_icons = CallWindow("Alice")
    assert with_icons.btn_accept.text() == "" and not with_icons.btn_accept.icon().isNull()
    assert not with_icons.btn_hangup.icon().isNull() and not with_icons.btn_decline.icon().isNull()


def test_icon_names_match_the_files_the_user_provides(qapp, monkeypatch):
    asked = []
    monkeypatch.setattr(call_window.icons, "icon", lambda name, *a, **k: asked.append(name))
    CallWindow("Alice")
    assert {"phone", "close_phone"} <= set(asked)


def test_peer_name_from_the_network_is_never_rendered_as_html(qapp):
    w = CallWindow("<b>Mallory</b><img src=x>")
    assert w.lbl_name.textFormat().name == "PlainText" and w.lbl_warning.textFormat().name == "PlainText"


def test_avatar_uses_the_photo_or_an_initial_letter(qapp):
    photo = QPixmap(50, 50)
    photo.fill()
    assert not CallWindow("Alice", photo).lbl_avatar.pixmap().isNull()
    assert not CallWindow("Alice", None).lbl_avatar.pixmap().isNull()
    assert call_window.initial_avatar("", 40).width() == 40


# ======================================================================
# Audio (tanpa perangkat)
def _audio(send):
    from ui.chat.call_audio import CallAudio
    return CallAudio(send, lambda: b"\x07" * FRAME_BYTES)


def test_microphone_audio_is_cut_into_exact_20_ms_frames(qapp):
    sent = []
    audio = _audio(sent.append)
    audio._conv = types.SimpleNamespace(feed=lambda raw: raw)               # sudah PCM 16 kHz mono
    audio._feed(bytes(range(256)) * 10)                                     # 2560 byte = 4 frame + 0
    assert [len(f) for f in sent] == [FRAME_BYTES] * 4 and len(audio._acc) == 0
    audio._feed(b"\x01" * 100)
    assert len(sent) == 4 and len(audio._acc) == 100                        # sisa menunggu frame berikutnya
    audio._feed(b"\x02" * (FRAME_BYTES - 100))
    assert len(sent) == 5 and sent[4][:100] == b"\x01" * 100 and sent[4][100:] == b"\x02" * (FRAME_BYTES - 100)


def test_speaker_queue_is_kept_at_about_two_frames(qapp):
    audio = _audio(lambda f: None)
    written = []
    state = {"free": 3200}
    audio._sink = types.SimpleNamespace(bytesFree=lambda: state["free"], bufferSize=lambda: 3200)
    audio._out = types.SimpleNamespace(write=lambda data: (written.append(data), state.update(free=state["free"] - len(data))))
    audio._fill_speaker()
    assert len(written) == 2 and all(len(w) == FRAME_BYTES for w in written)        # target 2 frame (40 ms)
    audio._fill_speaker()
    assert len(written) == 2                                                         # sudah cukup: tidak menumpuk
    state["free"] = 3200 - 100                                                       # speaker hampir kosong
    audio._fill_speaker()
    assert len(written) == 4


def test_speaker_never_writes_more_than_the_free_space(qapp):
    audio = _audio(lambda f: None)
    written = []
    audio._sink = types.SimpleNamespace(bytesFree=lambda: FRAME_BYTES - 1, bufferSize=lambda: 3200)
    audio._out = types.SimpleNamespace(write=written.append)
    audio._fill_speaker()
    assert written == []


def test_starting_without_a_microphone_or_speaker_warns_without_failing(qapp, monkeypatch):
    from ui.chat import call_audio
    warnings, failures = [], []
    audio = _audio(lambda f: None)
    audio.warning.connect(warnings.append)
    audio.failed.connect(failures.append)

    # Both missing -> still starts cleanly and emits non-fatal warning.
    monkeypatch.setattr(call_audio, "resolve_device", lambda kind: QAudioDevice())
    assert audio.start() is True
    assert audio.active is True and audio.has_mic is False and audio.has_speaker is False
    assert failures == []
    assert "microphone" in warnings[-1].lower() and "speaker" in warnings[-1].lower()

    # Only speaker missing -> starts with mic active and warns about speaker.
    fake_source = mock.MagicMock()
    fake_source.start.return_value = mock.MagicMock()
    fake_source.error.return_value = types.SimpleNamespace(name="NoError")
    monkeypatch.setattr(call_audio, "QAudioSource", lambda *a, **kw: fake_source)
    monkeypatch.setattr(call_audio, "_candidate_formats", lambda _dev: [call_audio.voice_format()])
    monkeypatch.setattr(call_audio, "resolve_device",
                        lambda kind: QAudioDevice() if kind == "output" else mock.MagicMock(isNull=lambda: False))
    assert audio.start() is True
    assert audio.active is True and audio.has_mic is True and audio.has_speaker is False
    assert failures == []
    assert "speaker" in warnings[-1].lower()
    audio.stop()


def test_mid_call_fatal_error_warns_and_keeps_other_stream_alive(qapp):
    warnings, failures = [], []
    audio = _audio(lambda f: None)
    audio.warning.connect(warnings.append)
    audio.failed.connect(failures.append)
    audio.active = True
    audio.has_mic = True
    audio.has_speaker = True
    audio._timer.start()

    src = mock.MagicMock()
    src.error.return_value = types.SimpleNamespace(name="FatalError")
    sink = mock.MagicMock()
    sink.error.return_value = types.SimpleNamespace(name="NoError")
    sink.bytesFree.return_value = 0
    sink.bufferSize.return_value = 3200
    audio._source = src
    audio._io = mock.MagicMock(readAll=lambda: types.SimpleNamespace(data=lambda: b""))
    audio._sink = sink
    audio._out = mock.MagicMock()

    audio._tick()
    assert failures == []
    assert audio.has_mic is False and audio.has_speaker is True
    assert audio._timer.isActive() is True
    assert "microphone" in warnings[-1].lower()
    audio.stop()


def test_call_window_audio_warning_banner_and_mic_availability(qapp):
    w = CallWindow("Alice")
    w.show_active()
    w.set_audio_warning("No microphone detected — the other person cannot hear you.")
    w.set_mic_available(False)
    assert not w._audio_warning_bar.isHidden()
    assert "microphone" in w.lbl_audio_warning.text().lower()
    assert not w.btn_mute.isEnabled() and w._cap_mute.text() == "No mic"

    # Banner stays visible in remote screen-share video mode.
    w.show_remote_screen(has_audio=False)
    assert not w._audio_warning_bar.isHidden()

    # Banner hides once call ends.
    w.show_ended("Call ended.", warning=False)
    assert w._audio_warning_bar.isHidden()


# ======================================================================
# Halaman chat sungguhan (jaringan diganti tiruan)
@pytest.fixture
def chat(qapp, monkeypatch):
    import ui.pages.lan_chat as lan_chat
    from ui.chat.mixins import calls as calls_mixin
    net = mock.MagicMock()
    net.start.return_value = []
    net.get_peers.return_value = {"PEER1": {"username": "Alice", "ip": "10.0.0.2", "status": "online",
                                       "key_state": "trusted"}}
    net.start_call.return_value = ("c" * 32, "")
    net.accept_call.return_value = (True, "")
    shown = {"toasts": [], "warnings": []}
    monkeypatch.setattr(calls_mixin.notif_helper, "show_toast", lambda **kw: shown["toasts"].append(kw))
    monkeypatch.setattr(calls_mixin, "safe_message_box", lambda parent, icon, title, text, *a, **k: shown["warnings"].append(text))
    monkeypatch.setattr(calls_mixin, "resolve_device", lambda kind: mock.MagicMock(isNull=lambda: False))
    monkeypatch.setattr(calls_mixin, "ensure_microphone_permission", lambda ctx, ok, denied: ok())
    with mock.patch.object(lan_chat, "LANMessenger", return_value=net):
        ui = lan_chat.LanChatUI("tester")
    ui.net = net
    ui._append_message = mock.MagicMock()
    ui._warn_unverified_peer = lambda peer_id: pytest.fail("a modal dialog must never open in tests")
    ui._toast_avatar_path = lambda peer_id: None
    ui.shown = shown
    yield ui
    if getattr(ui, "_call_window", None) is not None:
        ui._call_window.hide()


def test_call_button_is_a_square_that_only_shows_in_private_chats(chat):
    button = chat.btn_call
    assert (button.width(), button.height()) == (32, 32) and button.isHidden()
    assert button.toolTip() == "Voice call" and "border-radius: 8px" in button.styleSheet()
    chat._open_chat_with("PEER1")
    assert not button.isHidden()
    chat._open_chat_with("GROUP-1", is_group=True)
    assert button.isHidden() and not chat.btn_add_person.isHidden()
    chat._open_chat_with("BROADCAST-ALL", is_broadcast=True)
    assert button.isHidden()


@pytest.mark.parametrize("action, target_id, args", [
    ("_close_active_chat", "PEER1", ()),
    ("_remove_peer", "PEER1", ("PEER1",)),
    ("_leave_group", "GROUP-1", ("GROUP-1",)),
    ("_delete_group_local", "GROUP-1", ("GROUP-1",)),
    ("_handle_network_lost", "GROUP-1", ()),
    ("_remove_broadcast", "BCAST-1", ("BCAST-1",)),
])
def test_closing_active_chat_resets_selection_and_header(chat, monkeypatch, action, target_id, args):
    from ui.chat.mixins import sidebar

    chat.active_groups["GROUP-1"] = {
        "name": "Test group", "members": ["PEER1"], "group_type": "temporary",
    }
    chat.active_broadcasts["BCAST-1"] = {"name": "Test broadcast", "members": ["PEER1"]}
    monkeypatch.setattr(sidebar, "ChoiceDialog", lambda *a, **kw: types.SimpleNamespace(exec=lambda: "peer"))
    monkeypatch.setattr(chat, "_show_error", mock.Mock())
    chat._open_chat_with(target_id)
    chat._start_reply({"msg_id": "message", "sender": "Alice", "content": "Hello"})
    chat._set_folder_mode(True)
    chat._typing_target = target_id

    getattr(chat, action)(*args)

    assert chat.active_peer_id is None
    assert chat.reply_target is None
    assert not chat._folder_mode
    assert chat.chat_header.isHidden()
    assert chat.btn_call.isHidden()
    chat.net.set_active_peer.assert_called_with(None)
    chat.net.send_typing.assert_called_with(target_id, False)


def test_escape_closes_emoji_panel_before_active_chat(chat, monkeypatch):
    chat._open_chat_with("PEER1")
    monkeypatch.setattr(chat.emoji_panel, "isVisible", lambda: True)
    toggle = mock.Mock()
    monkeypatch.setattr(chat.emoji_panel, "toggle", toggle)

    chat._close_active_chat()

    toggle.assert_called_once()
    assert chat.active_peer_id == "PEER1"
    assert not chat.chat_header.isHidden()


def test_call_button_falls_back_to_an_emoji_without_phone_png(chat):
    assert chat.btn_call.text() == "📞" or not chat.btn_call.icon().isNull()


def test_clicking_the_button_starts_a_call_for_the_open_chat(chat):
    chat._open_chat_with("PEER1")
    chat.btn_call.click()
    chat.net.start_call.assert_called_once_with("PEER1")


def test_a_refused_call_shows_the_reason_and_starts_nothing_else(chat):
    chat.net.start_call.return_value = (None, "This contact is offline or unreachable.")
    chat._open_chat_with("PEER1")
    chat.btn_call.click()
    assert chat.shown["warnings"] == ["This contact is offline or unreachable."]


def test_no_microphone_starts_call_with_warning_in_call_window(chat, monkeypatch):
    from ui.chat.mixins import calls as calls_mixin
    monkeypatch.setattr(calls_mixin, "resolve_device",
                        lambda kind: mock.MagicMock(isNull=lambda: kind == "input"))
    chat._open_chat_with("PEER1")
    chat.btn_call.click()
    chat.net.start_call.assert_called_once_with("PEER1")
    assert chat.shown["warnings"] == []
    chat._handle_call_event(_event("state", state="calling", outgoing=True))
    assert not chat._call_window._audio_warning_bar.isHidden()
    assert "microphone" in chat._call_window.lbl_audio_warning.text().lower()


def _event(kind, **extra):
    return {"event": kind, "call_id": "c" * 32, "peer_id": "PEER1", "name": "Alice", **extra}


def test_outgoing_call_walks_through_calling_checking_active_and_ends(chat, monkeypatch):
    started = []
    monkeypatch.setattr(chat, "_call_start_audio", lambda: started.append(1))
    monkeypatch.setattr(chat, "_call_stop_audio", lambda: started.append(0))
    chat._open_chat_with("PEER1")
    chat._handle_call_event(_event("state", state="calling", outgoing=True))
    window = chat._call_window
    assert window.state == "calling" and not chat.btn_call.isEnabled()          # satu panggilan pada satu waktu
    chat._handle_call_event(_event("state", state="checking", outgoing=True))
    assert window.state == "checking"
    chat._handle_call_event(_event("state", state="active", outgoing=True))
    assert window.state == "active" and started == [1]                           # audio dimulai saat tersambung
    window._seconds = 75
    chat._handle_call_event(_event("ended", reason="hangup", message="Call ended.", warning=False,
                                   duration=75, outgoing=True, silent=False))
    assert window.state == "ended" and chat.btn_call.isEnabled() and chat._call_window is None
    assert started == [1, 0]                                                     # audio dihentikan saat selesai
    chat._append_message.assert_called_with("PEER1", "System", "text", "Voice call · 01:15", is_me=False)


def test_incoming_call_shows_the_window_and_a_toast_and_buttons_answer(chat):
    chat._handle_call_event(_event("incoming"))
    assert chat._call_window.state == "incoming" and chat._call_window.lbl_name.text() == "Alice"
    assert chat.shown["toasts"][0]["message"] == "Incoming voice call" and chat.shown["toasts"][0]["target_id"] == "PEER1"
    assert not chat.btn_call.isEnabled()
    chat._call_window.btn_accept.click()
    chat.net.accept_call.assert_called_once_with("c" * 32)
    chat._call_window.btn_decline.click()
    chat.net.reject_call.assert_called_once_with("c" * 32)
    chat._call_window.btn_hangup.click()
    chat.net.hang_up_call.assert_called_once_with("c" * 32)


def test_accepting_without_a_microphone_proceeds_with_warning(chat, monkeypatch):
    from ui.chat.mixins import calls as calls_mixin
    monkeypatch.setattr(calls_mixin, "resolve_device", lambda kind: mock.MagicMock(isNull=lambda: True))
    chat._handle_call_event(_event("incoming"))
    assert not chat._call_window._audio_warning_bar.isHidden()
    assert "without audio" in chat._call_window.lbl_audio_warning.text().lower()
    chat._call_window.btn_accept.click()
    chat.net.accept_call.assert_called_once_with("c" * 32)
    chat.net.reject_call.assert_not_called()


def test_a_network_failure_shows_a_persistent_warning_and_a_history_line(chat):
    chat._handle_call_event(_event("state", state="checking", outgoing=True))
    message = "Call cancelled: the network is not good enough for a call (jitter 45 ms, measured on your side)."
    chat._handle_call_event(_event("ended", reason="network", message=message, warning=True, duration=0,
                                   outgoing=True, silent=False))
    assert chat.btn_call.isEnabled()
    chat._append_message.assert_called_with("PEER1", "System", "text", f"Voice call failed. {message}", is_me=False)


def test_missed_call_is_logged_and_notified(chat):
    chat._handle_call_event(_event("incoming"))
    chat._handle_call_event(_event("ended", reason="missed", message="Missed voice call from Alice.",
                                   warning=False, duration=0, outgoing=False, silent=False))
    chat._append_message.assert_called_with("PEER1", "System", "text", "Missed voice call", is_me=False)
    assert chat.shown["toasts"][-1]["message"] == "Missed voice call"


def test_a_superseded_call_closes_quietly_without_history(chat):
    chat._handle_call_event(_event("state", state="calling", outgoing=True))
    window = chat._call_window
    chat._handle_call_event(_event("ended", reason="superseded", message="", warning=False, duration=0,
                                   outgoing=True, silent=True))
    chat._append_message.assert_not_called()
    assert chat._call_window is None and window._finished


def test_events_for_an_unknown_call_are_ignored(chat):
    chat._handle_call_event(_event("ended", reason="hangup", message="x", warning=False, duration=3,
                                   outgoing=True, silent=False))
    chat._append_message.assert_not_called()


@pytest.mark.parametrize("reason, duration, expected", [
    ("hangup", 0, "Voice call ended"), ("remote_ended", 3725, "Voice call · 1:02:05"),
    ("missed", 0, "Missed voice call"), ("declined", 0, "Voice call declined"),
    ("rejected", 0, "Alice declined the voice call"), ("busy", 0, "Alice was busy"),
    ("no_answer", 0, "Voice call · no answer"), ("cancelled", 0, "Voice call cancelled"),
])
def test_history_lines_for_every_ending(chat, reason, duration, expected):
    event = {"reason": reason, "duration": duration, "name": "Alice", "warning": False}
    assert chat._call_history_line(event) == expected
