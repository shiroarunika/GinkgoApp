from __future__ import annotations

import threading

from PySide6.QtCore import QRectF, QSize, Qt, Signal, QObject
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from data.handled_log import log_handled as _log_handled

from appearance import qfont, scrollbar_stylesheet, styles as _styles, theme
from config import reader as _config_reader
from data import userdata
from ui.components.checkbox_style import checkbox_stylesheet

from . import screen_native
from .call_audio import ScreenAudioPlayer

SCREEN_RESOLUTIONS = (
    (1080, "1080p", 1920, 1080),
    (720, "720p", 1280, 720),
    (480, "480p", 854, 480),
)
SCREEN_FPS_OPTIONS = (60, 30, 15)
SCREEN_BITRATE_OPTIONS = (2, 4, 8, 12)
MAX_SCREEN_FPS = 60
MAX_SCREEN_BITRATE_MBPS = 12
TRUE_COLOR_RESOLUTION = 1080
TRUE_COLOR_FPS = 15
TRUE_COLOR_BITRATE_MBPS = 24


class _MonitorCard(QFrame):
    clicked = Signal(int)

    def __init__(self, monitor: dict, preview_pixmap: QPixmap | None, parent=None):
        super().__init__(parent)
        self.monitor_index = int(monitor.get("index", 0))
        self._selected = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedWidth(210)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(6)

        thumb = QLabel()
        thumb.setFixedSize(188, 106)
        thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        thumb.setStyleSheet(
            f"background-color: {theme.dialog.input_background}; border-radius: 6px; "
            f"color: {theme.dialog.subtle}; font-size: 9pt;"
        )
        if preview_pixmap is not None and not preview_pixmap.isNull():
            scaled = preview_pixmap.scaled(
                188, 106, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            thumb.setPixmap(scaled)
        else:
            thumb.setText(f"Monitor {self.monitor_index + 1}")
        lay.addWidget(thumb, 0, Qt.AlignmentFlag.AlignHCenter)

        tag = " (Primary)" if monitor.get("is_primary") else ""
        title = QLabel(f"Monitor {self.monitor_index + 1}{tag}")
        title.setFont(qfont("SemiBold", 9))
        title.setStyleSheet(f"background: transparent; color: {theme.dialog.text};")
        lay.addWidget(title)

        sub = QLabel(f"{monitor.get('width', 0)} × {monitor.get('height', 0)}")
        sub.setFont(qfont("Regular", 8))
        sub.setStyleSheet(f"background: transparent; color: {theme.dialog.subtle};")
        lay.addWidget(sub)
        self._update_style()

    def set_selected(self, selected: bool):
        self._selected = bool(selected)
        self._update_style()

    def _update_style(self):
        border = theme.accent.link if self._selected else theme.dialog.border
        width = 2 if self._selected else 1
        bg = theme.dialog_button.background if self._selected else theme.dialog.input_background
        self.setStyleSheet(
            f"_MonitorCard {{ background-color: {bg}; border: {width}px solid {border}; border-radius: 10px; }}"
        )

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.monitor_index)
        super().mousePressEvent(event)


class ScreenPickerDialog(QDialog):

    def __init__(self, monitors: list, previews: dict | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Share your screen")
        self.setModal(True)
        self.setMinimumWidth(480)
        self.setStyleSheet(
            f"QDialog {{ background-color: {theme.dialog.background}; color: {theme.dialog.text}; }}"
        )

        self._monitors = list(monitors or [])
        self._selected_index = int(self._monitors[0].get("index", 0)) if self._monitors else 0
        for m in self._monitors:
            if m.get("is_primary"):
                self._selected_index = int(m.get("index", 0))
                break
        self._cards = []

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        title = QLabel("Choose a monitor to share")
        title.setFont(qfont("Bold", 12))
        title.setStyleSheet(f"background: transparent; color: {theme.dialog.text};")
        root.addWidget(title)

        sub = QLabel("Your screen and system audio are end-to-end encrypted using this call's ephemeral key.")
        sub.setWordWrap(True)
        sub.setFont(qfont("Regular", 9))
        sub.setStyleSheet(f"background: transparent; color: {theme.dialog.subtle};")
        root.addWidget(sub)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setMaximumHeight(260)
        scroll.setStyleSheet("QScrollArea { background: transparent; }" + scrollbar_stylesheet())
        scroll.viewport().setStyleSheet("background: transparent;")

        grid_host = QWidget()
        grid_host.setStyleSheet("background: transparent;")
        grid = QGridLayout(grid_host)
        grid.setContentsMargins(2, 2, 2, 2)
        grid.setSpacing(10)

        previews = previews or {}
        for pos, mon in enumerate(self._monitors):
            idx = int(mon.get("index", pos))
            pm = previews.get(idx)
            card = _MonitorCard(mon, pm, grid_host)
            card.clicked.connect(self._select_monitor)
            self._cards.append(card)
            grid.addWidget(card, pos // 2, pos % 2)
        scroll.setWidget(grid_host)
        root.addWidget(scroll)

        saved = _config_reader.get_screen_share_settings()
        self._saved_fps = int(saved["fps"])
        self._saved_bitrate_mbps = int(saved["bitrate_mbps"])
        self._updating_controls = False

        video_header = QHBoxLayout()
        video_header.setSpacing(8)
        v_lbl = QLabel("Video settings")
        v_lbl.setFont(qfont("SemiBold", 9))
        v_lbl.setStyleSheet(f"background: transparent; color: {theme.dialog.text};")
        video_header.addWidget(v_lbl)
        video_header.addStretch(1)

        self.lbl_true_color = QLabel("1080P True Color")
        self.lbl_true_color.setFont(qfont("SemiBold", 8))
        self.lbl_true_color.setStyleSheet(
            f"background-color: {theme.dialog_button.primary_background}; "
            f"color: {theme.dialog_button.primary_text}; "
            f"border-radius: 6px; padding: 2px 8px;"
        )
        self.lbl_true_color.setVisible(False)
        video_header.addWidget(self.lbl_true_color)
        root.addLayout(video_header)

        combo_style = (
            f"QComboBox {{ background-color: {theme.dialog.input_background}; color: {theme.dialog.text}; "
            f"border: 1px solid {theme.dialog.input_border}; border-radius: 6px; padding: 5px 10px; }}"
            f"QComboBox:disabled {{ color: {theme.dialog_button.disabled_text}; "
            f"border: 1px solid {theme.dialog.border}; }}"
        )

        controls_row = QHBoxLayout()
        controls_row.setSpacing(10)

        def _make_field(label_text: str):
            col = QVBoxLayout()
            col.setSpacing(4)
            lbl = QLabel(label_text)
            lbl.setFont(qfont("Regular", 8))
            lbl.setStyleSheet(f"background: transparent; color: {theme.dialog.subtle};")
            combo = QComboBox()
            combo.setStyleSheet(combo_style)
            col.addWidget(lbl)
            col.addWidget(combo)
            controls_row.addLayout(col, 1)
            return combo

        self.combo_resolution = _make_field("Resolution")
        for res_key, res_label, *_dims in SCREEN_RESOLUTIONS:
            self.combo_resolution.addItem(res_label, res_key)

        self.combo_fps = _make_field("Frame rate")
        for fps_val in SCREEN_FPS_OPTIONS:
            self.combo_fps.addItem(f"{fps_val} FPS", fps_val)

        self.combo_bitrate = _make_field("Bitrate")
        for br_val in SCREEN_BITRATE_OPTIONS:
            self.combo_bitrate.addItem(f"{br_val} Mbps", br_val)

        root.addLayout(controls_row)

        extra_row = QHBoxLayout()
        extra_row.setSpacing(12)

        self.btn_true_color = QPushButton("True Color")
        self.btn_true_color.setCheckable(True)
        self.btn_true_color.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_true_color.setFont(qfont("SemiBold", 9))
        self.btn_true_color.setStyleSheet(
            f"QPushButton {{ background-color: {theme.dialog_button.background}; "
            f"color: {theme.dialog_button.text}; border: 1px solid {theme.dialog.input_border}; "
            f"border-radius: 8px; padding: 5px 12px; }}"
            f"QPushButton:hover {{ background-color: {theme.dialog_button.hover}; }}"
            f"QPushButton:checked {{ background-color: {theme.dialog_button.primary_background}; "
            f"color: {theme.dialog_button.primary_text}; "
            f"border: 1px solid {theme.dialog_button.primary_background}; }}"
            f"QPushButton:checked:hover {{ background-color: {theme.dialog_button.primary_hover}; }}"
        )
        extra_row.addWidget(self.btn_true_color)

        self.chk_audio = QCheckBox("Share system audio")
        self.chk_audio.setChecked(bool(saved["share_audio"]))
        self.chk_audio.setCursor(Qt.CursorShape.PointingHandCursor)
        self.chk_audio.setStyleSheet(
            checkbox_stylesheet(theme)
            + f"QCheckBox {{ background: transparent; color: {theme.dialog.text}; padding: 2px 0; }}"
        )
        extra_row.addWidget(self.chk_audio)
        extra_row.addStretch(1)
        root.addLayout(extra_row)

        self._set_combo_by_data(self.combo_resolution, saved["resolution"])
        self._set_combo_by_data(self.combo_fps, self._saved_fps)
        self._set_combo_by_data(self.combo_bitrate, self._saved_bitrate_mbps)

        self.btn_true_color.toggled.connect(self._on_true_color_toggled)
        self.combo_resolution.currentIndexChanged.connect(self._on_resolution_changed)
        self.combo_fps.currentIndexChanged.connect(self._on_fps_or_bitrate_changed)
        self.combo_bitrate.currentIndexChanged.connect(self._on_fps_or_bitrate_changed)

        if saved["true_color"]:
            self.btn_true_color.setChecked(True)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("Cancel")
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.setStyleSheet(_styles.dialog_button(theme, "normal"))
        btn_cancel.clicked.connect(self.reject)

        self.btn_start = QPushButton("Start Sharing")
        self.btn_start.setDefault(True)
        self.btn_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start.setStyleSheet(_styles.dialog_button(theme, "primary"))
        self.btn_start.setEnabled(bool(self._monitors))
        self.btn_start.clicked.connect(self.accept)

        btns.addWidget(btn_cancel)
        btns.addWidget(self.btn_start)
        root.addLayout(btns)

        self._select_monitor(self._selected_index)

    @staticmethod
    def _set_combo_by_data(combo: QComboBox, value):
        idx = combo.findData(value)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def _set_true_color_bitrate_item(self, show: bool):
        idx = self.combo_bitrate.findData(TRUE_COLOR_BITRATE_MBPS)
        if show:
            if idx < 0:
                self.combo_bitrate.addItem(f"{TRUE_COLOR_BITRATE_MBPS} Mbps", TRUE_COLOR_BITRATE_MBPS)
        elif idx >= 0:
            self.combo_bitrate.removeItem(idx)

    def _on_true_color_toggled(self, checked: bool):
        if self._updating_controls:
            return
        self._updating_controls = True
        try:
            if checked:
                self._saved_fps = int(self.combo_fps.currentData() or self._saved_fps)
                self._saved_bitrate_mbps = int(self.combo_bitrate.currentData() or self._saved_bitrate_mbps)
                self._set_true_color_bitrate_item(True)
                self._set_combo_by_data(self.combo_resolution, TRUE_COLOR_RESOLUTION)
                self._set_combo_by_data(self.combo_fps, TRUE_COLOR_FPS)
                self._set_combo_by_data(self.combo_bitrate, TRUE_COLOR_BITRATE_MBPS)
                self.combo_fps.setEnabled(False)
                self.combo_bitrate.setEnabled(False)
                self.lbl_true_color.setVisible(True)
            else:
                self._set_true_color_bitrate_item(False)
                self.combo_fps.setEnabled(True)
                self.combo_bitrate.setEnabled(True)
                self._set_combo_by_data(self.combo_fps, self._saved_fps)
                self._set_combo_by_data(self.combo_bitrate, self._saved_bitrate_mbps)
                self.lbl_true_color.setVisible(False)
        finally:
            self._updating_controls = False

    def _on_resolution_changed(self, _index: int):
        if self._updating_controls:
            return
        if self.btn_true_color.isChecked() and self.combo_resolution.currentData() != TRUE_COLOR_RESOLUTION:
            # Changing resolution exits True Color mode and unlocks FPS/Bitrate
            self.btn_true_color.setChecked(False)

    def _on_fps_or_bitrate_changed(self, _index: int):
        if self._updating_controls or self.btn_true_color.isChecked():
            return
        self._saved_fps = int(self.combo_fps.currentData() or self._saved_fps)
        self._saved_bitrate_mbps = int(self.combo_bitrate.currentData() or self._saved_bitrate_mbps)

    def accept(self):
        true_color = self.btn_true_color.isChecked()
        res = TRUE_COLOR_RESOLUTION if true_color else int(self.combo_resolution.currentData() or 1080)
        fps = int(self._saved_fps) if true_color else int(self.combo_fps.currentData() or 30)
        br = int(self._saved_bitrate_mbps) if true_color else int(self.combo_bitrate.currentData() or 8)
        try:
            _config_reader.set_screen_share_settings(
                resolution=res,
                fps=fps,
                bitrate_mbps=br,
                true_color=true_color,
                share_audio=self.chk_audio.isChecked(),
            )
        except OSError as exc:
            userdata.log_ignored("ScreenPickerDialog.accept", exc)
        super().accept()

    def _select_monitor(self, idx: int):
        self._selected_index = int(idx)
        for card in self._cards:
            card.set_selected(card.monitor_index == self._selected_index)

    def selection(self) -> dict:
        true_color = self.btn_true_color.isChecked()
        if true_color:
            res = TRUE_COLOR_RESOLUTION
            fps = TRUE_COLOR_FPS
            bitrate_mbps = TRUE_COLOR_BITRATE_MBPS
        else:
            res = int(self.combo_resolution.currentData() or 1080)
            fps = min(MAX_SCREEN_FPS, int(self.combo_fps.currentData() or 30))
            bitrate_mbps = min(MAX_SCREEN_BITRATE_MBPS, int(self.combo_bitrate.currentData() or 8))
        _, _, max_w, max_h = next(
            (item for item in SCREEN_RESOLUTIONS if item[0] == res),
            SCREEN_RESOLUTIONS[0],
        )
        return {
            "monitor_index": self._selected_index,
            "resolution": res,
            "max_width": max_w,
            "max_height": max_h,
            "fps": fps,
            "bitrate_mbps": bitrate_mbps,
            "bitrate_kbps": bitrate_mbps * 1000,
            "true_color": true_color,
            "prefer_codec": "jpeg" if true_color else "h264",
            "audio_rate": 48000,
            "audio_channels": 2,
            "share_audio": self.chk_audio.isChecked(),
        }


class ScreenVideoCanvas(QWidget):
    double_clicked = Signal()
    _frame_ready = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._pending = None
        self._queued_signal = False
        self._frame_buf = None
        self._image = QImage()
        self._frame_ready.connect(self._consume_latest)
        self.setMinimumSize(320, 200)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    def submit_bgra(self, width: int, height: int, bgra: bytes):
        if width <= 0 or height <= 0 or len(bgra) < width * height * 4:
            return
        should_emit = False
        with self._lock:
            self._pending = (int(width), int(height), bgra)
            if not self._queued_signal:
                self._queued_signal = True
                should_emit = True
        if should_emit:
            try:
                self._frame_ready.emit()
            except RuntimeError:
                _log_handled("[SCREEN_SHARE] submit_bgra | Could not signal new frame", throttle=True)

    def clear_frame(self):
        with self._lock:
            self._pending = None
            self._queued_signal = False
        self._image = QImage()
        self._frame_buf = None
        self.update()

    def _consume_latest(self):
        with self._lock:
            item = self._pending
            self._pending = None
            self._queued_signal = False
        if item is None:
            return
        w, h, bgra = item
        old_buf = self._frame_buf
        img = QImage(bgra, w, h, w * 4, QImage.Format.Format_ARGB32)
        if not img.isNull():
            self._image = img
            self._frame_buf = bgra
            del old_buf
            self.update()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(10, 10, 10))
        if self._image.isNull():
            p.setPen(QColor(170, 170, 170))
            p.setFont(qfont("Regular", 10))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Waiting for encrypted video stream...")
            return
        iw, ih = self._image.width(), self._image.height()
        rw, rh = self.width(), self.height()
        if iw <= 0 or ih <= 0 or rw <= 0 or rh <= 0:
            return
        scale = min(rw / iw, rh / ih)
        dw = iw * scale
        dh = ih * scale
        x = (rw - dw) / 2.0
        y = (rh - dh) / 2.0
        p.drawImage(QRectF(x, y, dw, dh), self._image)


class ScreenShareController(QObject):
    error_occurred = Signal(str)
    local_share_changed = Signal(bool)

    def __init__(self, call_service, canvas: ScreenVideoCanvas, parent=None):
        super().__init__(parent)
        self._calls = call_service
        self._canvas = canvas
        self._active_call_id = None

        self._out_stream = None
        self._out_capturer = None
        self._out_audio_cap = None
        self._out_scheduler = None
        self._sharing_local = False

        self._in_lock = threading.Lock()
        self._in_active = False
        self._in_decoder = None
        self._in_codec = None
        self._audio_player = ScreenAudioPlayer(self)
        self._video_volume = 100
        self._video_muted = False

    def bind_call(self, call_id: str):
        self._active_call_id = call_id
        self._calls.set_screen_callbacks(
            on_video=self._on_incoming_video,
            on_audio=self._on_incoming_audio,
        )

    @property
    def is_sharing_local(self) -> bool:
        return self._sharing_local

    def start_outgoing(self, selection: dict) -> tuple:
        if not screen_native.is_available():
            return False, (
                "Native C++ screen share module is not built yet.\n"
                "Run: python scripts/build_screen_share.py --bootstrap"
            )
        self.stop_outgoing(notify=True)
        req_fps = max(1, min(MAX_SCREEN_FPS, int(selection.get("fps", 30))))
        true_color = bool(selection.get("true_color", False))
        max_br_kbps = (TRUE_COLOR_BITRATE_MBPS if true_color else MAX_SCREEN_BITRATE_MBPS) * 1000
        req_bitrate_kbps = max(
            300,
            min(max_br_kbps, int(selection.get("bitrate_kbps", 8000))),
        )
        prefer_codec = "jpeg" if true_color else str(selection.get("prefer_codec", "h264"))
        try:
            capturer = screen_native.ScreenCapturer(
                monitor_index=selection.get("monitor_index", 0),
                max_width=selection.get("max_width", 1920),
                max_height=selection.get("max_height", 1080),
                fps=req_fps,
                bitrate_kbps=req_bitrate_kbps,
                prefer_codec=prefer_codec,
            )
        except Exception as exc:
            return False, f"Could not start screen capture: {exc}"

        info = capturer.info()
        codec = int(info.get("codec", screen_native.CODEC_H264))
        width = int(info.get("width", 1920))
        height = int(info.get("height", 1080))
        fps = int(info.get("fps", req_fps))

        audio_cap = None
        has_audio = False
        audio_rate = int(selection.get("audio_rate", 48000))
        audio_channels = int(selection.get("audio_channels", 2))
        if selection.get("share_audio", True):
            try:
                audio_cap = screen_native.SystemAudioCapturer(audio_rate, audio_channels)
                has_audio = True
                ainfo = audio_cap.info()
                userdata.log(f"[INFO] Screen share audio loopback started ({ainfo.get('backend', 'wasapi')})")
            except Exception as exc:
                userdata.log(f"[WARN] Screen share system audio unavailable: {exc}")
                audio_cap = None
                has_audio = False

        stream, err = self._calls.start_screen_share(
            codec=codec, width=width, height=height, fps=fps,
            has_audio=has_audio, audio_rate=audio_rate, audio_channels=audio_channels,
        )
        if stream is None:
            capturer.close()
            if audio_cap is not None:
                audio_cap.close()
            return False, err or "Could not start screen sharing."

        userdata.log(
            f"[INFO] Screen share started: {width}x{height}@{fps}fps "
            f"bitrate={req_bitrate_kbps}kbps true_color={true_color} "
            f"codec={'H264' if codec == 1 else 'JPEG'} encoder={info.get('encoder', 'unknown')} "
            f"hw={info.get('hardware_encoder', False)} backend={info.get('capture_backend')} audio={has_audio}"
        )
        self._out_stream = stream
        self._out_capturer = capturer
        self._out_audio_cap = audio_cap
        mono_24k = (audio_rate == 24000 and audio_channels == 1)
        self._out_scheduler = screen_native.CaptureScheduler(
            capturer=capturer,
            audio_cap=audio_cap,
            push_video=stream.push_video,
            push_audio=stream.push_audio,
            consume_keyframe=stream.consume_keyframe_request,
            is_connected=lambda s=stream: s.is_connected,
            fps=max(1, fps),
            mono_24k=mono_24k,
        )
        self._sharing_local = True
        self.local_share_changed.emit(True)
        return True, ""

    def set_outgoing_audio_muted(self, muted: bool):
        if self._out_scheduler is not None:
            self._out_scheduler.set_audio_muted(bool(muted))

    def stop_outgoing(self, notify: bool = True):
        was_sharing = self._sharing_local
        self._sharing_local = False
        sched, self._out_scheduler = self._out_scheduler, None
        stream, self._out_stream = self._out_stream, None
        cap, self._out_capturer = self._out_capturer, None
        acap, self._out_audio_cap = self._out_audio_cap, None

        if sched is not None:
            sched.stop()
        if stream is not None:
            self._calls.stop_screen_share(notify=notify)
            stream.stop()
        if cap is not None:
            cap.close()
        if acap is not None:
            acap.close()
        if was_sharing:
            self.local_share_changed.emit(False)

    def start_incoming(self, codec: int, has_audio: bool, audio_rate: int = 48000, audio_channels: int = 2):
        self.stop_incoming()
        if has_audio:
            self._audio_player.set_volume(self._video_volume)
            self._audio_player.set_muted(self._video_muted)
            self._audio_player.start(audio_rate, audio_channels)
        dec = screen_native.ScreenDecoder(int(codec)) if screen_native.is_available() else None
        with self._in_lock:
            self._in_codec = int(codec)
            self._in_decoder = dec
            self._in_active = True

    def stop_incoming(self):
        with self._in_lock:
            self._in_active = False
            dec, self._in_decoder = self._in_decoder, None
            self._in_codec = None
        if dec is not None:
            dec.close()
        self._audio_player.stop()
        if self._canvas is not None:
            try:
                self._canvas.clear_frame()
            except RuntimeError:
                _log_handled("[SCREEN_SHARE] stop_incoming | Could not clear screen frame")

    def set_video_volume(self, percent: int):
        self._video_volume = max(0, min(100, int(percent)))
        self._audio_player.set_volume(self._video_volume)

    def set_video_muted(self, muted: bool):
        self._video_muted = bool(muted)
        self._audio_player.set_muted(self._video_muted)

    def _on_incoming_video(self, call_id: str, kind: int, flags: int, width: int, height: int, payload: bytes):
        if call_id != self._active_call_id:
            return
        with self._in_lock:
            if not self._in_active or self._in_decoder is None:
                return
            if kind != self._in_codec:
                self._in_decoder.close()
                self._in_decoder = screen_native.ScreenDecoder(int(kind))
                self._in_codec = int(kind)
            decoded = self._in_decoder.decode(payload)
        if decoded is not None and self._canvas is not None:
            w, h, bgra = decoded
            self._canvas.submit_bgra(w, h, bgra)

    def _on_incoming_audio(self, call_id: str, pcm: bytes, rate: int, channels: int):
        if call_id != self._active_call_id or not self._in_active:
            return
        self._audio_player.push_pcm(pcm, rate, channels)

    def stop_all(self):
        self._active_call_id = None
        self._calls.set_screen_callbacks(None, None)
        self.stop_outgoing(notify=False)
        self.stop_incoming()
