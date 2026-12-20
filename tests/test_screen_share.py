"""Tests for native C++ screen sharing, E2E 2-way encrypted TCP streams, and CallWindow dual-volume UI."""
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import QApplication

from networking import call_media as media
from networking.call_screen import ScreenInStream, ScreenOutStream
from ui.chat import call_window, screen_native
from ui.chat.call_audio import CallAudio, ScreenAudioPlayer
from ui.chat.call_window import CallWindow, VIDEO_MIN_SIZE, WINDOW_SIZE
from ui.chat.screen_share import ScreenPickerDialog, ScreenVideoCanvas


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ----------------------------------------------------------------------
# 1. Native C++ extension (_screen_share_native)

def test_native_module_monitors_and_h264_jpeg_roundtrip():
    assert screen_native.is_available(), "_screen_share_native.pyd should be built"
    from ui.chat import _screen_share_native as native

    mons = screen_native.list_monitors()
    assert isinstance(mons, list)
    if mons:
        assert {"index", "width", "height", "is_primary"} <= set(mons[0].keys())

    w, h = 128, 128
    bgra = bytes([40, 140, 220, 255]) * (w * h)

    # H.264 MFT roundtrip (or WIC JPEG fallback if Windows N)
    enc_h264 = native.encode_test_frame(w, h, bgra, native.CODEC_H264, 1500, 30)
    assert enc_h264 is not None and len(enc_h264[2]) > 0
    dec1 = screen_native.ScreenDecoder(enc_h264[0])
    try:
        out1 = None
        for _ in range(3):
            out1 = dec1.decode(enc_h264[2])
            if out1 is not None:
                break
        assert out1 is not None
        assert out1[0] == w and out1[1] == h and len(out1[2]) == w * h * 4
    finally:
        dec1.close()

    # WIC JPEG roundtrip explicitly
    enc_jpg = native.encode_test_frame(w, h, bgra, native.CODEC_JPEG, 1500, 15)
    assert enc_jpg is not None and enc_jpg[0] == native.CODEC_JPEG and len(enc_jpg[2]) > 0
    dec2 = screen_native.ScreenDecoder(native.CODEC_JPEG)
    try:
        out2 = dec2.decode(enc_jpg[2])
        assert out2 is not None
        assert out2[0] == w and out2[1] == h and len(out2[2]) == w * h * 4
    finally:
        dec2.close()


# ----------------------------------------------------------------------
# 2. E2E ScreenCipher domain separation, uniqueness, anti-tamper, anti-replay

def test_screen_cipher_domain_separation_and_security():
    priv_a, pub_a = media.ephemeral_keypair()
    priv_b, pub_b = media.ephemeral_keypair()
    secret_a = media.exchange_secret(priv_a, pub_b)
    secret_b = media.exchange_secret(priv_b, pub_a)
    assert secret_a == secret_b

    cid = media.new_call_id()
    sid1 = media.new_stream_id()
    sid2 = media.new_stream_id()

    tx_ab = media.derive_screen_cipher(secret_a, cid, sid1, "ALICE", "BOB", sender_is_caller=True)
    rx_ab = media.derive_screen_cipher(secret_b, cid, sid1, "ALICE", "BOB", sender_is_caller=True)
    tx_ba = media.derive_screen_cipher(secret_b, cid, sid1, "ALICE", "BOB", sender_is_caller=False)
    rx_other_session = media.derive_screen_cipher(secret_b, cid, sid2, "ALICE", "BOB", sender_is_caller=True)

    wire = tx_ab.seal_frame(media.SCREEN_KIND_H264, media.SCREEN_FLAG_KEYFRAME, 1280, 720, b"idr-bytes")
    body = wire[4:]

    # Wrong direction cannot decrypt
    with pytest.raises(media.AuthFailed):
        tx_ba.open_frame(body)
    # Different stream_id session cannot decrypt
    with pytest.raises(media.AuthFailed):
        rx_other_session.open_frame(body)
    # Tampered AAD width byte fails authentication
    tampered = bytearray(body)
    tampered[2] ^= 0x01
    with pytest.raises(media.AuthFailed):
        rx_ab.open_frame(bytes(tampered))

    # Valid decrypt succeeds and increments strict sequence
    kind, flags, w, h, seq, payload = rx_ab.open_frame(body)
    assert (kind, flags, w, h, seq, payload) == (
        media.SCREEN_KIND_H264, media.SCREEN_FLAG_KEYFRAME, 1280, 720, 0, b"idr-bytes"
    )
    # Replaying seq=0 is rejected
    with pytest.raises(media.ReplayedPacket):
        rx_ab.open_frame(body)


# ----------------------------------------------------------------------
# 3. Simultaneous 2-way encrypted TCP ScreenOutStream <-> ScreenInStream

def test_two_way_simultaneous_encrypted_screen_streams():
    priv_a, pub_a = media.ephemeral_keypair()
    priv_b, pub_b = media.ephemeral_keypair()
    secret_a = media.exchange_secret(priv_a, pub_b)
    secret_b = media.exchange_secret(priv_b, pub_a)
    cid = media.new_call_id()
    sid_ab = media.new_stream_id()
    sid_ba = media.new_stream_id()

    rx_b_vid, rx_b_aud = [], []
    rx_a_vid, rx_a_aud = [], []
    got_b = threading.Event()
    got_a = threading.Event()

    out_ab = ScreenOutStream("127.0.0.1", media.derive_screen_cipher(secret_a, cid, sid_ab, "A", "B", True), sid_ab)
    out_ba = ScreenOutStream("127.0.0.1", media.derive_screen_cipher(secret_b, cid, sid_ba, "A", "B", False), sid_ba)
    in_ab = ScreenInStream(
        "127.0.0.1", out_ab.port, media.derive_screen_cipher(secret_b, cid, sid_ab, "A", "B", True), sid_ab,
        on_video=lambda *x: (rx_b_vid.append(x), got_b.set()),
        on_audio=lambda *x: rx_b_aud.append(x),
    )
    in_ba = ScreenInStream(
        "127.0.0.1", out_ba.port, media.derive_screen_cipher(secret_a, cid, sid_ba, "A", "B", False), sid_ba,
        on_video=lambda *x: (rx_a_vid.append(x), got_a.set()),
        on_audio=lambda *x: rx_a_aud.append(x),
    )

    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not (out_ab.is_connected and out_ba.is_connected):
            time.sleep(0.02)
        assert out_ab.is_connected and out_ba.is_connected

        out_ab.push_audio(b"\x01\x02" * 40, mono_24k=False)
        out_ab.push_video(media.SCREEN_KIND_H264, media.SCREEN_FLAG_KEYFRAME, 1280, 720, b"frame-from-A")
        out_ba.push_audio(b"\x03\x04" * 40, mono_24k=True)
        out_ba.push_video(media.SCREEN_KIND_JPEG, media.SCREEN_FLAG_KEYFRAME, 640, 360, b"frame-from-B")

        assert got_b.wait(2.0) and got_a.wait(2.0)
        time.sleep(0.05)

        assert rx_b_vid[0] == (media.SCREEN_KIND_H264, media.SCREEN_FLAG_KEYFRAME, 1280, 720, b"frame-from-A")
        assert rx_b_aud[0] == (b"\x01\x02" * 40, 48000, 2)
        assert rx_a_vid[0] == (media.SCREEN_KIND_JPEG, media.SCREEN_FLAG_KEYFRAME, 640, 360, b"frame-from-B")
        assert rx_a_aud[0] == (b"\x03\x04" * 40, 24000, 1)
    finally:
        out_ab.stop()
        out_ba.stop()
        in_ab.stop()
        in_ba.stop()


# ----------------------------------------------------------------------
# 4. CallWindow UI: screen/disable_screen icons, dual sliders, mute video, stop without ending call

def test_call_window_screen_share_icons_dual_sliders_and_2way_controls(qapp, monkeypatch):
    asked_icons = []

    def _fake_icon(name, size, tint=None):
        asked_icons.append(name)
        return None  # simulate screen.png / disable_screen.png not added yet -> text fallback

    monkeypatch.setattr(call_window.icons, "icon", _fake_icon)
    w = CallWindow("Alice")
    try:
        assert "screen" in asked_icons
        assert "disable_screen" in asked_icons

        w.show_active()
        assert w.btn_share.isHidden() is False
        assert w.btn_share.text() == "Share"

        events = []
        w.share_clicked.connect(lambda: events.append("share"))
        w.stop_share_clicked.connect(lambda: events.append("stop_share"))
        w.stop_remote_video_clicked.connect(lambda: events.append("stop_remote"))
        w.call_volume_changed.connect(lambda v: events.append(("call_vol", v)))
        w.video_volume_changed.connect(lambda v: events.append(("video_vol", v)))
        w.video_muted_toggled.connect(lambda m: events.append(("video_mute", m)))
        w.local_share_audio_muted_toggled.connect(lambda m: events.append(("local_audio_mute", m)))
        w.hangup_clicked.connect(lambda: events.append("hangup"))

        # Clicking share while idle requests starting share
        w.btn_share.click()
        assert "share" in events

        # Local sharing active -> button switches to Stop (disable_screen fallback) & banner appears
        w.set_local_sharing(True, has_audio=True)
        assert w.btn_share.text() == "Stop"
        assert w._local_share_bar.isHidden() is False
        w.btn_mute_local_share_audio.click()
        assert ("local_audio_mute", True) in events

        # Peer also shares simultaneously (2-way) -> window expands & shows dual volume sliders
        w.show_remote_screen(has_audio=True)
        assert w.video_canvas.isHidden() is False
        assert w._audio_mixer_bar.isHidden() is False
        assert w.minimumSize() == VIDEO_MIN_SIZE

        w.slider_call_vol.setValue(140)
        w.slider_video_vol.setValue(55)
        w.btn_mute_video.click()
        assert ("call_vol", 140) in events
        assert ("video_vol", 55) in events
        assert ("video_mute", True) in events

        # Stopping remote video or local share NEVER triggers hangup
        w.btn_stop_remote_video.click()
        assert "stop_remote" in events
        w.btn_share.click()
        assert "stop_share" in events
        assert "hangup" not in events

        # Hiding remote screen collapses back to compact voice window while keeping call active
        w.hide_remote_screen()
        assert w.video_canvas.isHidden() is True
        assert w.size() == WINDOW_SIZE
        assert w.state == "active"

        # Submit a BGRA frame to ScreenVideoCanvas and verify paint smoke test
        w.show_remote_screen(has_audio=False)
        w.video_canvas.submit_bgra(64, 64, bytes([10, 90, 200, 255]) * (64 * 64))
        qapp.processEvents()
        assert not w.video_canvas.grab().isNull()
    finally:
        w._finished = True
        w.close()


def test_screen_picker_dialog_and_audio_volume_controls(qapp):
    monitors = [
        {"index": 0, "name": r"\\.\DISPLAY1", "width": 1920, "height": 1080, "is_primary": True},
        {"index": 1, "name": r"\\.\DISPLAY2", "width": 2560, "height": 1440, "is_primary": False},
    ]
    dlg = ScreenPickerDialog(monitors)
    try:
        sel0 = dlg.selection()
        assert sel0["monitor_index"] == 0 and sel0["share_audio"] is True
        dlg._select_monitor(1)
        dlg.combo_preset.setCurrentIndex(1)  # Sharp 1080p
        dlg.chk_audio.setChecked(False)
        sel1 = dlg.selection()
        assert sel1["monitor_index"] == 1
        assert sel1["max_width"] == 1920 and sel1["max_height"] == 1080
        assert sel1["share_audio"] is False
    finally:
        dlg.close()

    # CallAudio and ScreenAudioPlayer maintain independent volume states
    ca = CallAudio(lambda f: None, lambda: b"\x00" * media.FRAME_BYTES)
    ca.set_speaker_volume(165)
    assert ca._current_speaker_volume() == 165

    sp = ScreenAudioPlayer()
    sp.set_volume(42)
    sp.set_muted(True)
    assert sp._volume == 42 and sp._muted is True
