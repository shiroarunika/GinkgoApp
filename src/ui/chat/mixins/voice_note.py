import importlib.util
import os

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMessageBox

from data.handled_log import log_handled as _log_handled

from appearance import theme
from ..helpers import classify_target, safe_message_box
from data import userdata as userdata


class VoiceNoteMixin:
    def _voice_init(self):
        self._voice_recording = False
        self._voice_permission_pending = False
        self._voice_target = None
        self._send_mode = "send"
        self._voice_recorder = None
        self._voice_available = False
        try:
            available = importlib.util.find_spec("PySide6.QtMultimedia") is not None
        except Exception:
            available = True
        if not available:
            userdata.log("[WARN] Voice messages are disabled: QtMultimedia is not available.")
            return
        self._voice_available = True
        self.btn_record_cancel.clicked.connect(self._cancel_voice)
        self.text_input.textChanged.connect(self._update_send_button)
        self._update_send_button()

    def _ensure_voice_recorder(self):
        if self._voice_recorder is not None:
            return self._voice_recorder
        if not getattr(self, "_voice_available", False):
            return None
        try:
            from ..voice import VoiceRecorder
        except Exception as e:
            self._voice_available = False
            userdata.log(f"[WARN] Voice messages are disabled: QtMultimedia is not available ({e}).")
            self._update_send_button()
            return None
        recorder = VoiceRecorder(self)
        recorder.tick.connect(self._on_voice_tick)
        recorder.limit_reached.connect(self._finish_voice)
        recorder.failed.connect(self._on_voice_failed)
        self._voice_recorder = recorder
        return recorder

    def _update_send_button(self, *_):
        if not getattr(self, "_voice_available", False):
            if self._send_mode != "send":
                self._send_mode = "send"
                self.btn_send.setIcon(QIcon())
                self.btn_send.setText("")
                self._set_button_icon(self.btn_send, "send", "📤", tint=theme.text.on_accent)
                self.btn_send.setToolTip("Send message")
            return
        staged = bool(self._staged_images.get(self.active_peer_id)) if self.active_peer_id else False
        mic = (not self._voice_recording and not staged and not self.text_input.toPlainText().strip())
        mode = "mic" if mic else "send"
        if mode != self._send_mode:
            self._send_mode = mode
            self.btn_send.setIcon(QIcon())
            self.btn_send.setText("")
            if mic:
                self._set_button_icon(self.btn_send, "mic", "🎤", tint=theme.text.on_accent)
            else:
                self._set_button_icon(self.btn_send, "send", "📤", tint=theme.text.on_accent)
        self.btn_send.setToolTip("Record voice message" if mic
                                 else "Send voice message" if self._voice_recording else "Send message")

    def _on_send_button_clicked(self):
        if getattr(self, "_voice_available", False):
            if self._voice_recording:
                self._finish_voice()
                return
            if self._send_mode == "mic":
                self._start_voice()
                return
        self._send_current_message()

    def _start_voice(self):
        target = self.active_peer_id
        if self._voice_recording or self._voice_permission_pending or not target:
            return
        if hasattr(self, "_check_group_file_allowed") and not self._check_group_file_allowed(target):
            return
        if self._ensure_voice_recorder() is None:
            return
        from .. import voice
        self._voice_permission_pending = True
        voice.ensure_microphone_permission(
            self,
            lambda t=target: self._begin_voice_recording(t),
            self._on_voice_permission_denied,
        )

    def _begin_voice_recording(self, target_id: str = None):
        from .. import voice
        self._voice_permission_pending = False
        target = target_id or self.active_peer_id
        if self._voice_recording or not target or self.active_peer_id != target:
            return
        recorder = self._ensure_voice_recorder()
        if recorder is None:
            return
        device = voice.resolve_device("input")
        if device.isNull():
            safe_message_box(self, QMessageBox.Icon.Warning, "No microphone",
                             "No microphone was found. Connect one, or choose it in Settings > Mic.")
            return
        self._voice_target = target
        if not recorder.start(device):
            return
        self._voice_recording = True
        self.record_label.setText("Recording  0:00")
        self.text_input.hide()
        self.record_bar.show()
        self._update_send_button()

    def _on_voice_permission_denied(self, message: str):
        self._voice_permission_pending = False
        self._on_voice_failed(message)

    def _on_voice_tick(self, ms: int):
        from ..voice import format_ms
        self.record_label.setText(f"Recording  {format_ms(ms)}")

    def _end_voice_ui(self):
        self._voice_recording = False
        self.record_bar.hide()
        self.text_input.show()
        self.text_input.setFocus()
        self._update_send_button()

    def _cancel_voice(self):
        if not self._voice_recording:
            return
        self._voice_recorder.cancel()
        self._end_voice_ui()

    def _finish_voice(self):
        if not self._voice_recording:
            return
        target = self._voice_target
        path = self._voice_recorder.finish()
        self._end_voice_ui()
        if path and target:
            kind = classify_target(target)
            peers = self.net.get_peers() if hasattr(self, "net") and hasattr(self.net, "get_peers") else None
            if (kind == "group" and target not in self.active_groups) or (
                    kind == "broadcast_custom" and target not in self.active_broadcasts) or (
                    kind == "incognito" and not self._incognito_peer_for_target(target)) or (
                    kind == "private" and peers is not None and target not in peers):
                try:
                    os.remove(path)
                except OSError:
                    _log_handled("[VOICE_NOTE] _finish_voice | Could not remove recording")
                return
            self._send_non_image_file(kind, path, target, is_voicenote=True)

    def _on_voice_failed(self, message: str):
        if self._voice_recording:
            self._end_voice_ui()
        safe_message_box(self, QMessageBox.Icon.Warning, "Voice message", message)
