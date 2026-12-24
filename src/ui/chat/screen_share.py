"""UI & controller untuk Screen Sharing 2-arah terenkripsi (Monitor picker, video canvas, controller)."""
from __future__ import annotations

import threading

from PySide6.QtCore import QRectF, QSize, Qt, Signal, QObject
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from appearance import qfont, scrollbar_stylesheet, styles as _styles, theme
from data import userdata
from ui.components.checkbox_style import checkbox_stylesheet

from . import screen_native
from .call_audio import ScreenAudioPlayer

# (key, label, max_w, max_h, fps, bitrate_kbps, audio_rate, audio_channels)
SCREEN_PRESETS = (
    ("smooth", "Smooth (720p · 30 fps)", 1280, 720, 30, 2500, 48000, 2),
    ("sharp", "Sharp (1080p · 20 fps)", 1920, 1080, 20, 4000, 48000, 2),
    ("low", "Low bandwidth (720p · 15 fps)", 1280, 720, 15, 1200, 24000, 1),
)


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
    """Dialog pemilih monitor + preset kualitas + opsi audio sistem."""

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

        opts = QHBoxLayout()
        opts.setSpacing(12)
        q_lbl = QLabel("Quality:")
        q_lbl.setFont(qfont("SemiBold", 9))
        q_lbl.setStyleSheet(f"background: transparent; color: {theme.dialog.text};")
        opts.addWidget(q_lbl)

        self.combo_preset = QComboBox()
        for key, label, *_rest in SCREEN_PRESETS:
            self.combo_preset.addItem(label, key)
        self.combo_preset.setStyleSheet(
            f"QComboBox {{ background-color: {theme.dialog.input_background}; color: {theme.dialog.text}; "
            f"border: 1px solid {theme.dialog.input_border}; border-radius: 6px; padding: 5px 10px; }}"
        )
        opts.addWidget(self.combo_preset, 1)
        root.addLayout(opts)

        self.chk_audio = QCheckBox("Share system audio (video / app sound)")
        self.chk_audio.setChecked(True)
        self.chk_audio.setCursor(Qt.CursorShape.PointingHandCursor)
        self.chk_audio.setStyleSheet(
            checkbox_stylesheet(theme)
            + f"QCheckBox {{ background: transparent; color: {theme.dialog.text}; padding: 2px 0; }}"
        )
        root.addWidget(self.chk_audio)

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

    def _select_monitor(self, idx: int):
        self._selected_index = int(idx)
        for card in self._cards:
            card.set_selected(card.monitor_index == self._selected_index)

    def selection(self) -> dict:
        key = self.combo_preset.currentData() or "smooth"
        preset = next((p for p in SCREEN_PRESETS if p[0] == key), SCREEN_PRESETS[0])
        return {
            "monitor_index": self._selected_index,
            "preset_key": preset[0],
            "max_width": preset[2],
            "max_height": preset[3],
            "fps": preset[4],
            "bitrate_kbps": preset[5],
            "audio_rate": preset[6],
            "audio_channels": preset[7],
            "share_audio": self.chk_audio.isChecked(),
        }


class ScreenVideoCanvas(QWidget):
    """Kanvas video screen-share: hanya merender frame terbaru (drop-to-latest), rasio aspek terjaga."""
    double_clicked = Signal()
    _frame_ready = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._pending = None       # (width, height, bgra_bytes)
        self._queued_signal = False
        self._frame_buf = None     # tahan referensi bytes agar QImage zero-copy tetap aman
        self._image = QImage()
        self._frame_ready.connect(self._consume_latest)
        self.setMinimumSize(320, 200)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    def submit_bgra(self, width: int, height: int, bgra: bytes):
        """Dipanggil dari thread decoder latar (thread-safe, menggabungkan frame bertumpuk)."""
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
                pass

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
        # Zero-copy QImage: hindari .copy() 3.6-8.3 MB tiap frame di UI thread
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
    """Mengelola sesi kirim & terima screen sharing 2-arah untuk satu panggilan aktif."""
    error_occurred = Signal(str)
    local_share_changed = Signal(bool)

    def __init__(self, call_service, canvas: ScreenVideoCanvas, parent=None):
        super().__init__(parent)
        self._calls = call_service
        self._canvas = canvas
        self._active_call_id = None

        # Outgoing state (frame pacing & audio pump berjalan di C++17 CaptureScheduler)
        self._out_stream = None
        self._out_capturer = None
        self._out_audio_cap = None
        self._out_scheduler = None
        self._sharing_local = False

        # Incoming state (dekode langsung di thread C++ screen-rx tanpa thread/queue Python ekstra)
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

    # ------------------------------------------------------------------
    # Outgoing (Monitor capture + WASAPI loopback -> ScreenOutStream)
    def start_outgoing(self, selection: dict) -> tuple:
        if not screen_native.is_available():
            return False, (
                "Native C++ screen share module is not built yet.\n"
                "Run: python scripts/build_screen_share.py --bootstrap"
            )
        self.stop_outgoing(notify=True)
        try:
            capturer = screen_native.ScreenCapturer(
                monitor_index=selection.get("monitor_index", 0),
                max_width=selection.get("max_width", 1280),
                max_height=selection.get("max_height", 720),
                fps=selection.get("fps", 30),
                bitrate_kbps=selection.get("bitrate_kbps", 2500),
                prefer_codec="h264",
            )
        except Exception as exc:
            return False, f"Could not start screen capture: {exc}"

        info = capturer.info()
        codec = int(info.get("codec", screen_native.CODEC_H264))
        width = int(info.get("width", 1280))
        height = int(info.get("height", 720))
        fps = int(info.get("fps", selection.get("fps", 30)))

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

    # ------------------------------------------------------------------
    # Incoming (ScreenInStream C++ thread -> C++ Decoder -> Zero-Copy Canvas)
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
            self._canvas.clear_frame()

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
