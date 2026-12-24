r"""Toast Windows: identitas "Ginkgo" + logo (bukan "Python") dan klik toast yang membuka chat pengirimnya.

Tanpa Windows: winreg, win11toast, dan thread diganti tiruan. Yang TIDAK dijalankan di sini: toast sungguhan, event
Activated dari Windows, dan SetForegroundWindow. Tes memastikan rangkaian logikanya: app_id/icon yang dikirim ke
win11toast, handler klik terdaftar dan diteruskan ke signal, serta percakapan yang dibuka (peer / grup / broadcast).
"""
import threading
import types

import pytest

from utils import notif_helper as nh
from test_explorer_menu import FakeWinreg


class RegWithEx(FakeWinreg):
    KEY_READ = 1
    KEY_WRITE = 2

    def __init__(self):
        super().__init__()
        self.writes = []

    def CreateKeyEx(self, root, path, reserved=0, access=0):
        return self.CreateKey(root, path)

    def SetValueEx(self, key, name, reserved, type_, value):
        self.writes.append((name, value))
        super().SetValueEx(key, name, reserved, type_, value)


class FakeNotification:
    def __init__(self):
        self.callbacks, self.removed = {}, []

    def add_activated(self, fn):
        token = len(self.callbacks) + 1
        self.callbacks[token] = fn
        return token

    def remove_activated(self, token):
        self.removed.append(token)
        self.callbacks.pop(token, None)

    def click(self):
        for fn in list(self.callbacks.values()):
            fn(object(), object())


@pytest.fixture
def toast_env(monkeypatch, tmp_path):
    logo = tmp_path / "icon_logo.png"
    logo.write_bytes(b"png")
    reg = RegWithEx()
    shown = []
    created = []
    played = []

    def fake_notify(title, body, **kwargs):
        shown.append((title, body, kwargs))
        n = FakeNotification()
        created.append(n)
        return n

    monkeypatch.setattr(nh, "winreg", reg)
    monkeypatch.setattr(nh, "_resource_path", lambda rel: str(logo))
    monkeypatch.setattr(nh, "_identity_done", False)
    monkeypatch.setattr(nh, "TOAST_AVAILABLE", True)
    monkeypatch.setattr(nh, "_win11_notify", fake_notify, raising=False)
    monkeypatch.setattr(nh, "_play_system_sound", lambda: played.append("system"))
    monkeypatch.setattr(nh, "_sound_plan", lambda sound: nh._WINDOWS if sound else None)    # default: suara bawaan Windows
    monkeypatch.setattr(nh, "_show_context", lambda: True)
    monkeypatch.setattr(nh, "_click_handler", None)
    monkeypatch.setattr(nh, "_live", [])
    monkeypatch.setattr(nh, "_warned", set())
    monkeypatch.setattr(nh, "_CLICK_TTL", 3600.0)          # timer tidak boleh berjalan selama tes
    monkeypatch.setattr(nh, "TOAST_COOLDOWN_SECONDS", 0.0)
    monkeypatch.setattr(nh, "_last_toast_at", 0.0)

    class SyncThread:                                       # thread toast dijalankan langsung
        def __init__(self, target=None, args=(), daemon=None, **kw):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(nh.threading, "Thread", SyncThread)

    class NoTimer:
        def __init__(self, *a, **k):
            self.daemon = True

        def start(self):
            pass

    monkeypatch.setattr(nh.threading, "Timer", NoTimer)
    return types.SimpleNamespace(reg=reg, shown=shown, created=created, logo=str(logo), played=played)


# ----------------------------------------------------------------------
# identitas

def test_identity_registers_the_name_ginkgo_and_the_logo(toast_env):
    assert nh.ensure_toast_identity() is True
    key = toast_env.reg.keys[nh._AUMID_KEY.lower()]
    assert key["DisplayName"] == "Ginkgo" and key["IconUri"] == toast_env.logo
    assert nh._AUMID_KEY == "Software\\Classes\\AppUserModelId\\GinkgoApp.Chat"


def test_identity_is_written_once_and_only_when_values_differ(toast_env, monkeypatch):
    nh.ensure_toast_identity()
    first = len(toast_env.reg.writes)
    nh.ensure_toast_identity()
    assert len(toast_env.reg.writes) == first                         # sudah selesai di proses ini
    monkeypatch.setattr(nh, "_identity_done", False)
    nh.ensure_toast_identity()
    assert len(toast_env.reg.writes) == first                         # nilai sama: tidak ditulis ulang
    monkeypatch.setattr(nh, "_identity_done", False)
    monkeypatch.setattr(nh, "_resource_path", lambda rel: toast_env.logo)
    toast_env.reg.keys[nh._AUMID_KEY.lower()]["IconUri"] = r"D:\lama\icon.png"      # aplikasi dipindah
    nh.ensure_toast_identity()
    assert toast_env.reg.keys[nh._AUMID_KEY.lower()]["IconUri"] == toast_env.logo


def test_identity_without_registry_or_with_a_failure_never_raises(toast_env, monkeypatch):
    monkeypatch.setattr(nh, "winreg", None)
    assert nh.ensure_toast_identity() is False
    bad = RegWithEx()
    bad.CreateKeyEx = lambda *a, **k: (_ for _ in ()).throw(OSError("denied"))
    monkeypatch.setattr(nh, "winreg", bad)
    assert nh.ensure_toast_identity() is False


# ----------------------------------------------------------------------
# toast

def test_toast_uses_the_ginkgo_app_id_not_the_python_default_and_has_no_body_image_by_default(toast_env):
    nh.show_toast("New message from Rina", "halo", target_id="192.168.1.7")
    title, body, kw = toast_env.shown[0]
    assert (title, body) == ("New message from Rina", "halo")
    assert kw["app_id"] == "GinkgoApp.Chat" and kw["app_id"] != "Python"
    assert "audio" not in kw and kw["duration"] == "short"      # suara bawaan Windows: toast tidak dibisukan
    assert "icon" not in kw                              # logo Ginkgo ada di header (identitas), bukan di samping teks
    assert toast_env.reg.keys[nh._AUMID_KEY.lower()]["IconUri"] == toast_env.logo     # logo header terdaftar
    assert toast_env.reg.keys[nh._AUMID_KEY.lower()]["DisplayName"] == "Ginkgo"       # terdaftar sebelum toast tampil


def test_profile_photo_is_passed_as_the_image_beside_the_text(toast_env, tmp_path):
    photo = tmp_path / "rina.png"
    photo.write_bytes(b"png")
    nh.show_toast("New message from Rina", "halo", target_id="p", icon=str(photo))
    assert toast_env.shown[0][2]["icon"] == str(photo)


def test_missing_photo_file_is_skipped_instead_of_breaking_the_toast(toast_env, tmp_path):
    nh.show_toast("t", "m", target_id="p", icon=str(tmp_path / "hilang.png"))
    assert len(toast_env.shown) == 1 and "icon" not in toast_env.shown[0][2]


# ----------------------------------------------------------------------
# file foto profil

def test_avatar_file_is_content_addressed_and_not_rewritten(monkeypatch, tmp_path):
    monkeypatch.setattr(nh, "_avatar_dir", lambda: str(tmp_path / "av"))
    monkeypatch.setattr(nh, "_avatar_pruned", False)
    a = nh.avatar_file(b"\x89PNG-one")
    b = nh.avatar_file(b"\x89PNG-one")
    c = nh.avatar_file(b"\x89PNG-two")
    assert a == b and a != c and a.endswith(".png")
    assert open(a, "rb").read() == b"\x89PNG-one"
    assert not [f for f in (tmp_path / "av").iterdir() if f.name.endswith(".tmp")]


def test_avatar_file_rejects_empty_and_survives_a_bad_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(nh, "_avatar_pruned", False)
    assert nh.avatar_file(b"") is None
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(nh, "_avatar_dir", lambda: str(blocker / "sub"))
    assert nh.avatar_file(b"data") is None


def test_old_avatar_files_are_pruned_once_per_process(monkeypatch, tmp_path):
    import os
    import time as _t
    folder = tmp_path / "av"
    folder.mkdir()
    old, fresh = folder / "old.png", folder / "fresh.png"
    old.write_bytes(b"x")
    fresh.write_bytes(b"x")
    os.utime(old, (_t.time() - 30 * 24 * 3600,) * 2)
    monkeypatch.setattr(nh, "_avatar_dir", lambda: str(folder))
    monkeypatch.setattr(nh, "_avatar_pruned", False)
    nh.avatar_file(b"new")
    assert not old.exists() and fresh.exists()


def test_clicking_the_toast_calls_the_handler_with_the_conversation_id(toast_env):
    clicked = []
    nh.set_click_handler(clicked.append)
    nh.show_toast("t", "m", target_id="GROUP-ABC123")
    toast_env.created[0].click()
    assert clicked == ["GROUP-ABC123"]


def test_each_toast_keeps_its_own_target(toast_env):
    clicked = []
    nh.set_click_handler(clicked.append)
    nh.show_toast("a", "1", target_id="peer-A")
    nh.show_toast("b", "2", target_id="peer-B")
    toast_env.created[1].click()
    toast_env.created[0].click()
    assert clicked == ["peer-B", "peer-A"]


def test_toast_without_a_target_has_no_click_action(toast_env):
    nh.set_click_handler(lambda t: pytest.fail("must not be called"))
    nh.show_toast("Security Warning", "x")
    assert toast_env.created[0].callbacks == {}


def test_click_handler_errors_and_missing_handler_are_harmless(toast_env):
    def boom(_):
        raise RuntimeError("ui gone")
    nh.set_click_handler(boom)
    nh.show_toast("t", "m", target_id="p")
    toast_env.created[0].click()                      # tidak melempar ke thread Windows
    nh.set_click_handler(None)
    toast_env.created[0].click()


def test_old_win11toast_without_a_toast_object_degrades_to_no_click(toast_env, monkeypatch):
    monkeypatch.setattr(nh, "_win11_notify", lambda *a, **k: None, raising=False)
    nh.show_toast("t", "m", target_id="p")            # tidak crash
    assert "noclick" in nh._warned


def test_handler_is_released_after_the_ttl_and_live_list_is_capped(toast_env, monkeypatch):
    monkeypatch.setattr(nh, "_MAX_LIVE", 3)
    for i in range(5):
        nh.show_toast("t", "m", target_id=f"p{i}")
    assert len(nh._live) == 3
    assert toast_env.created[0].removed and toast_env.created[1].removed       # yang tertua dilepas
    entry = nh._live[0]
    nh._expire(entry)
    assert entry not in nh._live and entry[0].removed


def test_disabled_popup_hidden_or_unavailable_never_call_win11toast(toast_env, monkeypatch):
    nh.show_toast("t", "m", enabled=False, target_id="p")
    nh.show_toast("t", "m", popup=False, target_id="p")
    monkeypatch.setattr(nh, "TOAST_AVAILABLE", False)
    nh.show_toast("t", "m", target_id="p")
    assert toast_env.shown == []


def test_hidden_context_setting_still_applies(toast_env, monkeypatch):
    monkeypatch.setattr(nh, "_show_context", lambda: False)
    nh.show_toast("New message from X", "rahasia", target_id="p")
    assert toast_env.shown[0][1] == nh.HIDDEN_CONTEXT_TEXT


def test_toast_slot_is_released_even_when_the_toast_fails(toast_env, monkeypatch):
    monkeypatch.setattr(nh, "_win11_notify", lambda *a, **k: (_ for _ in ()).throw(OSError("fail")), raising=False)
    for _ in range(6):                                  # > _MAX_TOAST_THREADS: bocor = berhenti menampilkan
        nh.show_toast("t", "m", target_id="p")
    monkeypatch.setattr(nh, "_win11_notify", lambda title, body, **k: toast_env.shown.append(title) or FakeNotification(), raising=False)
    nh.show_toast("ok", "m")
    assert toast_env.shown == ["ok"]


def test_toast_is_rate_limited_to_once_per_5_seconds(toast_env, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(nh, "TOAST_COOLDOWN_SECONDS", 5.0)
    monkeypatch.setattr(nh, "_last_toast_at", 0.0)
    monkeypatch.setattr(nh.time, "monotonic", lambda: clock[0])

    nh.show_toast("t1", "first", target_id="p1")
    clock[0] = 102.0
    nh.show_toast("t2", "flood", target_id="p2")        # dalam 5 detik: dibuang
    clock[0] = 104.9
    nh.show_toast("t3", "still flood", target_id="p3")  # masih < 5 detik: dibuang
    clock[0] = 105.0
    nh.show_toast("t4", "allowed", target_id="p4")      # >= 5 detik: tampil lagi

    assert [t for t, _b, _kw in toast_env.shown] == ["t1", "t4"]
    # popup=False (mis. Quick Reply / Hide Windows Toast) tidak diblokir cooldown toast
    clock[0] = 105.5
    nh.show_toast("t5", "sound only", popup=False)
    assert toast_env.played == ["system"]


# ----------------------------------------------------------------------
# sisi UI: klik toast membuka percakapan

def _mixin():
    pytest.importorskip("PySide6")
    from ui.chat.mixins.net_events import NetEventsMixin
    return NetEventsMixin


class _Window:
    def __init__(self):
        self.calls = []

    def show_chat_page(self):
        self.calls.append("show_chat_page")


def _stub(groups=(), broadcasts=()):
    win = _Window()
    opened = []
    stub = types.SimpleNamespace(
        active_groups={g: {} for g in groups}, active_broadcasts={b: {} for b in broadcasts},
        window=lambda: win,
        _open_chat_with=lambda tid, is_group=False, is_broadcast=False: (win.calls.append("open"), opened.append((tid, is_group, is_broadcast))))
    return stub, win, opened


def test_clicking_a_private_toast_shows_the_chat_page_then_opens_that_peer():
    stub, win, opened = _stub()
    _mixin()._handle_toast_clicked(stub, "192.168.1.7")
    assert win.calls == ["show_chat_page", "open"] and opened == [("192.168.1.7", False, False)]


def test_clicking_a_group_or_broadcast_toast_opens_it_with_the_right_kind():
    stub, win, opened = _stub(groups=["GROUP-AAA"], broadcasts=["BCAST-BBB"])
    mixin = _mixin()
    mixin._handle_toast_clicked(stub, "GROUP-AAA")
    mixin._handle_toast_clicked(stub, "BCAST-BBB")
    mixin._handle_toast_clicked(stub, "BROADCAST-ALL")
    assert opened == [("GROUP-AAA", True, False), ("BCAST-BBB", False, True), ("BROADCAST-ALL", False, True)]


def test_clicking_a_toast_for_a_removed_group_or_broadcast_does_nothing():
    stub, win, opened = _stub()
    mixin = _mixin()
    mixin._handle_toast_clicked(stub, "GROUP-GONE")
    mixin._handle_toast_clicked(stub, "BCAST-GONE")
    assert opened == [] and win.calls == []


def test_window_without_show_chat_page_still_opens_the_chat():
    stub, win, opened = _stub()
    stub.window = lambda: object()
    _mixin()._handle_toast_clicked(stub, "peer")
    assert opened == [("peer", False, False)]


def test_new_message_toast_carries_the_conversation_id(monkeypatch):
    mixin = _mixin()
    from ui.chat.mixins import net_events
    sent = []
    monkeypatch.setattr(net_events.notif_helper, "show_toast", lambda **kw: sent.append(kw))
    monkeypatch.setattr(net_events.notif_helper, "flash_taskbar", lambda *a, **k: None)
    monkeypatch.setattr(net_events.peer_prefs, "get", lambda tid: {"notify": True, "hide_toast": False, "sound": True})
    top = types.SimpleNamespace(isActiveWindow=lambda: False, isMinimized=lambda: False)
    stub = types.SimpleNamespace(window=lambda: top, active_peer_id=None, isVisible=lambda: True,
                                 unread_peers=set(), _refresh_peer_list=lambda *a, **k: None,
                                 _toast_avatar_path=lambda tid: f"AVATAR-{tid}")
    mixin._notify_new_message(stub, "10.0.0.9", "Rina", "halo")
    assert sent[0]["target_id"] == "10.0.0.9" and sent[0]["title"] == "New message from Rina"
    assert sent[0]["icon"] == "AVATAR-10.0.0.9"


def test_signal_bridge_is_connected_and_crosses_threads(monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication      # bukan QCoreApplication: tes lain butuh aplikasi GUI (QPixmap)
    from ui.chat.signals import ChatSignals
    app = QApplication.instance() or QApplication([])
    sig = ChatSignals()
    got = []
    sig.toast_clicked.connect(lambda t: got.append((t, threading.current_thread() is threading.main_thread())))
    monkeypatch.setattr(nh, "_click_handler", None)
    nh.set_click_handler(sig.toast_clicked.emit)
    th = threading.Thread(target=lambda: nh._dispatch_click("peer-1"))
    th.start()
    th.join()
    app.processEvents()
    assert got == [("peer-1", True)]                    # diterima di thread utama, walau dipancarkan dari thread lain


def test_main_window_show_chat_page_switches_page_and_restores_the_window(monkeypatch):
    pytest.importorskip("PySide6")
    from ui import main_window
    calls = []
    monkeypatch.setattr(main_window.notif_helper, "bring_to_front", lambda w: calls.append("front"))
    stub = types.SimpleNamespace(
        _show_from_tray=lambda: calls.append("restore"),
        stack=types.SimpleNamespace(setCurrentWidget=lambda w: calls.append(("page", w))),
        chat_app="CHAT",
        nav_rail=types.SimpleNamespace(set_active=lambda key: calls.append(("nav", key))))
    main_window.MainWindow.show_chat_page(stub)
    assert calls == ["restore", ("page", "CHAT"), ("nav", "lan_chat"), "front"]


# ----------------------------------------------------------------------
# foto profil dari ProfileManager -> PNG untuk toast

@pytest.fixture(scope="module")
def qapp():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _pixmap(color):
    from PySide6.QtGui import QPixmap, QColor
    pm = QPixmap(64, 64)
    pm.fill(QColor(color))
    return pm


def _avatar_stub(peer_pm=None, group_pm=None, boom=False):
    seen = []

    def get_pixmap(pid, size=40):
        seen.append(("peer", pid, size))
        if boom:
            raise RuntimeError("no profile")
        return peer_pm

    profile = types.SimpleNamespace(get_pixmap=get_pixmap,
                                    get_group_pixmap=lambda size=40: (seen.append(("group", size)) or group_pm))
    return types.SimpleNamespace(profile=profile), seen


def test_private_toast_image_is_the_peer_profile_photo_as_a_png(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(nh, "_avatar_dir", lambda: str(tmp_path / "av"))
    mixin = _mixin()
    stub, seen = _avatar_stub(peer_pm=_pixmap("red"))
    path = mixin._toast_avatar_path(stub, "192.168.1.7")
    assert path and open(path, "rb").read(8) == b"\x89PNG\r\n\x1a\n"
    assert seen == [("peer", "192.168.1.7", 128)]
    assert mixin._toast_avatar_path(stub, "192.168.1.7") == path                       # foto sama = file sama
    other, _ = _avatar_stub(peer_pm=_pixmap("blue"))
    assert mixin._toast_avatar_path(other, "192.168.1.7") != path                      # foto diganti = file baru


def test_group_toast_image_is_the_group_picture_and_broadcast_has_none(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(nh, "_avatar_dir", lambda: str(tmp_path / "av"))
    mixin = _mixin()
    stub, seen = _avatar_stub(group_pm=_pixmap("green"))
    assert mixin._toast_avatar_path(stub, "GROUP-ABC")
    assert seen == [("group", 128)]
    assert mixin._toast_avatar_path(stub, "BROADCAST-ALL") is None
    assert mixin._toast_avatar_path(stub, "BCAST-XYZ") is None
    none_stub, _ = _avatar_stub(group_pm=None)
    assert mixin._toast_avatar_path(none_stub, "GROUP-ABC") is None


def test_avatar_failures_never_break_the_toast(qapp):
    from PySide6.QtGui import QPixmap
    mixin = _mixin()
    boom, _ = _avatar_stub(boom=True)
    assert mixin._toast_avatar_path(boom, "peer") is None
    null, _ = _avatar_stub(peer_pm=QPixmap())
    assert mixin._toast_avatar_path(null, "peer") is None
