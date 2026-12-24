"""Tests for redesigned PeerProfileDialog, PeerGalleryWidget virtualization,
peer_prefs quick_reply/note persistence, and Quick Reply per-peer gating."""
import os
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from ui.chat import peer_prefs, quick_reply, thumbnails
from ui.chat.dialogs import PeerProfileDialog, format_first_name_title
from ui.chat.mixins.net_events import NetEventsMixin
from ui.chat.peer_gallery import (
    GALLERY_COLS,
    GalleryItem,
    PeerGalleryWidget,
    collect_peer_gallery_items,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _clean_quick_reply_windows(qapp):
    yield
    quick_reply.close_all_quick_replies()
    qapp.processEvents()


def _make_avatar(size: int = 96) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(QColor("#336699"))
    return pm


# ----------------------------------------------------------------------
# 1. First name truncation helper

def test_format_first_name_title():
    assert format_first_name_title("Laura", "Profile") == "Laura Profile"
    assert format_first_name_title("Laura Smith", "Gallery") == "Laura Gallery"
    assert format_first_name_title("Shilashirumanika", "Profile") == "Shilashi... Profile"
    assert format_first_name_title("Shilashirumanika Devi", "Gallery") == "Shilashi... Gallery"
    assert format_first_name_title("   ", "Profile") == "Peer Profile"


# ----------------------------------------------------------------------
# 2. peer_prefs quick_reply + encrypted local note persistence

def test_peer_prefs_quick_reply_and_note_persistence(tmp_path, monkeypatch):
    prefs_file = str(tmp_path / "peer_prefs.json")
    monkeypatch.setattr(peer_prefs, "PREFS_FILE", prefs_file)
    monkeypatch.setattr(peer_prefs, "_cache", None)

    defaults = peer_prefs.get("PEER-1")
    assert defaults == {
        "notify": True,
        "hide_toast": False,
        "sound": True,
        "quick_reply": True,
        "note": "",
    }

    peer_prefs.set_pref("PEER-1", "quick_reply", False)
    peer_prefs.set_pref("PEER-1", "note", "Meet at 3pm\r\nRoom B")

    # Force reload from encrypted disk
    monkeypatch.setattr(peer_prefs, "_cache", None)
    loaded = peer_prefs.get("PEER-1")
    assert loaded["quick_reply"] is False
    assert loaded["note"] == "Meet at 3pm\nRoom B"

    # Length cap enforced
    peer_prefs.set_pref("PEER-1", "note", "x" * (peer_prefs.MAX_NOTE_LEN + 250))
    assert len(peer_prefs.get("PEER-1")["note"]) == peer_prefs.MAX_NOTE_LEN

    # Returning all values to default cleans up entry
    peer_prefs.set_pref("PEER-1", "quick_reply", True)
    peer_prefs.set_pref("PEER-1", "note", "")
    monkeypatch.setattr(peer_prefs, "_cache", None)
    assert peer_prefs.get("PEER-1") == defaults


# ----------------------------------------------------------------------
# 3. PeerProfileDialog layout, checkboxes, Settings sync, note, exit button

def test_peer_profile_dialog_controls_and_settings_sync(qapp):
    host = QWidget()
    host.resize(900, 620)
    host.show()
    qapp.processEvents()

    changes = []
    long_full_name = "Shilashirumanika Alexandra Bartholomew Constantinopolis"
    dlg = PeerProfileDialog(
        host,
        long_full_name,
        _make_avatar(),
        show_notification=True,
        hide_toast=False,
        notification_sound=True,
        on_change=lambda k, v: changes.append((k, v)),
        global_off=False,
        security_status={
            "ed25519": True,
            "forward_secrecy": False,
            "fs_bypass": True,
            "e2e_ip_id": True,
        },
        quick_reply=True,
        quick_reply_off=False,
        note="Existing private note",
    )

    assert dlg.profile_title_label.text() == "Shilashi... Profile"
    assert dlg.gallery_title_label.text() == "Shilashi... Gallery"
    assert not dlg.btn_close.icon().isNull()
    assert dlg.name_label.text() != long_full_name
    assert dlg.name_label.text().endswith("…") or dlg.name_label.text().endswith("...")
    assert long_full_name in dlg.name_label.toolTip()

    labels = [lbl.text() for lbl in dlg.findChildren(QLabel)]
    assert {"Ed25519", "Ephemeral Key", "IPID Config", "Verified", "Allowed"} <= set(labels)

    # Checkboxes default checked (Notification Toast is positive polarity of hide_toast)
    assert dlg.chk_show.isChecked() is True
    assert dlg.chk_toast.isChecked() is True
    assert dlg.chk_sound.isChecked() is True
    assert dlg.chk_quick_reply.isChecked() is True

    # Unchecking Notification does NOT disable other checkboxes
    dlg.chk_show.setChecked(False)
    assert dlg.chk_toast.isEnabled() is True
    assert dlg.chk_sound.isEnabled() is True
    assert dlg.chk_quick_reply.isEnabled() is True

    # Unchecking Notification Toast saves hide_toast=True
    dlg.chk_toast.setChecked(False)
    dlg.chk_quick_reply.setChecked(False)
    assert ("notify", False) in changes
    assert ("hide_toast", True) in changes
    assert ("quick_reply", False) in changes

    # Note placeholder & flush on close
    assert dlg.note_edit.placeholderText() == "Note, only for you"
    assert dlg.note_edit.toPlainText() == "Existing private note"
    dlg.note_edit.setPlainText("Updated personal note")
    dlg._finish(False)
    assert ("note", "Updated personal note") in changes
    dlg.close()


def test_peer_profile_dialog_disables_from_settings_independently(qapp):
    host = QWidget()
    host.resize(900, 620)

    # Global notification OFF, Quick Reply ON -> 3 notification boxes disabled, Quick Reply enabled
    dlg1 = PeerProfileDialog(
        host, "Laura", _make_avatar(),
        True, False, True, on_change=lambda k, v: None,
        global_off=True, quick_reply=True, quick_reply_off=False,
    )
    assert dlg1.chk_show.isEnabled() is False
    assert dlg1.chk_toast.isEnabled() is False
    assert dlg1.chk_sound.isEnabled() is False
    assert dlg1.chk_quick_reply.isEnabled() is True
    dlg1.close()

    # Global notification ON, Quick Reply OFF -> 3 notification boxes enabled, Quick Reply disabled
    dlg2 = PeerProfileDialog(
        host, "Laura", _make_avatar(),
        True, False, True, on_change=lambda k, v: None,
        global_off=False, quick_reply=True, quick_reply_off=True,
    )
    assert dlg2.chk_show.isEnabled() is True
    assert dlg2.chk_toast.isEnabled() is True
    assert dlg2.chk_sound.isEnabled() is True
    assert dlg2.chk_quick_reply.isEnabled() is False
    dlg2.close()


# ----------------------------------------------------------------------
# 4. Per-peer Quick Reply gating in NetEventsMixin

def test_net_events_respects_per_peer_quick_reply_pref(qapp, monkeypatch):
    from ui.chat.mixins import net_events

    sent_toasts = []
    opened_chats = []
    win_calls = []
    top = types.SimpleNamespace(
        isActiveWindow=lambda: False,
        isMinimized=lambda: False,
        show_chat_page=lambda: win_calls.append("show"),
    )
    pm = _make_avatar(36)
    stub = types.SimpleNamespace(
        window=lambda: top,
        active_peer_id=None,
        isVisible=lambda: True,
        unread_peers=set(),
        last_notified={},
        active_groups={},
        active_broadcasts={},
        history=types.SimpleNamespace(cached_messages=lambda tid: [{"is_me": False, "type": "text", "content": "hi"}]),
        _refresh_peer_list=lambda *a, **k: None,
        _toast_avatar_path=lambda tid: None,
        _deliver_text=lambda pid, txt, rep: None,
        _open_chat_with=lambda tid, is_group=False, is_broadcast=False: opened_chats.append(tid),
        net=types.SimpleNamespace(get_peers=lambda: {"ALICE": {"username": "Alice", "ip": "192.168.1.10"}}),
        profile=types.SimpleNamespace(get_pixmap=lambda pid, size=36: pm),
    )
    stub._open_quick_reply_for = types.MethodType(NetEventsMixin._open_quick_reply_for, stub)

    monkeypatch.setattr(net_events.notif_helper, "show_toast", lambda **kw: sent_toasts.append(kw))
    monkeypatch.setattr(net_events.notif_helper, "flash_taskbar", lambda *a, **k: None)
    monkeypatch.setattr(net_events.configreader, "notification_enabled", True)
    monkeypatch.setattr(net_events.configreader, "get_show_notification_context", lambda: True)
    monkeypatch.setattr(
        net_events.peer_prefs, "get",
        lambda tid: {"notify": True, "hide_toast": False, "sound": True, "quick_reply": False, "note": ""},
    )

    # Mode always -> quick_reply=False for peer blocks Quick Reply popup and keeps normal toast
    monkeypatch.setattr(net_events.configreader, "quick_reply_mode", "always")
    NetEventsMixin._notify_new_message(stub, "ALICE", "Alice", "hello", urgent=True)
    assert "ALICE" not in quick_reply._open_windows
    assert sent_toasts[-1]["popup"] is True

    # Mode toast -> clicking toast opens main chat instead of Quick Reply when peer quick_reply=False
    monkeypatch.setattr(net_events.configreader, "quick_reply_mode", "toast")
    NetEventsMixin._handle_toast_clicked(stub, "ALICE")
    assert "ALICE" not in quick_reply._open_windows
    assert opened_chats == ["ALICE"]
    assert win_calls == ["show"]


# ----------------------------------------------------------------------
# 5. Gallery item filtering, ordering, virtualization (+1 row buffer), and clicks

def test_collect_peer_gallery_items_filtering_and_newest_first():
    messages = [
        {"type": "text", "content": "hello", "is_me": True},
        {"type": "image", "content": r"C:\old.png", "file_name": "old.png", "is_me": True},
        {"type": "file", "content": r"C:\voice.wav", "file_name": "voice.wav", "is_voice": True, "is_me": False, "file_state": "done"},
        {"type": "file", "content": r"C:\clip.mp4", "file_name": "clip.mp4", "is_me": False, "file_state": "done"},
        {"type": "file", "content": r"C:\rejected.pdf", "file_name": "rejected.pdf", "is_me": False, "file_state": "rejected"},
        {"type": "file", "content": r"C:\docs", "file_name": "docs", "is_folder": True, "is_me": True, "file_state": "done"},
        {"type": "file", "content": r"C:\report.pdf", "file_name": "report.pdf", "is_me": False, "file_state": "done"},
        {"type": "poll", "poll": {"id": "p1"}, "is_me": True},
    ]
    items = collect_peer_gallery_items(messages)
    assert [(it.kind, it.name) for it in items] == [
        ("file", "report.pdf"),
        ("folder", "docs"),
        ("video", "clip.mp4"),
        ("image", "old.png"),
    ]


def test_peer_gallery_virtualizes_visible_plus_one_row_and_renders_tiles(qapp, tmp_path, monkeypatch):
    # Buat 1 gambar asli kecil & 59 file/video/folder dummy (60 item = 20 baris x 3 kolom)
    img_path = str(tmp_path / "photo_0.png")
    src = QImage(320, 240, QImage.Format.Format_ARGB32)
    src.fill(QColor("#2a6f97"))
    assert src.save(img_path, "PNG")

    # Pastikan video thumbnail tidak memanggil Shell untuk path dummy
    monkeypatch.setattr(thumbnails, "load_video_thumbnail_image", lambda p, phys_px=180: None)

    items = [GalleryItem(kind="image", path=img_path, name="photo_0.png", ext="PNG")]
    items.append(GalleryItem(kind="video", path=str(tmp_path / "movie.mp4"), name="movie.mp4", ext="MP4"))
    items.append(GalleryItem(kind="folder", path=str(tmp_path / "MyFolder"), name="MyFolder", ext=""))
    for i in range(3, 60):
        items.append(GalleryItem(kind="file", path=str(tmp_path / f"doc_{i}.pdf"), name=f"doc_{i}.pdf", ext="PDF"))

    clicked = []
    gallery = PeerGalleryWidget(items)
    gallery.item_clicked.connect(clicked.append)
    gallery.resize(390, 260)
    gallery.show()
    qapp.processEvents()

    # Tunggu sebentar agar worker thumbnail untuk photo_0 selesai
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        qapp.processEvents()
        tile0 = gallery._mounted.get(0)
        if tile0 is not None and tile0._pixmap is not None:
            break
        time.sleep(0.02)

    try:
        # Di awal scroll=0: hanya sebagian kecil dari 60 item yang di-mount (visible + 1 row bawah)
        start_r, end_r = gallery.rendered_row_range()
        assert start_r == 0
        assert end_r < 8
        assert len(gallery.mounted_indices()) == (end_r - start_r + 1) * GALLERY_COLS
        assert len(gallery.mounted_indices()) < len(items)
        assert gallery._mounted[0]._pixmap is not None

        # Smoke-test paint unhovered & hovered (gradient + nama file) untuk semua tipe tile
        for idx in (0, 1, 2, 3):
            t = gallery._mounted[idx]
            t._hovered = False
            assert not t.grab().isNull()
            t._hovered = True
            assert not t.grab().isNull()

        # Klik tile memancarkan item_clicked
        gallery._mounted[0].clicked.emit(items[0])
        assert clicked == [items[0]]

        # Scroll ke tengah: baris atas lama dilepas, hanya visible ± 1 baris yang tetap terpasang
        sb = gallery.scroll_area().verticalScrollBar()
        sb.setValue(sb.maximum() // 2)
        qapp.processEvents()

        mid_start, mid_end = gallery.rendered_row_range()
        assert mid_start > 0
        assert 0 not in gallery.mounted_indices()
        assert mid_start * GALLERY_COLS in gallery.mounted_indices()
        assert len(gallery.mounted_indices()) <= (mid_end - mid_start + 1) * GALLERY_COLS
    finally:
        gallery.shutdown()
        gallery.close()
