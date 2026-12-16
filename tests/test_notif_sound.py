r"""Suara notifikasi: pustaka file suara (utils/notif_sound.py), pemilihan suara di notif_helper,
pemutar Qt (ui/sound_player.py) dan bagian Settings (saklar, dropdown dengan tanda silang, tombol Import).

Tanpa Windows: winsound dan win11toast diganti tiruan. Yang TIDAK dijalankan di sini: suara sungguhan yang
keluar dari speaker, suara bawaan Windows (alias PlaySound dan suara toast), toast sungguhan, dan jendela
File Explorer asli (dialog pilih file diganti tiruan). Bagian itu perlu dicoba tangan di Windows.
"""
import math
import os
import struct
import threading
import types
import wave

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")      # sebelum PySide6 diimpor (tes lain memakai cara yang sama)

from config import reader as configreader
from data import userdata
from utils import notif_helper as nh
from utils import notif_sound

_REAL_SOUND_PLAN = nh._sound_plan          # diambil sebelum fixture di test_toast_click menggantinya


# ----------------------------------------------------------------------
# alat bantu

def make_wav(path, seconds, rate=8000):
    frames = b"".join(struct.pack("<h", int(8000 * math.sin(i / 10))) for i in range(int(rate * seconds)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return str(path)


@pytest.fixture
def sound_env(tmp_path, monkeypatch):
    """Folder suara sementara dan config yang dikembalikan sesudah tes (tanpa menulis config.conf)."""
    folder = tmp_path / "notification_sounds"
    folder.mkdir()
    monkeypatch.setattr(userdata, "NOTIF_SOUND_DIR", str(folder))
    monkeypatch.setattr(configreader, "save_config", lambda: None)
    cfg = configreader.config
    had_section = cfg.has_section("notification")
    if not had_section:
        cfg.add_section("notification")
    saved = {k: cfg.get("notification", k, fallback=None) for k in ("sound_enabled", "sound_choice")}
    for k in saved:
        cfg.remove_option("notification", k)
    notif_sound._warned_missing.clear()
    logged = []
    monkeypatch.setattr(userdata, "log", lambda msg, *a, **k: logged.append(msg))
    yield types.SimpleNamespace(dir=folder, tmp=tmp_path, logged=logged)
    for k, v in saved.items():
        cfg.remove_option("notification", k)
        if v is not None:
            cfg.set("notification", k, v)
    notif_sound._warned_missing.clear()


# ----------------------------------------------------------------------
# config

def test_defaults_are_sound_on_and_windows_default(sound_env):
    assert configreader.get_notification_sound_enabled() is True
    assert configreader.get_notification_sound_choice() == "windows"


def test_config_roundtrip(sound_env):
    configreader.set_notification_sound_enabled(False)
    configreader.set_notification_sound_choice("ding.mp3")
    assert configreader.get_notification_sound_enabled() is False
    assert configreader.get_notification_sound_choice() == "ding.mp3"
    configreader.set_notification_sound_choice("")
    assert configreader.get_notification_sound_choice() == "windows"


def test_failed_save_restores_the_previous_value_and_raises(sound_env, monkeypatch):
    configreader.set_notification_sound_choice("a.wav")

    def boom():
        raise OSError("disk full")
    monkeypatch.setattr(configreader, "save_config", boom)
    with pytest.raises(OSError):
        configreader.set_notification_sound_choice("b.wav")
    with pytest.raises(OSError):
        configreader.set_notification_sound_enabled(False)
    assert configreader.get_notification_sound_choice() == "a.wav"
    assert configreader.get_notification_sound_enabled() is True       # belum pernah diset: kembali ke bawaan


# ----------------------------------------------------------------------
# aturan file

def test_the_rules_match_the_agreed_limits():
    assert notif_sound.MAX_PLAY_MS == 5000 and notif_sound.MAX_IMPORT_MS == 7000
    assert notif_sound.MAX_FILE_BYTES == 5 * 1024 * 1024
    assert ".flac" not in notif_sound.ALLOWED_EXTENSIONS and ".mp3" in notif_sound.ALLOWED_EXTENSIONS


def test_check_source_accepts_a_normal_audio_file(sound_env):
    assert notif_sound.check_source(make_wav(sound_env.tmp / "ok.wav", 1)) is None


@pytest.mark.parametrize("name", ["song.flac", "song.aiff", "song.ape", "song.txt", "noext"])
def test_check_source_rejects_heavy_and_unknown_formats(sound_env, name):
    f = sound_env.tmp / name
    f.write_bytes(b"x" * 100)
    assert "not supported" in notif_sound.check_source(str(f))


def test_check_source_rejects_missing_empty_and_oversized(sound_env):
    assert "could not be found" in notif_sound.check_source(str(sound_env.tmp / "nope.mp3"))
    empty = sound_env.tmp / "empty.mp3"
    empty.write_bytes(b"")
    assert "empty" in notif_sound.check_source(str(empty))
    big = sound_env.tmp / "big.mp3"
    with open(big, "wb") as f:
        f.truncate(notif_sound.MAX_FILE_BYTES + 1)
    assert "maximum is 5 MB" in notif_sound.check_source(str(big))
    edge = sound_env.tmp / "edge.mp3"
    with open(edge, "wb") as f:
        f.truncate(notif_sound.MAX_FILE_BYTES)
    assert notif_sound.check_source(str(edge)) is None             # tepat 5 MB masih boleh


def test_duration_rules_5s_plays_fully_up_to_7s_is_cut_longer_is_rejected():
    assert notif_sound.check_duration(None) and notif_sound.check_duration(0)        # tidak terbaca
    assert notif_sound.check_duration(1000) is None
    assert notif_sound.check_duration(5000) is None and not notif_sound.will_be_trimmed(5000)
    assert notif_sound.check_duration(5001) is None and notif_sound.will_be_trimmed(5001)
    assert notif_sound.check_duration(7000) is None and notif_sound.will_be_trimmed(7000)
    assert "maximum is 7 seconds" in notif_sound.check_duration(7001)


# ----------------------------------------------------------------------
# impor, daftar, hapus

def test_import_copies_the_file_unchanged_into_the_data_folder(sound_env):
    src = make_wav(sound_env.tmp / "Ding Dong.WAV", 1)
    name = notif_sound.import_sound(src)
    copy = sound_env.dir / name
    assert name == "Ding Dong.wav"                                  # ekstensi dikecilkan, nama tetap
    assert copy.read_bytes() == open(src, "rb").read()              # salinan polos: tanpa enkripsi atau konversi
    assert os.path.exists(src)                                      # file asli tidak disentuh
    assert not [f for f in sound_env.dir.iterdir() if f.name.endswith(".tmp")]


def test_importing_the_same_name_twice_keeps_both(sound_env):
    src = make_wav(sound_env.tmp / "bell.wav", 1)
    assert notif_sound.import_sound(src) == "bell.wav"
    assert notif_sound.import_sound(src) == "bell (1).wav"
    assert notif_sound.list_sounds() == ["bell (1).wav", "bell.wav"]


def test_import_rejects_what_check_source_rejects(sound_env):
    f = sound_env.tmp / "x.flac"
    f.write_bytes(b"x")
    with pytest.raises(ValueError):
        notif_sound.import_sound(str(f))
    assert notif_sound.list_sounds() == []


def test_list_ignores_other_files_and_sorts_case_insensitively(sound_env):
    for n in ("b.mp3", "A.wav", "c.txt", "d.tmp", "e.wav.tmp"):
        (sound_env.dir / n).write_bytes(b"x")
    (sound_env.dir / "sub.mp3").mkdir()                             # folder bukan suara
    assert notif_sound.list_sounds() == ["A.wav", "b.mp3"]


@pytest.mark.parametrize("name", ["", "../escape.wav", "sub/x.wav", "..\\x.wav", "x.flac", "..", "hilang.wav"])
def test_sound_path_never_leaves_the_folder(sound_env, name):
    (sound_env.tmp / "escape.wav").write_bytes(b"x")
    assert notif_sound.sound_path(name) is None


def test_delete_removes_only_that_file_and_resets_the_choice_if_selected(sound_env):
    a = notif_sound.import_sound(make_wav(sound_env.tmp / "a.wav", 1))
    b = notif_sound.import_sound(make_wav(sound_env.tmp / "b.wav", 1))
    configreader.set_notification_sound_choice(a)
    assert notif_sound.delete_sound(b) is True
    assert configreader.get_notification_sound_choice() == a        # yang lain tidak ikut berubah
    assert notif_sound.delete_sound(a) is True
    assert configreader.get_notification_sound_choice() == "windows"
    assert notif_sound.list_sounds() == []
    assert notif_sound.delete_sound(a) is False                     # sudah tidak ada


def test_delete_refuses_a_path_outside_the_folder(sound_env):
    outside = sound_env.tmp / "outside.wav"
    outside.write_bytes(b"x")
    assert notif_sound.delete_sound("../outside.wav") is False
    assert outside.exists()


def test_delete_retries_while_windows_still_holds_the_file(sound_env, monkeypatch):
    name = notif_sound.import_sound(make_wav(sound_env.tmp / "held.wav", 1))
    real_remove, calls = os.remove, []

    def flaky(path):
        calls.append(path)
        if len(calls) < 3:
            raise PermissionError("in use")
        real_remove(path)
    monkeypatch.setattr(notif_sound.os, "remove", flaky)
    monkeypatch.setattr(notif_sound.time, "sleep", lambda s: None)
    assert notif_sound.delete_sound(name) is True and len(calls) == 3
    name = notif_sound.import_sound(make_wav(sound_env.tmp / "stuck.wav", 1))
    monkeypatch.setattr(notif_sound.os, "remove", lambda p: (_ for _ in ()).throw(PermissionError("in use")))
    with pytest.raises(PermissionError):
        notif_sound.delete_sound(name)


def test_current_sound_windows_custom_and_missing(sound_env):
    assert notif_sound.current_sound() is None                      # bawaan: Windows
    name = notif_sound.import_sound(make_wav(sound_env.tmp / "pop.wav", 1))
    configreader.set_notification_sound_choice(name)
    assert notif_sound.current_sound() == str(sound_env.dir / name)
    os.remove(sound_env.dir / name)                                 # file hilang dari luar aplikasi
    assert notif_sound.current_sound() is None and notif_sound.current_sound() is None
    assert len([m for m in sound_env.logged if "missing or invalid" in m]) == 1     # dicatat sekali
    configreader.set_notification_sound_choice("..\\..\\evil.wav")  # config diubah dari luar
    assert notif_sound.current_sound() is None


# ----------------------------------------------------------------------
# notif_helper: suara apa yang dipakai

def test_sound_plan_follows_the_global_switch_the_contact_switch_and_the_choice(sound_env):
    assert _REAL_SOUND_PLAN(True) == nh._WINDOWS                    # bawaan: hidup + suara Windows
    assert _REAL_SOUND_PLAN(False) is None                          # per kontak: suara dimatikan
    name = notif_sound.import_sound(make_wav(sound_env.tmp / "pop.wav", 1))
    configreader.set_notification_sound_choice(name)
    assert _REAL_SOUND_PLAN(True) == str(sound_env.dir / name)
    configreader.set_notification_sound_enabled(False)              # saklar global menang atas semuanya
    assert _REAL_SOUND_PLAN(True) is None


@pytest.fixture
def toast_sound(monkeypatch):
    """Toast + suara tiruan; rencana suara diatur tiap tes lewat `plan`."""
    shown, system, custom = [], [], []
    plan = {"value": nh._WINDOWS}
    monkeypatch.setattr(nh, "TOAST_AVAILABLE", True)
    monkeypatch.setattr(nh, "_win11_notify", lambda title, body, **kw: shown.append(kw), raising=False)
    monkeypatch.setattr(nh, "ensure_toast_identity", lambda: True)
    monkeypatch.setattr(nh, "_show_context", lambda: True)
    monkeypatch.setattr(nh, "_play_system_sound", lambda: system.append(1))
    monkeypatch.setattr(nh, "_sound_plan", lambda sound: plan["value"] if sound else None)
    monkeypatch.setattr(nh, "_sound_backend", custom.append)
    monkeypatch.setattr(nh, "_warned", set())

    class Sync:
        def __init__(self, target=None, args=(), daemon=None, **kw):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)
    monkeypatch.setattr(nh.threading, "Thread", Sync)
    return types.SimpleNamespace(shown=shown, system=system, custom=custom, plan=plan)


def test_windows_default_lets_the_toast_carry_its_own_sound(toast_sound):
    nh.show_toast("t", "m")
    assert len(toast_sound.shown) == 1 and "audio" not in toast_sound.shown[0]
    assert toast_sound.system == [] and toast_sound.custom == []


def test_windows_default_without_a_toast_plays_the_system_sound(toast_sound, monkeypatch):
    nh.show_toast("t", "m", popup=False)                            # popup kontak dimatikan
    monkeypatch.setattr(nh, "TOAST_AVAILABLE", False)               # win11toast tidak ada
    nh.show_toast("t", "m")
    monkeypatch.setattr(nh, "TOAST_AVAILABLE", True)
    monkeypatch.setattr(nh, "_toast_slots", threading.BoundedSemaphore(0))   # toast sedang penuh
    nh.show_toast("t", "m")
    assert toast_sound.shown == [] and toast_sound.system == [1, 1, 1]


def test_a_muted_contact_or_a_global_off_switch_means_a_silent_toast(toast_sound):
    nh.show_toast("t", "m", sound=False)
    toast_sound.plan["value"] = None                                # saklar global mati
    nh.show_toast("t", "m")
    assert [kw["audio"] for kw in toast_sound.shown] == [{"silent": "true"}] * 2     # toast tetap muncul, tanpa suara
    assert toast_sound.system == [] and toast_sound.custom == []


def test_custom_sound_silences_the_toast_and_plays_the_file(toast_sound):
    toast_sound.plan["value"] = r"C:\data\notification_sounds\pop.mp3"
    nh.show_toast("t", "m")
    assert toast_sound.shown[0]["audio"] == {"silent": "true"}      # tidak ada dua suara sekaligus
    assert toast_sound.custom == [r"C:\data\notification_sounds\pop.mp3"] and toast_sound.system == []


def test_custom_sound_plays_even_when_the_popup_is_off(toast_sound):
    toast_sound.plan["value"] = "x.mp3"
    nh.show_toast("t", "m", popup=False)
    assert toast_sound.shown == [] and toast_sound.custom == ["x.mp3"]


def test_disabled_notifications_make_no_sound_at_all(toast_sound):
    toast_sound.plan["value"] = "x.mp3"
    nh.show_toast("t", "m", enabled=False)
    assert toast_sound.shown == [] and toast_sound.custom == [] and toast_sound.system == []


def test_custom_sound_without_a_player_falls_back_to_the_windows_sound(toast_sound, monkeypatch):
    toast_sound.plan["value"] = "x.mp3"
    monkeypatch.setattr(nh, "_sound_backend", None)
    nh.show_toast("t", "m", popup=False)
    nh.show_toast("t", "m", popup=False)
    assert toast_sound.system == [1, 1] and "nosoundbackend" in nh._warned      # peringatan hanya sekali


def test_a_failing_player_never_breaks_the_toast(toast_sound, monkeypatch):
    toast_sound.plan["value"] = "x.mp3"

    def boom(path):
        raise RuntimeError("audio device gone")
    monkeypatch.setattr(nh, "_sound_backend", boom)
    nh.show_toast("t", "m")
    assert len(toast_sound.shown) == 1


def test_toast_slot_is_released_after_every_toast_with_the_new_flow(toast_sound):
    for _ in range(10):                                             # > _MAX_TOAST_THREADS
        nh.show_toast("t", "m")
    assert len(toast_sound.shown) == 10


def test_system_sound_tries_the_aliases_in_order_and_skips_overlap(monkeypatch):
    played = []

    class FakeWinsound:
        SND_ALIAS, SND_NODEFAULT = 1, 2

        @staticmethod
        def PlaySound(alias, flags):
            played.append((alias, flags))
            if alias == "SystemNotification":
                raise RuntimeError("Failed to play sound")

    monkeypatch.setattr(nh, "winsound", FakeWinsound, raising=False)
    monkeypatch.setattr(nh, "WINSOUND_AVAILABLE", True)

    class Sync:
        def __init__(self, target=None, args=(), daemon=None, **kw):
            self.target = target

        def start(self):
            self.target()
    monkeypatch.setattr(nh.threading, "Thread", Sync)
    nh._play_system_sound()
    assert [a for a, _ in played] == ["SystemNotification", "Notification.Default"]
    assert all(f == 3 for _, f in played)                           # SND_ALIAS | SND_NODEFAULT: tanpa beep cadangan
    played.clear()
    assert nh._sound_lock.acquire(blocking=False)                   # suara lain sedang berbunyi
    try:
        nh._play_system_sound()
    finally:
        nh._sound_lock.release()
    assert played == []


# ----------------------------------------------------------------------
# Qt: pemutar dan pembaca durasi

pytest.importorskip("PySide6.QtMultimedia")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_probe_reads_the_length_and_rejects_unreadable_files(qapp, tmp_path):
    from ui import sound_player
    assert abs(sound_player.probe_duration_ms(make_wav(tmp_path / "a.wav", 1.0)) - 1000) <= 100
    assert abs(sound_player.probe_duration_ms(make_wav(tmp_path / "b.wav", 6.0)) - 6000) <= 100
    junk = tmp_path / "junk.mp3"
    junk.write_bytes(b"this is not audio" * 100)
    assert sound_player.probe_duration_ms(str(junk)) is None
    assert sound_player.probe_duration_ms(str(tmp_path / "missing.wav")) is None


def test_player_cuts_playback_at_five_seconds_and_does_not_overlap(qapp, monkeypatch):
    from PySide6.QtMultimedia import QMediaPlayer
    from ui.sound_player import NotificationSoundPlayer
    player = NotificationSoundPlayer()
    assert player._cutoff.interval() == notif_sound.MAX_PLAY_MS and player._cutoff.isSingleShot()
    started = []
    monkeypatch.setattr(player, "_play", started.append)
    fake = types.SimpleNamespace(playbackState=lambda: QMediaPlayer.PlaybackState.PlayingState)
    monkeypatch.setattr(player, "_player", fake)
    player._on_request("a.wav")                                     # masih berbunyi: dilewati
    fake.playbackState = lambda: QMediaPlayer.PlaybackState.StoppedState
    player._on_request("b.wav")
    assert started == ["b.wav"]


def test_requests_from_network_threads_are_played_on_the_gui_thread(qapp, monkeypatch):
    from ui.sound_player import NotificationSoundPlayer
    seen = []
    monkeypatch.setattr(NotificationSoundPlayer, "_play",
                        lambda self, path: seen.append((path, threading.current_thread() is threading.main_thread())))
    player = NotificationSoundPlayer()
    t = threading.Thread(target=lambda: player.request("net.wav"))
    t.start()
    t.join()
    qapp.processEvents()
    assert seen == [("net.wav", True)]


def test_preload_loads_once_and_none_clears_it(qapp, tmp_path):
    from ui.sound_player import NotificationSoundPlayer
    player = NotificationSoundPlayer()
    wav = make_wav(tmp_path / "p.wav", 1)
    player.preload(wav)
    assert player._loaded == wav and os.path.normpath(player._player.source().toLocalFile()) == os.path.normpath(wav)
    player.preload(None)
    assert player._loaded == "" and player._player.source().isEmpty()


def test_ensure_player_registers_the_backend_once(qapp, sound_env, monkeypatch):
    from ui import sound_player
    monkeypatch.setattr(sound_player, "_instance", None)
    monkeypatch.setattr(nh, "_sound_backend", None)
    first = sound_player.ensure_player()
    assert first is sound_player.ensure_player()
    assert nh._sound_backend == first.request


# ----------------------------------------------------------------------
# Qt: halaman Settings

@pytest.fixture
def settings(qapp, sound_env, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from ui import sound_player
    from ui.pages import settings as settings_mod
    monkeypatch.setattr(sound_player, "_instance", None)
    monkeypatch.setattr(nh, "_sound_backend", None)
    shown = []
    for kind in ("warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, kind, staticmethod(lambda *a, _k=kind, **k: shown.append((_k, a[2]))))
    played = []
    monkeypatch.setattr(nh, "_play_system_sound", lambda: played.append("windows"))
    page = settings_mod.SettingUI()
    monkeypatch.setattr(page._sound_player, "preview", lambda path: played.append(path))
    page.show()
    qapp.processEvents()
    return types.SimpleNamespace(page=page, mod=settings_mod, msgs=shown, played=played, env=sound_env)


def _pick_file(monkeypatch, settings, path):
    from PySide6.QtWidgets import QFileDialog
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (path, "")))


def test_switch_is_the_first_one_at_the_top_and_defaults_to_on(settings):
    page = settings.page
    assert page.sw_notif_sound.isChecked() is True
    top = lambda w: w.mapTo(page, w.rect().topLeft()).y()            # noqa: E731 - posisi relatif terhadap halaman
    assert top(page.sw_notif_sound) < top(page.sw_close_tray) < top(page.sw_autostart)    # paling atas
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    QTest.mouseClick(page.sw_notif_sound, Qt.MouseButton.LeftButton)       # klik pengguna (setChecked tidak memancarkan sinyal)
    assert page.sw_notif_sound.isChecked() is False
    assert configreader.get_notification_sound_enabled() is False
    QTest.mouseClick(page.sw_notif_sound, Qt.MouseButton.LeftButton)
    assert configreader.get_notification_sound_enabled() is True


def test_switch_shows_the_saved_state_when_the_page_opens(settings, qapp):
    configreader.set_notification_sound_enabled(False)
    settings.page.hide()
    settings.page.show()
    qapp.processEvents()
    assert settings.page.sw_notif_sound.isChecked() is False


def test_dropdown_sits_below_the_ask_me_checkbox_with_the_import_button_to_its_right(settings):
    page = settings.page
    combo, button, ask = page.combo_sound, page.btn_import_sound, page.chk_group_ask
    assert combo.mapTo(page, combo.rect().topLeft()).y() > ask.mapTo(page, ask.rect().bottomLeft()).y() - 1
    assert button.x() > combo.x() + combo.width() - 1
    assert abs(button.y() + button.height() / 2 - (combo.y() + combo.height() / 2)) <= 2   # sebaris
    assert [combo.itemText(i) for i in range(combo.count())] == ["Windows default"]


def test_choosing_a_sound_saves_it_and_plays_a_preview(settings):
    page = settings.page
    name = notif_sound.import_sound(make_wav(settings.env.tmp / "one.wav", 1))
    page._refresh_sound_combo()
    page.combo_sound.setCurrentIndex(page.combo_sound.findData(name))
    page._on_sound_chosen()
    assert configreader.get_notification_sound_choice() == name
    assert settings.played == [str(settings.env.dir / name)]
    page.combo_sound.setCurrentIndex(0)
    page._on_sound_chosen()
    assert configreader.get_notification_sound_choice() == "windows" and settings.played[-1] == "windows"


def test_import_copies_selects_and_previews_the_sound(settings, monkeypatch):
    src = make_wav(settings.env.tmp / "bell.wav", 2)
    _pick_file(monkeypatch, settings, src)
    settings.page._import_sound()
    assert open(settings.env.dir / "bell.wav", "rb").read() == open(src, "rb").read()
    assert configreader.get_notification_sound_choice() == "bell.wav"
    assert settings.page.combo_sound.currentText() == "bell.wav"
    assert settings.played == [str(settings.env.dir / "bell.wav")] and settings.msgs == []


def test_import_of_a_6_second_sound_works_and_says_it_will_be_cut(settings, monkeypatch):
    _pick_file(monkeypatch, settings, make_wav(settings.env.tmp / "six.wav", 6))
    settings.page._import_sound()
    assert notif_sound.list_sounds() == ["six.wav"]
    assert settings.msgs and settings.msgs[0][0] == "information" and "first 5 seconds" in settings.msgs[0][1]


def test_import_of_an_8_second_sound_is_rejected(settings, monkeypatch):
    _pick_file(monkeypatch, settings, make_wav(settings.env.tmp / "long.wav", 8))
    settings.page._import_sound()
    assert notif_sound.list_sounds() == [] and settings.msgs[0][0] == "warning" and "7 seconds" in settings.msgs[0][1]
    assert configreader.get_notification_sound_choice() == "windows"


def test_import_rejects_flac_and_unreadable_audio(settings, monkeypatch):
    flac = settings.env.tmp / "heavy.flac"
    flac.write_bytes(b"fLaC" + b"x" * 100)
    _pick_file(monkeypatch, settings, str(flac))
    settings.page._import_sound()
    junk = settings.env.tmp / "junk.mp3"
    junk.write_bytes(b"not audio" * 100)
    _pick_file(monkeypatch, settings, str(junk))
    settings.page._import_sound()
    assert notif_sound.list_sounds() == []
    assert "not supported" in settings.msgs[0][1] and "could not be read" in settings.msgs[1][1]


def test_cancelling_the_file_dialog_changes_nothing(settings, monkeypatch):
    _pick_file(monkeypatch, settings, "")
    settings.page._import_sound()
    assert notif_sound.list_sounds() == [] and settings.msgs == [] and settings.played == []


def test_delete_cross_removes_the_sound_and_falls_back_to_windows(settings):
    page = settings.page
    name = notif_sound.import_sound(make_wav(settings.env.tmp / "gone.wav", 1))
    configreader.set_notification_sound_choice(name)
    page._refresh_sound_combo()
    page._on_sound_delete(name)
    assert notif_sound.list_sounds() == [] and configreader.get_notification_sound_choice() == "windows"
    assert [page.combo_sound.itemText(i) for i in range(page.combo_sound.count())] == ["Windows default"]
    assert page.combo_sound.currentText() == "Windows default"


def _release(combo, x):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    view = combo.view()
    index = view.model().index(1, 0)
    rect = view.visualRect(index)
    pos = QPointF(x(rect), rect.center().y())
    return QMouseEvent(QEvent.Type.MouseButtonRelease, pos, view.viewport().mapToGlobal(pos),
                       Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)


def test_clicking_the_cross_in_the_list_requests_a_delete_without_selecting(settings, qapp):
    page = settings.page
    name = notif_sound.import_sound(make_wav(settings.env.tmp / "x.wav", 1))
    page._refresh_sound_combo()
    combo, got = page.combo_sound, []
    combo.delete_requested.connect(got.append)
    combo.showPopup()
    qapp.processEvents()
    on_cross = _release(combo, lambda r: r.right() - 10)
    assert combo.eventFilter(combo.view().viewport(), on_cross) is True      # ditelan
    qapp.processEvents()
    assert got == [name] and combo.currentIndex() == 0                       # tidak terpilih
    # klik di bagian nama (bukan tanda silang) dan di item "Windows default" tidak menghapus apa pun
    on_name = _release(combo, lambda r: r.left() + 10)
    assert combo.eventFilter(combo.view().viewport(), on_name) is False
    index0 = combo.view().model().index(0, 0)
    rect0 = combo.view().visualRect(index0)
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    pos = QPointF(rect0.right() - 10, rect0.center().y())
    ev = QMouseEvent(QEvent.Type.MouseButtonRelease, pos, combo.view().viewport().mapToGlobal(pos),
                     Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
    assert combo.eventFilter(combo.view().viewport(), ev) is False
    qapp.processEvents()
    assert got == [name]
    combo.hidePopup()


def test_only_imported_sounds_are_marked_deletable(settings):
    page = settings.page
    notif_sound.import_sound(make_wav(settings.env.tmp / "m.wav", 1))
    page._refresh_sound_combo()
    flags = [page.combo_sound.itemData(i, settings.mod.SOUND_ROLE_CUSTOM) for i in range(page.combo_sound.count())]
    assert flags == [None, True]


def test_without_a_player_import_is_disabled_but_windows_default_still_works(qapp, sound_env, monkeypatch):
    from ui import sound_player
    from ui.pages import settings as settings_mod
    monkeypatch.setattr(sound_player, "ensure_player", lambda: None)
    page = settings_mod.SettingUI()
    assert page.btn_import_sound.isEnabled() is False and page.combo_sound.count() == 1
