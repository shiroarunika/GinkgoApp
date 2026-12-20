"""Regression suite for P1 UI stability, performance, security, and profile photo retry fixes.

Covers:
- Profile photo: silent FileNotFoundError in remove_stale_profile_files + 1x retry_missing_pp_once
- P1.1: peer_search debounce, slider volume/zoom debounce, _load_emoji_groups cache & null screen
- P1.2: thumbnail RAM fast-hit (no QImageReader), VoicePlayer lazy PCM, VoiceRecorder zero-copy,
        ChatInput UNC rejection before os.path.isfile, sound_player WAV header probe & ringtone fallback
- P1.3: configreader global sync, ASCII-only port validation, unread & stop taskbar flash on refocus
- P1.4: composer _peer_ips strict allowlist, fixed group heartbeat verification fail,
        file_request spam suppression, auto-accepted voice note detection, ThemeUI rollback safety,
        checkbox_style rgba parsing, PeerIdentitiesPanel inflight/closing guard, DataUI archive close
"""
import configparser
import os
import struct
import types
import wave
from unittest import mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QMimeData, QPoint, Qt, QUrl                              # noqa: E402
from PySide6.QtGui import QColor, QImage                                            # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget                    # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _write_wav(path, seconds: float = 0.5, rate: int = 16000, amp: int = 2000):
    frames = int(rate * seconds)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack("<h", amp) * frames)
    return path


# ======================================================================
# Profile Photo: silent stale removal + 1x retry when missing

def test_remove_stale_profile_files_ignores_missing_extensions_without_logging(tmp_path, monkeypatch):
    from networking import ft_helpers

    logged = []
    monkeypatch.setattr(ft_helpers, "PEER_PHOTO_DIR", str(tmp_path))
    monkeypatch.setattr(ft_helpers.userdata, "log_ignored", lambda tag, exc: logged.append((tag, exc)))

    keep = tmp_path / f"{ft_helpers.userdata.file_stem_for_id('PEER-X')}.jpg"
    keep.write_bytes(b"jpg-data")
    old_png = tmp_path / f"{ft_helpers.userdata.file_stem_for_id('PEER-X')}.png"
    old_png.write_bytes(b"old-png")

    ft_helpers.remove_stale_profile_files("PEER-X", str(keep))

    assert keep.exists()
    assert not old_png.exists()
    assert logged == []  # missing .jpeg/.webp must NOT spam FileNotFoundError warnings


def test_retry_missing_pp_once_retries_only_once_then_ignores(tmp_path, monkeypatch):
    from networking import ft_profile

    sent = []
    ctx = types.SimpleNamespace(my_id="ME")
    peers = types.SimpleNamespace(reachable_ip=lambda pid: "10.0.0.9" if pid == "PEER-1" else None)
    mgr = ft_profile.ProfilePhotoManager(ctx, peers, lambda *a: None, lambda *a: "done")
    monkeypatch.setattr(mgr, "request_pp", lambda pid: sent.append(pid))
    monkeypatch.setattr(ft_profile, "find_peer_photo", lambda _pid: None)

    try:
        # First attempt when missing -> requests once
        assert mgr.retry_missing_pp_once("PEER-1") is True
        assert sent == ["PEER-1"]

        # Second attempt while still missing -> ignored!
        assert mgr.retry_missing_pp_once("PEER-1") is False
        assert sent == ["PEER-1"]

        # If photo already exists on disk -> does not request
        monkeypatch.setattr(ft_profile, "find_peer_photo", lambda _pid: str(tmp_path / "p.jpg"))
        assert mgr.retry_missing_pp_once("PEER-2") is False
        assert sent == ["PEER-1"]

        # forget_peer resets retry state
        mgr.forget_peer("PEER-1")
        monkeypatch.setattr(ft_profile, "find_peer_photo", lambda _pid: None)
        assert mgr.retry_missing_pp_once("PEER-1") is True
        assert sent == ["PEER-1", "PEER-1"]
    finally:
        mgr.stop()


def test_profile_manager_triggers_missing_photo_callback_once(qapp, monkeypatch):
    from ui.chat import profile as profile_mod

    retried = []
    monkeypatch.setattr(profile_mod, "find_peer_photo", lambda _pid: None)
    pm = profile_mod.ProfileManager(
        my_id_getter=lambda: "ME",
        username_getter=lambda: "Me",
        on_username_changed=lambda _n: None,
        on_missing_photo=lambda pid: retried.append(pid),
    )

    pm.get_pixmap("PEER-MISSING")
    pm.get_pixmap("PEER-MISSING")  # cached fallback -> callback not re-triggered
    assert retried == ["PEER-MISSING"]


# ======================================================================
# P1.1: Search debounce, slider debounce, emoji group cache & null screen

def test_peer_search_typing_uses_debounced_refresh(qapp, monkeypatch):
    import ui.pages.lan_chat as lan_chat

    net = mock.MagicMock()
    net.my_id = "ME"
    net.start.return_value = []
    net.get_peers.return_value = {}
    with mock.patch.object(lan_chat, "LANMessenger", return_value=net):
        ui = lan_chat.LanChatUI("tester")
    try:
        calls = []
        monkeypatch.setattr(ui, "_refresh_peer_list", lambda immediate=False: calls.append(immediate))
        ui.peer_search.setText("alice")
        assert calls == [False]  # NOT truthy string "alice"!
    finally:
        ui.close()
        ui.deleteLater()


def test_audio_and_zoom_sliders_debounce_disk_writes_until_release(qapp, monkeypatch):
    from ui.pages import settings as settings_mod
    from config import reader as configreader

    writes = []
    monkeypatch.setattr(configreader, "set_mic_volume", lambda v: writes.append(("mic", v)))
    monkeypatch.setattr(configreader, "set_speaker_volume", lambda v: writes.append(("spk", v)))
    monkeypatch.setattr(configreader, "set_zoom_level", lambda v: writes.append(("zoom", v)))

    page = settings_mod.SettingUI()
    try:
        # Drag zoom slider across multiple stops -> no synchronous write yet
        page.slider_zoom.setValue(0)
        page.slider_zoom.setValue(1)
        page.slider_zoom.setValue(5)
        assert writes == []
        page.slider_zoom.sliderReleased.emit()
        assert writes == [("zoom", configreader.ZOOM_LEVELS[5])]

        # Audio tab sliders
        page._select_category(3)
        writes.clear()
        for val in (110, 120, 130, 145):
            page.slider_mic_vol.setValue(val)
        assert writes == []
        assert page.lbl_mic_vol.text() == "145%"
        page.slider_mic_vol.sliderReleased.emit()
        assert writes == [("mic", 145)]
    finally:
        page.close()
        page.deleteLater()


def test_emoji_groups_cached_and_tone_popup_handles_none_screen(qapp, monkeypatch):
    from ui.chat import widgets

    widgets._load_emoji_groups.cache_clear()
    g1, t1 = widgets._load_emoji_groups()
    g2, t2 = widgets._load_emoji_groups()
    assert g1 is g2 and t1 is t2
    assert widgets._load_emoji_groups.cache_info().hits == 1

    popup = widgets._TonePopup("👍", {1: "👍🏻"}, 0)
    monkeypatch.setattr(widgets.QGuiApplication, "screenAt", staticmethod(lambda _p: None))
    monkeypatch.setattr(widgets.QGuiApplication, "primaryScreen", staticmethod(lambda: None))
    try:
        popup.popup_at(QPoint(100, 100))
        assert popup.isVisible()
    finally:
        popup.close()
        popup.deleteLater()


# ======================================================================
# P1.2: Thumbnails fast RAM hit, VoicePlayer lazy PCM, ChatInput UNC, sound_player

def test_load_thumbnail_ram_cache_hit_skips_qimagereader(qapp, tmp_path, monkeypatch):
    from ui.chat import thumbnails

    img_path = tmp_path / "photo.png"
    img = QImage(300, 200, QImage.Format.Format_RGB32)
    img.fill(QColor("#2288cc"))
    assert img.save(str(img_path))

    thumbnails._mem.clear()
    thumbnails._mem_fast.clear()
    pm1, sz1 = thumbnails.load_thumbnail(str(img_path), dpr=1.0)
    assert pm1 is not None and sz1 is not None

    # Second load must hit _mem_fast without instantiating QImageReader
    monkeypatch.setattr(
        thumbnails,
        "QImageReader",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("QImageReader must not run on RAM cache hit")),
    )
    pm2, sz2 = thumbnails.load_thumbnail(str(img_path), dpr=1.0)
    assert pm2 is pm1 and sz2 == sz1


def test_voice_player_lazy_loads_pcm_and_recorder_uses_zero_copy_silence_check(qapp, tmp_path):
    pytest.importorskip("PySide6.QtMultimedia")
    from ui.chat.voice import VoicePlayer, VoiceRecorder

    wav = _write_wav(tmp_path / "note.wav", seconds=1.0, amp=1500)
    player = VoicePlayer(str(wav))
    try:
        assert player.playable is True
        assert 950 <= player.duration_ms <= 1050
        assert player._pcm is None  # NOT loaded into RAM during bubble creation!
        assert player._ensure_pcm() is True
        assert len(player._pcm) > 0
    finally:
        player.stop()
        player.deleteLater()

    # VoiceRecorder.finish() silence check works without struct.unpack tuple
    rec = VoiceRecorder()
    reasons = []
    rec.failed.connect(reasons.append)
    rec._pcm = bytearray(b"\x00\x00" * 16000)  # 1s of pure silence
    assert rec.finish() == ""
    assert any("no sound" in r.lower() for r in reasons)


def test_chat_input_rejects_unc_paths_before_isfile(qapp, monkeypatch):
    from ui.chat.chat_input import ChatInput

    probed = []
    real_isfile = os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda p: probed.append(p) or real_isfile(p))

    mime = QMimeData()
    mime.setUrls([QUrl("file://fileserver/share/photo.png")])
    assert ChatInput._image_files(mime) == []
    assert probed == []


def test_sound_player_probes_wav_without_qmediaplayer_and_ringtone_falls_back(qapp, tmp_path, monkeypatch):
    pytest.importorskip("PySide6.QtMultimedia")
    from ui import sound_player

    wav = _write_wav(tmp_path / "chime.wav", seconds=1.5)
    corrupt_wav = tmp_path / "broken.wav"
    corrupt_wav.write_bytes(b"not a real wav")

    # Even if QMediaPlayer is broken/forbidden, WAV probing succeeds purely via header!
    monkeypatch.setattr(
        sound_player,
        "QMediaPlayer",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("QMediaPlayer must not be used for .wav")),
    )
    dur = sound_player.probe_duration_ms(str(wav))
    assert dur is not None and 1450 <= dur <= 1550
    assert sound_player.probe_duration_ms(str(corrupt_wav)) is None

    # Ringtone error fallback
    played = []
    monkeypatch.setattr(sound_player.notif_helper, "play_windows_default_sound", lambda: played.append("win"))
    stub = types.SimpleNamespace(
        _ringing=True,
        _win_timer=types.SimpleNamespace(
            _active=False,
            isActive=lambda: stub._win_timer._active,
            start=lambda: setattr(stub._win_timer, "_active", True),
        ),
    )
    sound_player.CallRingtonePlayer._on_error(stub, None, "codec error")
    assert played == ["win"] and stub._win_timer._active is True


# ======================================================================
# P1.3: configreader global sync, ASCII ports, unread & taskbar stop

def test_configreader_setters_keep_module_globals_in_sync(monkeypatch):
    from config import reader as configreader

    cfg = configparser.ConfigParser()
    monkeypatch.setattr(configreader, "config", cfg)
    monkeypatch.setattr(configreader, "save_config", lambda: None)
    for attr in (
        "notification_enabled",
        "typing_indicator_enabled",
        "group_invite_mode",
        "unc_paste_mode",
        "unc_advanced_detection",
        "quick_reply_mode",
    ):
        monkeypatch.setattr(configreader, attr, getattr(configreader, attr))

    configreader.set_notification_enabled(False)
    assert configreader.notification_enabled is False
    configreader.set_typing_indicator_enabled(False)
    assert configreader.typing_indicator_enabled is False
    configreader.set_group_invite_mode("auto")
    assert configreader.group_invite_mode == "auto"
    configreader.set_unc_paste_mode("always")
    assert configreader.unc_paste_mode == "always"
    configreader.set_unc_advanced_detection(True)
    assert configreader.unc_advanced_detection is True
    configreader.set_quick_reply_mode("urgent")
    assert configreader.quick_reply_mode == "urgent"


def test_network_tab_save_ports_rejects_unicode_superscript_digits(qapp, monkeypatch):
    from ui.pages.settings_tabs.network_tab import NetworkTabMixin

    errors = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda _p, _t, msg: errors.append(msg)))

    stub = types.SimpleNamespace(
        entry_disc=types.SimpleNamespace(text=lambda: "5000²"),
        entry_msg=types.SimpleNamespace(text=lambda: "50001"),
        entry_file=types.SimpleNamespace(text=lambda: "50002"),
    )
    NetworkTabMixin._save_ports_action(stub)
    assert errors == ["All ports must be numbers."]


def test_unread_marks_active_chat_when_unfocused_and_clears_flash_on_focus(qapp, monkeypatch):
    from ui import main_window
    from ui.chat.mixins import net_events

    flashes = []
    monkeypatch.setattr(net_events.notif_helper, "flash_taskbar", lambda _w, stop=False: flashes.append(stop))
    monkeypatch.setattr(net_events.notif_helper, "show_toast", lambda **_kw: None)
    monkeypatch.setattr(net_events.peer_prefs, "get", lambda _tid: {"notify": True, "hide_toast": False, "sound": True})
    monkeypatch.setattr(net_events.configreader, "notification_enabled", True)
    monkeypatch.setattr(net_events.configreader, "quick_reply_mode", "off")
    monkeypatch.setattr(main_window.notif_helper, "flash_taskbar", lambda _w, stop=False: flashes.append(stop))

    top = types.SimpleNamespace(isActiveWindow=lambda: False, isMinimized=lambda: True)
    refreshes = []
    chat_stub = types.SimpleNamespace(
        window=lambda: top,
        active_peer_id="ALICE",
        isVisible=lambda: True,
        unread_peers=set(),
        last_notified={},
        _refresh_peer_list=lambda *a, **k: refreshes.append(True),
        _toast_avatar_path=lambda _tid: None,
    )

    # Message arrives for active_peer_id while minimized -> MUST mark unread & flash
    net_events.NetEventsMixin._notify_new_message(chat_stub, "ALICE", "Alice", "ping")
    assert "ALICE" in chat_stub.unread_peers
    assert flashes == [False]

    # Window regains focus on chat page -> clears unread and stops taskbar flash
    mw_stub = types.SimpleNamespace(
        chat_app=chat_stub,
        stack=types.SimpleNamespace(currentWidget=lambda: chat_stub),
    )
    main_window.MainWindow._mark_active_chat_seen(mw_stub)
    assert "ALICE" not in chat_stub.unread_peers
    assert flashes[-1] is True


# ======================================================================
# P1.4: Security & stability across composer, groups, transfers, theme, checkbox, security, data

def test_composer_peer_ips_uses_public_get_peers_with_strict_allowlist():
    from ui.chat.mixins.composer import ComposerMixin

    peers = {
        "TRUSTED": {"ip": "10.0.0.2", "blocked": False, "is_vpn": False, "key_state": "trusted", "ip_state": "ok"},
        "NONE_KEY": {"ip": "10.0.0.3", "blocked": False, "is_vpn": False, "key_state": None, "ip_state": "ok"},
        "VPN_PEER": {"ip": "10.0.0.4", "blocked": False, "is_vpn": True, "key_state": "trusted", "ip_state": "ok"},
        "EXPIRED": {"ip": "10.0.0.5", "blocked": False, "is_vpn": False, "key_state": "trusted", "ip_state": "expired"},
        "BLOCKED": {"ip": "10.0.0.6", "blocked": True, "is_vpn": False, "key_state": "trusted", "ip_state": "ok"},
    }
    stub = types.SimpleNamespace(net=types.SimpleNamespace(get_peers=lambda: peers))
    assert ComposerMixin._peer_ips(stub) == {"10.0.0.2"}


def test_join_group_does_not_forge_heartbeat_when_verification_fails():
    from ui.chat.mixins.net_events import NetEventsMixin

    stub = types.SimpleNamespace(
        active_groups={},
        net=types.SimpleNamespace(
            my_id="ME",
            groups=types.SimpleNamespace(verify_heartbeat=lambda *_a: False),
            check_groups_now=lambda _gid: None,
        ),
        _peer_name=lambda pid: pid,
        _save_fixed_groups=lambda: None,
        _append_message=lambda *a, **kw: None,
        _refresh_peer_list=lambda: None,
    )
    NetEventsMixin._join_group(
        stub, "GROUP-FIXED", "Team", ["ADMIN", "ME"], "ADMIN",
        group_type="fixed", admin_id="ADMIN", admin_hb_ts=12345.0, admin_hb_sig="forged-sig",
    )
    assert stub.active_groups["GROUP-FIXED"]["admin_hb_ts"] == 0.0
    assert stub.active_groups["GROUP-FIXED"]["admin_hb_sig"] == ""


def test_file_request_unknown_tid_does_not_spam_chat_history_and_auto_voice_sets_flag():
    from ui.chat.mixins.transfers import FileTransferMixin

    appended = []
    stub = types.SimpleNamespace(
        history=types.SimpleNamespace(find_message=lambda *_a, **_kw: None),
        _peer_name=lambda pid: pid,
        _append_message=lambda *a, **kw: appended.append((a, kw)),
        _file_transfers={},
        active_groups={},
    )
    FileTransferMixin._handle_file_request(stub, "PEER1", "random-unknown-tid")
    assert appended == []  # no system message spam in chat history

    # Auto-accepted voice note without initial path still gets is_voice=True
    FileTransferMixin._start_incoming_file(stub, {
        "transfer_id": "vn-1", "peer_id": "PEER1", "name": "voice_1.wav",
        "path": "", "total": 4096, "is_voicenote": True,
    })
    assert len(appended) == 1
    assert appended[0][1]["extra"]["is_voice"] is True


def test_theme_rollback_checkbox_rgba_security_inflight_and_data_archive_close(qapp, tmp_path, monkeypatch):
    from ui.pages.theme import ThemeUI
    from ui.components import checkbox_style
    from ui.pages.security import PeerIdentitiesPanel
    from ui.pages.data import DataUI
    from config import reader as configreader

    # ThemeUI rollback with non-standard theme key must not raise KeyError
    monkeypatch.setattr(configreader, "current_theme", "custom_legacy")
    monkeypatch.setattr(configreader, "save_config", lambda: (_ for _ in ()).throw(OSError("readonly")))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *_a: None))
    theme_stub = types.SimpleNamespace(_active_buttons={"dark": mock.Mock(), "white": mock.Mock()})
    ThemeUI._set_active(theme_stub, "dark")  # no KeyError

    # checkbox_style handles CSS rgba(...) colors properly
    qc = checkbox_style._parse_qcolor("rgba(200, 100, 50, 180)")
    assert qc.isValid() and qc.red() == 200 and qc.green() == 100 and qc.blue() == 50

    # PeerIdentitiesPanel ignores unknown category and prevents overlapping workers per peer
    panel = PeerIdentitiesPanel(
        get_net=lambda: types.SimpleNamespace(
            get_identity_peers=lambda: [{"id": "P1", "name": "Unknown", "category": "weird_future_cat"}],
            verify_peer_secrecy=lambda _pid: True,
        )
    )
    try:
        panel.refresh()  # no KeyError on unknown category
        panel._secrecy_inflight = {"P1"}
        panel._act_verify_secrecy({"id": "P1", "name": "Peer 1"})
        assert not getattr(panel, "_secrecy_workers", set())  # blocked by inflight guard
    finally:
        panel.stop_workers()
        panel.deleteLater()

    # DataUI._confirm_import closes archive if _run_job refuses (busy/closing)
    closed = []
    archive = types.SimpleNamespace(
        info={"chats": 1, "contacts": True, "identity": True, "files": 2, "bytes": 100, "created": "now"},
        stage=lambda: None,
        close=lambda: closed.append(True),
    )
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a, **_kw: QMessageBox.StandardButton.Yes))
    data_stub = types.SimpleNamespace(
        _run_job=lambda *_a, **_kw: False,
        _refresh_pending=lambda: None,
        _offer_restart=lambda: None,
        _show_error=lambda _e: None,
    )
    DataUI._confirm_import(data_stub, archive)
    assert closed == [True]
