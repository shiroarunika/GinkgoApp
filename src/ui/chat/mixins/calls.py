"""Telepon suara di sisi UI: tombol di header chat, jendela panggilan, audio, dan catatan di chat.

Jaringan dan tes jaringan 1 detik ada di networking/calls.py; di sini hanya menerjemahkan kejadiannya
(incoming / state / ended) menjadi jendela, suara, notifikasi, dan baris riwayat chat.
"""
from collections import deque

from PySide6.QtWidgets import QMessageBox

from config import reader as configreader
from data import userdata as userdata
from utils import notif_helper

from ..call_window import CallWindow, format_duration
from ..helpers import classify_target, safe_message_box
from ..voice import ensure_microphone_permission, resolve_device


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
        """Periksa mikrofon, speaker, dan izin SEBELUM memulai atau menerima panggilan, supaya panggilan
        tidak lolos tes jaringan lalu gagal karena tidak ada mikrofon."""
        if getattr(self, "_call_perm_busy", False):
            if on_denied is not None:
                prev = getattr(self, "_call_perm_queued", None)
                self._call_perm_queued = (on_ready, on_denied)
                if prev is not None and prev[1] is not None:
                    prev[1]()
            return
        if resolve_device("input").isNull():
            self._warn_call("No microphone was found. Connect a microphone and try again.")
        elif resolve_device("output").isNull():
            self._warn_call("No speaker or headphones were found.")
        else:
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
                self._warn_call(message)
                if on_denied:
                    on_denied()
                if queued is not None and queued[1] is not None:
                    queued[1]()

            ensure_microphone_permission(self, ready, denied)
            return
        if on_denied:
            on_denied()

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

    def _call_open_window(self, event: dict) -> CallWindow:
        old = getattr(self, "_call_window", None)
        if old is not None:
            try:
                old._finished = True
                old.close()
            except RuntimeError:
                pass
        window = CallWindow(event.get("name") or event["peer_id"],
                            self.profile.get_pixmap(event["peer_id"], 120), self)
        window.accept_clicked.connect(self._call_accept)
        window.decline_clicked.connect(self._call_decline)
        window.hangup_clicked.connect(self._call_hang_up)
        window.mute_toggled.connect(self.net.calls.set_muted)
        self._call_window = window
        self._call_ui_id = event["call_id"]
        self._refresh_call_button()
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

    def _call_on_ended(self, event: dict):
        call_id = event.get("call_id")
        if call_id:
            self._ended_calls().append(call_id)
        if call_id != getattr(self, "_call_ui_id", None):
            return
        self._call_stop_ringtone()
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
        self._call_audio = audio
        audio.start()

    def _call_stop_audio(self):
        audio, self._call_audio = getattr(self, "_call_audio", None), None
        if audio is not None:
            audio.stop()
            audio.deleteLater()

    def _call_audio_failed(self, message: str):
        userdata.log(f"[WARN] Call audio failed: {message}")
        self._call_hang_up()
        self._warn_call(message)
