"""Unit tests for Voice Note 128kbps PCM, adaptive private presence, activity-driven
presence reset, IP reply presence (15s), and active/idle group check intervals."""
import struct
import time
import wave
from unittest.mock import MagicMock

import pytest

from networking import call_media, groups as groups_mod, presence as presence_mod, sanitize, shared
from networking.context import Callbacks, NodeContext
from networking.file_transfer import FileTransferService
from networking.msg_delivery import DeliveryTracker, Outgoing, PendingAck
from networking.msg_incoming import IncomingRouter
from networking.peers import PeerRegistry


def _write_pcm_wav(path, sample_rate: int, duration_ms: int):
    n_frames = int(sample_rate * duration_ms / 1000)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)


# ======================================================================
# 1. Voice Note PCM 128 kbps (Voice Call untouched at 16 kHz)
# ======================================================================
class TestVoiceNote128Kbps:
    def test_voicenote_is_128kbps_and_call_remains_16khz(self):
        assert sanitize.VOICENOTE_SAMPLE_RATE == 8_000  # 8 kHz * 16-bit * 1 ch = 128 kbps
        assert sanitize.VOICE_SAMPLE_RATE == 16_000     # Voice Call untouched
        assert call_media.FRAME_BYTES == 640            # 20 ms @ 16 kHz 16-bit mono

    def test_voice_ui_constants_and_defaults(self):
        from ui.chat import voice
        assert voice.BYTES_PER_MS == 16  # 8000 * 2 / 1000
        # Default voice_format() stays 16 kHz for CallAudio
        assert voice.voice_format().sampleRate() == 16_000
        assert voice.voice_format(sanitize.VOICENOTE_SAMPLE_RATE).sampleRate() == 8_000

    def test_voicenote_duration_and_rate_support_8khz_and_legacy_16khz(self, tmp_path):
        wav_8k = tmp_path / "vn_8k.wav"
        wav_16k = tmp_path / "vn_16k.wav"
        wav_44k = tmp_path / "vn_44k.wav"
        _write_pcm_wav(wav_8k, 8_000, 2500)
        _write_pcm_wav(wav_16k, 16_000, 1500)
        _write_pcm_wav(wav_44k, 44_100, 1000)

        assert sanitize.voicenote_sample_rate(str(wav_8k)) == 8_000
        assert sanitize.voicenote_duration_ms(str(wav_8k)) == 2500
        assert sanitize.voicenote_sample_rate(str(wav_16k)) == 16_000
        assert sanitize.voicenote_duration_ms(str(wav_16k)) == 1500
        # Unsupported sample rate rejected by voicenote_duration_ms (-1); sample_rate falls back to default
        assert sanitize.voicenote_duration_ms(str(wav_44k)) == -1
        assert sanitize.voicenote_sample_rate(str(wav_44k)) == sanitize.VOICENOTE_SAMPLE_RATE


# ======================================================================
# 2. IP Reply Presence = 15 s & Adaptive Private Presence (10–15 s)
# ======================================================================
class TestAdaptivePrivatePresence:
    def _make_presence(self, tmp_path):
        events = []
        cb = Callbacks(on_peer_status_changed=lambda pid, st: events.append((pid, st)))
        ctx = NodeContext("Me", "my-id", "192.168.1.10", "192.168.1.255", cb)
        ctx.begin()
        peers = PeerRegistry(str(tmp_path / "peers.json"))
        peers.mark_seen("peer-1", "Alice", "192.168.1.20")
        svc = presence_mod.PresenceService(ctx, peers)
        ctx.on_peer_activity = svc.note_activity
        return ctx, peers, svc, events

    def test_ip_reply_presence_interval_is_15s(self):
        assert shared.PRESENCE_INTERVAL == 15
        assert shared.PRESENCE_ACTIVE_MIN_INTERVAL == 10.0
        assert shared.PRESENCE_ACTIVE_MAX_INTERVAL == 15.0

    def test_adaptive_interval_relaxes_from_10s_to_15s(self, tmp_path, monkeypatch):
        ctx, peers, svc, _ = self._make_presence(tmp_path)
        monkeypatch.setattr(svc, "_ping", lambda pid, ip: True)
        monkeypatch.setattr(peers, "save", lambda *a, **kw: None)

        svc._active = "peer-1"
        svc._stable_checks["peer-1"] = 0
        assert svc._active_interval("peer-1") == 10.0

        svc.check_peer("peer-1")  # online -> online (stable = 1)
        assert svc._active_interval("peer-1") == 12.5

        svc.check_peer("peer-1")  # online -> online (stable = 2)
        assert svc._active_interval("peer-1") == 15.0

        # Status change resets back to 10.0s
        monkeypatch.setattr(svc, "_ping", lambda pid, ip: False)
        monkeypatch.setattr(presence_mod, "PRESENCE_RETRY_DELAY", 0.0)
        svc.check_peer("peer-1")  # online -> offline (changed -> stable = 0)
        assert svc._active_interval("peer-1") == 10.0
        ctx.shutdown()

    def test_note_activity_marks_offline_peer_online_and_resets_timer(self, tmp_path, monkeypatch):
        ctx, peers, svc, events = self._make_presence(tmp_path)
        monkeypatch.setattr(peers, "save", lambda *a, **kw: None)

        peers.mark_offline("peer-1")
        assert peers.get("peer-1")["status"] == "offline"
        svc._last_check["peer-1"] = time.monotonic() - 100.0

        ctx.note_peer_activity("peer-1")

        assert peers.get("peer-1")["status"] == "online"
        assert ("peer-1", "online") in events
        assert time.monotonic() - svc._last_check["peer-1"] < 1.0
        ctx.shutdown()

    def test_activity_hooks_cover_message_typing_reaction_ack_and_file_transfer(self, tmp_path):
        noted = []
        cb = Callbacks()
        ctx = NodeContext("Me", "my-id", "192.168.1.10", "192.168.1.255", cb)
        ctx.on_peer_activity = lambda pid, mark_online=True: noted.append((pid, mark_online))
        peers = PeerRegistry(str(tmp_path / "peers.json"))
        peers.mark_seen("peer-1", "Alice", "192.168.1.20")

        # 1) Incoming message, typing, reaction via IncomingRouter
        router = IncomingRouter(
            ctx, peers,
            submit_fn=lambda pool, fn, *a: fn(*a),
            private_pool=None,
            send_ack_fn=lambda *a: None,
            send_pong_fn=lambda *a: None,
            require_signed_fn=lambda: False,
            allow_roaming_fn=lambda: False,
            dedup_config_fn=lambda: (1800.0, 1024),
        )
        router.register_handler("message", lambda p, a: None)
        router.register_handler("typing", lambda p, a: None)
        router.register_handler("reaction", lambda p, a: None)

        router.dispatch({"type": "message", "id": "peer-1", "text": "hi"}, ("192.168.1.20", 1234))
        router.dispatch({"type": "typing", "id": "peer-1", "state": "start"}, ("192.168.1.20", 1234))
        router.dispatch({"type": "reaction", "id": "peer-1", "emoji": "👍"}, ("192.168.1.20", 1234))
        assert len(noted) == 3
        assert all(pid == "peer-1" and mo is True for pid, mo in noted)

        # 2) Outgoing message ACK via DeliveryTracker
        noted.clear()
        tracker = DeliveryTracker(
            ctx, peers,
            submit_fn=lambda pool, fn, *a: True,
            private_pool=None, fanout_pool=None,
            allow_roaming_fn=lambda: False,
            config_fn=lambda: (8.0, 2, 120.0, 15.0, 500),
        )
        item = Outgoing("msg-1", {"type": "message"}, "private")
        tracker.pending_acks[("msg-1", "peer-1")] = PendingAck("192.168.1.20", time.monotonic(), item)
        tracker.on_message_ack({"type": "message_ack", "id": "peer-1", "msg_id": "msg-1"}, ("192.168.1.20", 1234))
        assert noted == [("peer-1", True)]

        # 3) Active file transfer via FileTransferService._emit_progress
        noted.clear()
        fts = FileTransferService(ctx, peers)
        fts._emit_progress(peer_id="peer-1", state="transferring", done=1024, total=4096)
        assert noted == [("peer-1", True)]


# ======================================================================
# 3. Group Check Active (20–30 s) vs Idle (50 s)
# ======================================================================
class TestGroupCheckIntervals:
    def _make_groups(self, tmp_path):
        cb = Callbacks()
        ctx = NodeContext("Me", "my-id", "192.168.1.10", "192.168.1.255", cb)
        ctx.begin()
        peers = PeerRegistry(str(tmp_path / "peers.json"))
        messaging = MagicMock()
        svc = groups_mod.GroupService(ctx, peers, messaging)
        return ctx, svc

    def test_group_check_interval_constants(self):
        assert groups_mod.GROUP_CHECK_ACTIVE_MIN == 20.0
        assert groups_mod.GROUP_CHECK_ACTIVE_MAX == 30.0
        assert groups_mod.GROUP_CHECK_IDLE_INTERVAL == 50.0

    def test_active_vs_idle_group_intervals(self, tmp_path):
        ctx, svc = self._make_groups(tmp_path)
        try:
            now = time.monotonic()
            # Idle group -> 50s
            assert svc.interval_for_group("grp-idle", now=now) == 50.0

            # Opened active group -> 20..30s
            svc.set_active_group("grp-open")
            for _ in range(20):
                iv = svc.interval_for_group("grp-open", now=now)
                assert 20.0 <= iv <= 30.0

            # Group with recent chat activity -> 20..30s
            svc.note_group_activity("grp-recent")
            for _ in range(20):
                iv = svc.interval_for_group("grp-recent", now=now)
                assert 20.0 <= iv <= 30.0

            # After recent window expires -> back to 50s idle
            later = now + groups_mod.GROUP_ACTIVE_RECENT_WINDOW + 1.0
            assert svc.interval_for_group("grp-recent", now=later) == 50.0
        finally:
            svc.stop()
            ctx.shutdown()

    def test_activating_idle_group_pulls_in_schedule(self, tmp_path):
        ctx, svc = self._make_groups(tmp_path)
        try:
            now = time.monotonic()
            snap = {"grp-1": ["my-id", "peer-1"], "grp-2": ["my-id", "peer-2"]}
            svc._due_groups(now, snap)
            # Initially both idle (~now + 50s)
            assert svc._group_next_check["grp-1"] - now >= 49.0
            assert svc._group_next_check["grp-2"] - now >= 49.0

            # Opening grp-1 pulls its schedule into 20..30s while grp-2 stays 50s
            svc.set_active_group("grp-1")
            assert svc._group_next_check["grp-1"] - now <= 31.0
            assert svc._group_next_check["grp-2"] - now >= 49.0
        finally:
            svc.stop()
            ctx.shutdown()


# ======================================================================
# 4. ChatScrollBar Proximity Expand to Left
# ======================================================================
class TestChatScrollBarProximity:
    def test_expands_to_left_near_cursor_and_collapses_away(self):
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QHoverEvent, QPixmap
        from PySide6.QtWidgets import QApplication, QScrollArea, QWidget
        from ui.chat.scroll import ChatScrollBar

        app = QApplication.instance() or QApplication([])
        sa = QScrollArea()
        bar = ChatScrollBar(sa)
        sa.setVerticalScrollBar(bar)
        bar.attach_proximity(sa)
        content = QWidget()
        content.setFixedSize(300, 1200)
        sa.setWidget(content)
        sa.resize(320, 400)
        bar.setRange(0, 800)
        bar.resize(ChatScrollBar.BAR_WIDTH, 400)

        assert bar._expanded is False
        assert bar._handle_width == ChatScrollBar.COLLAPSED_WIDTH

        # Move cursor near right edge (within PROXIMITY_PX = 40)
        near_ev = QHoverEvent(QEvent.Type.HoverMove, QPointF(300.0, 100.0), QPointF(100.0, 100.0))
        bar.eventFilter(sa, near_ev)
        assert bar._expanded is True
        assert bar._anim.endValue() == ChatScrollBar.EXPANDED_WIDTH

        # Render expanded state to pixmap (verifies paintEvent draws cleanly)
        bar._handle_width = ChatScrollBar.EXPANDED_WIDTH
        pm = QPixmap(bar.size())
        bar.render(pm)
        assert not pm.isNull()

        # Move cursor far left -> collapses back
        far_ev = QHoverEvent(QEvent.Type.HoverMove, QPointF(50.0, 100.0), QPointF(300.0, 100.0))
        bar.eventFilter(sa, far_ev)
        assert bar._expanded is False
        assert bar._anim.endValue() == ChatScrollBar.COLLAPSED_WIDTH

        sa.deleteLater()
        app.processEvents()

