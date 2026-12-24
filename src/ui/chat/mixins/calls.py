"""Telepon suara di sisi UI: tombol di header chat, jendela panggilan, audio, dan catatan di chat.

Jaringan dan tes jaringan 1 detik ada di networking/calls.py; di sini hanya menerjemahkan kejadiannya
(incoming / state / ended) menjadi jendela, suara, notifikasi, dan baris riwayat chat.
"""
from collections import deque

from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QDialog, QMessageBox

from config import reader as configreader
from data import userdata as userdata
from utils import notif_helper

from .. import screen_native
from ..call_window import CallWindow, format_duration
from ..helpers import classify_target, safe_message_box
from ..screen_share import ScreenPickerDialog, ScreenShareController
from ..voice import call_audio_device_warning, ensure_microphone_permission, resolve_device


class CallMixin:
    # ------------------------------------------------------------------
    # Keadaan
    def _ended_calls(self) -> deque:
        ended = getattr(self, "_ended_call_ids", None)
        if ended is None:
            ended = deque(maxlen=64)
            self._ended_call_ids = ended
        return ended

    def _call_in_progress(self) -> bool:
        return bool(getattr(self, "_call_ui_id", None) or getattr(self, "_call_perm_busy", False))

    def _refresh_call_button(self):
        """Tombol telepon hanya di chat pribadi, dan mati selama ada panggilan (satu pada satu waktu)."""
        button = getattr(self, "btn_call", None)
        if button is not None:
            button.setEnabled(not self._call_in_progress())

    # ------------------------------------------------------------------
    # Tombol telepon
    def _on_call_clicked(self):
        peer_id = self.active_peer_id
        if not peer_id or classify_target(peer_id) != "private" or self._call_in_progress():
            return
        self._ensure_call_audio_ready(lambda pid=peer_id: self._place_call(pid))

    def _warn_call(self, text: str, title: str = "Voice call"):
        safe_message_box(self, QMessageBox.Icon.Warning, title, text)

    def _ensure_call_audio_ready(self, on_ready, on_denied=None):
        """Periksa izin mikrofon sebelum memulai/menerima panggilan. Tanpa mikrofon atau speaker,
        panggilan tetap dilanjutkan dan peringatan ditampilkan di jendela panggilan."""
        if getattr(self, "_call_perm_busy", False):
            if on_denied is not None:
                prev = getattr(self, "_call_perm_queued", None)
                self._call_perm_queued = (on_ready, on_denied)
                if prev is not None and prev[1] is not None:
                    prev[1]()
            return
        if resolve_device("input").isNull():
            on_ready()
            return
        self._call_perm_busy = True
        self._refresh_call_button()

        def ready():
            self._call_perm_busy = False
            queued = getattr(self, "_call_perm_queued", None)
            self._call_perm_queued = None
            self._refresh_call_button()
            on_ready()
            if queued is not None:
                queued[0]()

        def denied(message):
            self._call_perm_busy = False
            queued = getattr(self, "_call_perm_queued", None)
            self._call_perm_queued = None
            self._refresh_call_button()
            userdata.log(f"[WARN] Call audio permission: {message}")
            on_ready()
            if queued is not None:
                queued[0]()

        ensure_microphone_permission(self, ready, denied)

    def _place_call(self, peer_id: str):
        call_id, error = self.net.start_call(peer_id)
        if not call_id:
            self._warn_call(error or "The call could not be started.")

    # ------------------------------------------------------------------
    # Kejadian dari jaringan (sudah di thread UI)
    def _handle_call_event(self, event: dict):
        kind = event.get("event")
        if kind == "incoming":
            self._call_on_incoming(event)
        elif kind == "state":
            self._call_on_state(event)
        elif kind == "ended":
            self._call_on_ended(event)
        elif kind == "screen_remote_started":
            self._call_on_screen_remote_started(event)
        elif kind == "screen_remote_stopped":
            self._call_on_screen_remote_stopped(event)
        elif kind == "screen_local_stopped":
            self._call_on_screen_local_stopped(event)

    def _call_open_window(self, event: dict) -> CallWindow:
        old = getattr(self, "_call_window", None)
        if old is not None:
            try:
                old._finished = True
                old.close()
            except RuntimeError:
                pass
        # parent=None agar jendela telepon & miniplayer berdiri sendiri (tidak ikut terminimize saat MainWindow diminimize)
        window = CallWindow(event.get("name") or event["peer_id"],
                            self.profile.get_pixmap(event["peer_id"], 120), None)
        window.accept_clicked.connect(self._call_accept)
        window.decline_clicked.connect(self._call_decline)
        window.hangup_clicked.connect(self._call_hang_up)
        window.mute_toggled.connect(self.net.calls.set_muted)
        window.share_clicked.connect(self._call_start_screen_share)
        window.stop_share_clicked.connect(self._call_stop_local_screen_share)
        window.stop_remote_video_clicked.connect(self._call_stop_remote_screen)
        window.local_share_audio_muted_toggled.connect(self._call_set_local_share_audio_muted)
        window.call_volume_changed.connect(self._call_set_speaker_volume)
        window.video_volume_changed.connect(self._call_set_video_volume)
        window.video_muted_toggled.connect(self._call_set_video_muted)
        self._call_window = window
        self._call_ui_id = event["call_id"]
        self._refresh_call_button()
        warn_msg = call_audio_device_warning(
            mic_device=resolve_device("input"),
            speaker_device=resolve_device("output"),
        )
        if warn_msg:
            window.set_audio_warning(warn_msg)
        window.place_on_screen()
        return window

    def _call_start_ringtone(self):
        try:
            from ui import sound_player
            player = sound_player.ensure_ringtone_player()
            if player is not None:
                player.start()
        except Exception as e:
            userdata.log_ignored("start_ringtone", e)

    def _call_stop_ringtone(self):
        try:
            from ui import sound_player
            player = sound_player.ensure_ringtone_player()
            if player is not None:
                player.stop()
        except Exception as e:
            userdata.log_ignored("stop_ringtone", e)

    def _call_on_incoming(self, event: dict):
        if event["call_id"] in self._ended_calls():
            return
        window = self._call_open_window(event)
        window.show_incoming()
        window.show()
        window.raise_()
        window.activateWindow()
        self._call_start_ringtone()
        notif_helper.show_toast(
            title=event.get("name") or "Voice call", message="Incoming voice call",
            enabled=configreader.notification_enabled, target_id=event["peer_id"],
            icon=self._toast_avatar_path(event["peer_id"]))

    def _call_on_state(self, event: dict):
        if event["call_id"] in self._ended_calls():
            return
        if event["call_id"] != getattr(self, "_call_ui_id", None):
            window = self._call_open_window(event)               # panggilan keluar baru mulai
            window.show()
        window = getattr(self, "_call_window", None)
        state = event.get("state")
        if state == "calling":
            if window is not None:
                try:
                    window.show_calling()
                except RuntimeError:
                    self._call_window = None
        elif state == "checking":
            if window is not None:
                try:
                    window.show_checking()
                except RuntimeError:
                    self._call_window = None
        elif state == "active":
            self._call_stop_ringtone()
            if window is not None:
                try:
                    window.show_active()
                except RuntimeError:
                    self._call_window = None
            self._call_start_audio()
            if hasattr(self, "_call_init_screen_controller"):
                self._call_init_screen_controller(event["call_id"])

    def _call_on_ended(self, event: dict):
        call_id = event.get("call_id")
        if call_id:
            self._ended_calls().append(call_id)
        if call_id != getattr(self, "_call_ui_id", None):
            return
        self._call_stop_ringtone()
        if hasattr(self, "_call_stop_screen_controller"):
            self._call_stop_screen_controller()
        self._call_stop_audio()
        window, self._call_window = getattr(self, "_call_window", None), None
        self._call_ui_id = None
        self._refresh_call_button()
        if event.get("silent"):                                  # tergantikan panggilan lain: tanpa pesan
            if window is not None:
                try:
                    window._finished = True
                    window.close()
                except RuntimeError:
                    pass
            return
        text = event.get("message") or "Call ended."
        if window is not None:
            try:
                window.show_ended(text, warning=bool(event.get("warning")))
            except RuntimeError:
                pass
        peer_id = event["peer_id"]
        self._append_message(peer_id, "System", "text", self._call_history_line(event), is_me=False)
        if event.get("reason") == "missed":
            notif_helper.show_toast(
                title=event.get("name") or "Voice call", message="Missed voice call",
                enabled=configreader.notification_enabled, target_id=peer_id,
                icon=self._toast_avatar_path(peer_id))

    @staticmethod
    def _call_history_line(event: dict) -> str:
        """Baris di riwayat chat, seperti catatan panggilan di aplikasi pesan."""
        reason, name = event.get("reason"), event.get("name") or "Contact"
        if event.get("warning"):
            return f"Voice call failed. {event.get('message', '')}".strip()
        if reason in ("hangup", "remote_ended"):
            seconds = int(event.get("duration") or 0)
            return f"Voice call · {format_duration(seconds)}" if seconds else "Voice call ended"
        return {
            "missed": "Missed voice call",
            "declined": "Voice call declined",
            "rejected": f"{name} declined the voice call",
            "busy": f"{name} was busy",
            "no_answer": "Voice call · no answer",
            "cancelled": "Voice call cancelled",
        }.get(reason, "Voice call ended")

    # ------------------------------------------------------------------
    # Tombol di jendela panggilan
    def _call_accept(self):
        self._call_stop_ringtone()
        call_id = getattr(self, "_call_ui_id", None)
        if not call_id:
            return

        def go():
            if call_id != getattr(self, "_call_ui_id", None):
                return
            ok, error = self.net.accept_call(call_id)
            if not ok:
                self._warn_call(error)
        self._ensure_call_audio_ready(go, on_denied=lambda: self.net.reject_call(call_id))

    def _call_decline(self):
        self._call_stop_ringtone()
        if getattr(self, "_call_ui_id", None):
            self.net.reject_call(self._call_ui_id)

    def _call_hang_up(self):
        self._call_stop_ringtone()
        if getattr(self, "_call_ui_id", None):
            self.net.hang_up_call(self._call_ui_id)

    # ------------------------------------------------------------------
    # Audio
    def _call_start_audio(self):
        from ..call_audio import CallAudio                       # QtMultimedia dimuat hanya saat dipakai
        self._call_stop_audio()
        audio = CallAudio(self.net.calls.send_audio_frame, self.net.calls.pull_playback_frame, self)
        audio.failed.connect(self._call_audio_failed)
        audio.warning.connect(self._call_audio_warning)
        self._call_audio = audio
        audio.start()
        window = getattr(self, "_call_window", None)
        if window is not None:
            try:
                window.set_audio_warning(audio.warning_message)
                window.set_mic_available(audio.has_mic)
            except RuntimeError:
                pass

    def _call_stop_audio(self):
        audio, self._call_audio = getattr(self, "_call_audio", None), None
        if audio is not None:
            audio.stop()
            audio.deleteLater()

    def _call_audio_warning(self, message: str):
        userdata.log(f"[WARN] Call audio warning: {message}")
        window = getattr(self, "_call_window", None)
        if window is not None:
            try:
                window.set_audio_warning(message)
                audio = getattr(self, "_call_audio", None)
                if audio is not None:
                    window.set_mic_available(audio.has_mic)
            except RuntimeError:
                pass

    def _call_audio_failed(self, message: str):
        userdata.log(f"[WARN] Call audio failed: {message}")
        self._call_hang_up()
        self._warn_call(message)

    # ------------------------------------------------------------------
    # Screen sharing 2-arah selama call aktif
    def _call_init_screen_controller(self, call_id: str):
        self._call_stop_screen_controller()
        window = getattr(self, "_call_window", None)
        canvas = window.video_canvas if window is not None else None
        ctrl = ScreenShareController(self.net.calls, canvas, self)
        ctrl.bind_call(call_id)
        self._screen_ctrl = ctrl

    def _call_stop_screen_controller(self):
        ctrl, self._screen_ctrl = getattr(self, "_screen_ctrl", None), None
        if ctrl is not None:
            ctrl.stop_all()
            ctrl.deleteLater()

    def _call_start_screen_share(self):
        ctrl = getattr(self, "_screen_ctrl", None)
        window = getattr(self, "_call_window", None)
        if ctrl is None or window is None or window.state != "active":
            return
        if not screen_native.is_available():
            self._warn_call(
                "Native C++ screen share module is not available.\n"
                "Build it first with: python scripts/build_screen_share.py --bootstrap",
                title="Screen share",
            )
            return
        monitors = screen_native.list_monitors()
        if not monitors:
            self._warn_call("No active monitor was detected.", title="Screen share")
            return
        previews = {}
        for m in monitors:
            idx = int(m.get("index", 0))
            snap = screen_native.capture_monitor_preview(idx, 240)
            if snap is not None:
                pw, ph, bgra = snap
                img = QImage(bgra, pw, ph, pw * 4, QImage.Format.Format_ARGB32).copy()
                if not img.isNull():
                    previews[idx] = QPixmap.fromImage(img)
        dlg = ScreenPickerDialog(monitors, previews=previews, parent=window)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        if getattr(self, "_screen_ctrl", None) is not ctrl or window.state != "active":
            return
        sel = dlg.selection()
        ok, err = ctrl.start_outgoing(sel)
        if not ok:
            self._warn_call(err or "Could not start screen sharing.", title="Screen share")
            return
        window.set_local_sharing(True, has_audio=bool(sel.get("share_audio", True)))

    def _call_stop_local_screen_share(self):
        ctrl = getattr(self, "_screen_ctrl", None)
        if ctrl is not None:
            ctrl.stop_outgoing(notify=True)
        window = getattr(self, "_call_window", None)
        if window is not None:
            try:
                window.set_local_sharing(False)
            except RuntimeError:
                pass

    def _call_stop_remote_screen(self):
        ctrl = getattr(self, "_screen_ctrl", None)
        if ctrl is not None:
            ctrl.stop_incoming()
        if hasattr(self.net, "stop_incoming_screen"):
            self.net.stop_incoming_screen()
        window = getattr(self, "_call_window", None)
        if window is not None:
            try:
                window.hide_remote_screen()
            except RuntimeError:
                pass

    def _call_set_local_share_audio_muted(self, muted: bool):
        ctrl = getattr(self, "_screen_ctrl", None)
        if ctrl is not None:
            ctrl.set_outgoing_audio_muted(muted)

    def _call_set_speaker_volume(self, percent: int):
        audio = getattr(self, "_call_audio", None)
        if audio is not None and hasattr(audio, "set_speaker_volume"):
            audio.set_speaker_volume(percent)

    def _call_set_video_volume(self, percent: int):
        ctrl = getattr(self, "_screen_ctrl", None)
        if ctrl is not None:
            ctrl.set_video_volume(percent)

    def _call_set_video_muted(self, muted: bool):
        ctrl = getattr(self, "_screen_ctrl", None)
        if ctrl is not None:
            ctrl.set_video_muted(muted)

    def _call_on_screen_remote_started(self, event: dict):
        if event.get("call_id") != getattr(self, "_call_ui_id", None):
            return
        ctrl = getattr(self, "_screen_ctrl", None)
        window = getattr(self, "_call_window", None)
        if ctrl is None or window is None:
            return
        ctrl.start_incoming(
            codec=int(event.get("codec", screen_native.CODEC_H264)),
            has_audio=bool(event.get("has_audio", False)),
            audio_rate=int(event.get("audio_rate", 48000)),
            audio_channels=int(event.get("audio_channels", 2)),
        )
        try:
            window.show_remote_screen(has_audio=bool(event.get("has_audio", False)))
        except RuntimeError:
            pass

    def _call_on_screen_remote_stopped(self, event: dict):
        if event.get("call_id") != getattr(self, "_call_ui_id", None):
            return
        ctrl = getattr(self, "_screen_ctrl", None)
        if ctrl is not None:
            ctrl.stop_incoming()
        window = getattr(self, "_call_window", None)
        if window is not None:
            try:
                window.hide_remote_screen()
            except RuntimeError:
                pass

    def _call_on_screen_local_stopped(self, event: dict):
        if event.get("call_id") != getattr(self, "_call_ui_id", None):
            return
        ctrl = getattr(self, "_screen_ctrl", None)
        if ctrl is not None:
            ctrl.stop_outgoing(notify=False)
        window = getattr(self, "_call_window", None)
        if window is not None:
            try:
                window.set_local_sharing(False)
            except RuntimeError:
                pass
