"""Audio telepon (Qt): mikrofon -> frame 20 ms untuk jaringan, dan frame dari jaringan -> speaker.

Perangkat dipilih melalui Settings. Pemroses PCM native mengubah format mikrofon menjadi
PCM 16 kHz mono, menerapkan volume, dan mengumpulkan frame 20 ms.

- Mikrofon: dibaca tiap 10 ms, dipotong menjadi frame FRAME_BYTES (640 byte = 20 ms) lalu diberikan ke
  `send_frame` (CallService.send_audio_frame, yang mengenkripsi dan mengirim lewat UDP).
- Speaker: sink diisi dari `pull_frame` (CallService.pull_playback_frame, dari jitter buffer) secukupnya
  agar antrean speaker tetap ~2 frame. Jadi kecepatan putar diatur jam perangkat audio, bukan timer UI,
  dan antrean pendek menjaga jeda tetap kecil.
"""
from collections import deque

from PySide6.QtCore import QCoreApplication, QObject, Qt, QTimer, Signal
from PySide6.QtMultimedia import QAudioDevice, QAudioFormat, QAudioSink, QAudioSource

from config import reader as configreader
from data import userdata
from networking.call_media import FRAME_BYTES
from networking.sanitize import VOICE_SAMPLE_RATE

from . import _call_audio_native
from .voice import (MIC_PERMISSION_DENIED_MSG, _candidate_formats, _fmt_name,
                    resolve_device, voice_format)

from PySide6.QtCore import QMicrophonePermission

TICK_MS = 10
MIC_BUFFER_US = 30_000                   # antrean mikrofon di perangkat: 30 ms (low-latency)
SINK_BUFFER_US = 50_000                  # antrean speaker maksimum: 50 ms (low-latency)
PLAYOUT_TARGET_BYTES = FRAME_BYTES * 2   # yang dijaga di antrean speaker: 40 ms


def _device_id_utf8(device) -> str:
    try:
        if device is None or device.isNull():
            return ""
        return bytes(device.id().data()).decode("utf-8", errors="ignore")
    except Exception:
        return ""


class CallAudio(QObject):
    failed = Signal(str)                 # pesan untuk user; pemanggil mengakhiri panggilan
    warning = Signal(str)                # peringatan non-fatal (mis. tanpa mic/speaker); panggilan tetap berjalan
    _native_warn = Signal(str, str)      # thread-safe relay peringatan putus perangkat dari thread WASAPI

    def __init__(self, send_frame, pull_frame, parent=None):
        super().__init__(parent)
        self._send_frame = send_frame
        self._pull_frame = pull_frame
        self._native_stream = None
        self._source = None
        self._io = None
        self._capture = None
        self._conv = None
        self._sink = None
        self._out = None
        self._acc = bytearray()
        self._out_pending = bytearray()
        self._speaker_volume_override = None
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._vol_timer = QTimer(self)
        self._vol_timer.setInterval(200)
        self._vol_timer.timeout.connect(self._sync_native_volumes)
        self._native_warn.connect(self._handle_native_warn)
        self.active = False
        self.has_mic = False
        self.has_speaker = False
        self.warning_message = ""

    def _on_native_warn_thread(self, kind: str, msg: str):
        try:
            self._native_warn.emit(kind, msg)
        except RuntimeError:
            pass

    def _handle_native_warn(self, kind: str, msg: str):
        if not self.active:
            return
        if kind == "mic":
            self.has_mic = False
        elif kind == "speaker":
            self.has_speaker = False
        self.warning_message = msg
        userdata.log(f"[WARN] Call audio (WASAPI): {msg}")
        self.warning.emit(msg)

    def _sync_native_volumes(self):
        if self._native_stream is None:
            return
        mic_vol = self._read_volume(configreader.get_mic_volume)
        spk_vol = self._current_speaker_volume()
        _call_audio_native.set_voice_volumes(self._native_stream, mic_vol, spk_vol)

    # ------------------------------------------------------------------
    def start(self) -> bool:
        if self.active or self._source is not None or self._sink is not None or self._native_stream is not None:
            self.stop()
        mic, speaker = resolve_device("input"), resolve_device("output")
        mic_missing = mic.isNull()
        speaker_missing = speaker.isNull()
        issues = []

        mic_allowed = False
        if mic_missing:
            issues.append("No microphone detected — the other person cannot hear you.")
        else:
            app = QCoreApplication.instance()
            if QMicrophonePermission is not None and app is not None \
                    and app.checkPermission(QMicrophonePermission()) != Qt.PermissionStatus.Granted:
                issues.append("Microphone access denied — the other person cannot hear you.")
            else:
                mic_allowed = True

        # Gunakan dedicated event-driven WASAPI thread C++ untuk perangkat nyata (bebas jitter UI Qt)
        use_native_mic = mic_allowed and isinstance(mic, QAudioDevice)
        use_native_spk = (not speaker_missing) and isinstance(speaker, QAudioDevice)
        if (use_native_mic or use_native_spk) and hasattr(_call_audio_native, "start_voice_stream"):
            try:
                mic_vol = self._read_volume(configreader.get_mic_volume)
                spk_vol = self._current_speaker_volume()
                cap, nat_mic, nat_spk, _merr, _serr = _call_audio_native.start_voice_stream(
                    _device_id_utf8(mic) if use_native_mic else "",
                    _device_id_utf8(speaker) if use_native_spk else "",
                    self._send_frame,
                    self._pull_frame,
                    self._on_native_warn_thread,
                    mic_vol,
                    spk_vol,
                    1 if use_native_mic else 0,
                    1 if use_native_spk else 0,
                )
                if nat_mic or nat_spk:
                    self._native_stream = cap
                    self.has_mic = bool(nat_mic)
                    self.has_speaker = bool(nat_spk)
                    self._vol_timer.start()
                    userdata.log(f"[INFO] Call: dedicated native WASAPI threads started (mic={nat_mic}, speaker={nat_spk})")
                else:
                    _call_audio_native.stop_voice_stream(cap)
            except Exception as e:
                userdata.log(f"[WARN] Call: native WASAPI init failed ({e}); falling back to Qt audio.")

        # Fallback Qt per arah (dipakai bila driver WASAPI gagal atau pada mock unit test)
        if mic_allowed and not self.has_mic:
            last_error = "unknown"
            for fmt in _candidate_formats(mic):
                source = QAudioSource(mic, fmt, self)
                source.setBufferSize(fmt.bytesForDuration(MIC_BUFFER_US))
                io = source.start()
                error = source.error()
                ok = io is not None and error.name == "NoError"
                userdata.log(f"[INFO] Call: microphone {_fmt_name(fmt)} -> {'OK' if ok else error.name}")
                if ok:
                    self._source, self._io = source, io
                    self.has_mic = True
                    self._capture = _call_audio_native.new_capture(
                        fmt.sampleRate(), max(1, fmt.channelCount()), fmt.sampleFormat().name,
                        VOICE_SAMPLE_RATE, FRAME_BYTES,
                    )
                    break
                last_error = error.name
                source.stop()
                source.deleteLater()
            if not self.has_mic:
                issues.append(f"Microphone could not be opened (error: {last_error}) — the other person cannot hear you.")

        if speaker_missing:
            issues.append("No speaker or headphones detected — you will not hear audio.")
        elif not self.has_speaker:
            sink_format = voice_format()
            sink = QAudioSink(speaker, sink_format, self)
            sink.setBufferSize(sink_format.bytesForDuration(SINK_BUFFER_US))
            out = sink.start()
            sink_err = sink.error()
            if out is None or sink_err.name != "NoError":
                sink.stop()
                sink.deleteLater()
                issues.append(f"Speaker could not be opened (error: {sink_err.name}) — you will not hear audio.")
            else:
                self._sink = sink
                self._out = out
                self.has_speaker = True

        if mic_missing and speaker_missing:
            self.warning_message = "No microphone or speaker detected — call continues without audio."
        else:
            self.warning_message = " ".join(issues)

        if self.warning_message:
            userdata.log(f"[WARN] Call audio: {self.warning_message}")
            self.warning.emit(self.warning_message)

        self.active = True
        if self._source is not None or self._sink is not None:
            self._timer.start()
        return True

    def set_speaker_volume(self, percent: int):
        """Atur volume suara panggilan telepon secara langsung selama call (0..200%)."""
        self._speaker_volume_override = max(0, min(200, int(percent)))
        self._sync_native_volumes()

    def _current_speaker_volume(self) -> int:
        if self._speaker_volume_override is not None:
            return self._speaker_volume_override
        return self._read_volume(configreader.get_speaker_volume)

    def stop(self):
        self._timer.stop()
        self._vol_timer.stop()
        self.active = False
        self.has_mic = False
        self.has_speaker = False
        self.warning_message = ""
        ns, self._native_stream = self._native_stream, None
        if ns is not None:
            try:
                _call_audio_native.stop_voice_stream(ns)
            except Exception:
                pass
        for device in (self._source, self._sink):
            if device is not None:
                device.stop()
                device.deleteLater()
        self._source = self._io = self._sink = self._out = None
        self._capture = None
        self._out_pending = bytearray()

    @staticmethod
    def _read_volume(getter) -> int:
        lock = getattr(configreader, "_config_lock", None)
        if lock is not None:
            with lock:
                return getter()
        return getter()

    # ------------------------------------------------------------------
    def _tick(self):
        self._drain_microphone()
        self._fill_speaker()
        error = self._source.error() if self._source is not None else None
        if error is not None and error.name == "FatalError":
            self._source.stop()
            self._source.deleteLater()
            self._source = self._io = None
            self._capture = None
            self.has_mic = False
            if self._sink is None:
                self._timer.stop()
            self.warning_message = "Microphone disconnected — the other person cannot hear you."
            self.warning.emit(self.warning_message)
        sink_err = self._sink.error() if self._sink is not None else None
        if sink_err is not None and sink_err.name == "FatalError":
            self._sink.stop()
            self._sink.deleteLater()
            self._sink = self._out = None
            self._out_pending = bytearray()
            self.has_speaker = False
            if self._source is None:
                self._timer.stop()
            self.warning_message = "Speaker or headphones disconnected — you will not hear audio."
            self.warning.emit(self.warning_message)

    def _drain_microphone(self):
        if self._io is None:
            return
        self._feed(bytes(self._io.readAll().data()))

    def _feed(self, raw: bytes):
        """Mentah dari mikrofon -> PCM 16 kHz mono -> frame utuh 20 ms ke jaringan."""
        if not raw:
            return
        volume = self._read_volume(configreader.get_mic_volume)
        if self._capture is not None:
            for frame in _call_audio_native.capture_frames(self._capture, raw, volume):
                self._send_frame(frame)
            return
        if self._conv is not None:
            pcm = self._conv.feed(raw)
            if volume != 100:
                pcm = _call_audio_native.scale_pcm(pcm, volume)
            self._acc += pcm
            while len(self._acc) >= FRAME_BYTES:
                frame = bytes(self._acc[:FRAME_BYTES])
                del self._acc[:FRAME_BYTES]
                self._send_frame(frame)

    def _fill_speaker(self):
        if self._sink is None or self._out is None:
            return
        free = self._sink.bytesFree()
        queued = max(0, self._sink.bufferSize() - free)
        if self._out_pending:
            pending = bytes(self._out_pending)
            written = self._out.write(pending)
            if isinstance(written, int):
                if written <= 0:
                    return
                del self._out_pending[:written]
                free = max(0, free - written)
                queued += written
                if self._out_pending:
                    return
            else:
                self._out_pending.clear()
                free = max(0, free - len(pending))
                queued += len(pending)
        volume = self._current_speaker_volume()
        while queued < PLAYOUT_TARGET_BYTES and free >= FRAME_BYTES:
            frame = self._pull_frame()
            if volume != 100:
                frame = _call_audio_native.scale_pcm(frame, volume)
            written = self._out.write(frame)
            if isinstance(written, int):
                if written <= 0:
                    self._out_pending = bytearray(frame)
                    break
                if written < len(frame):
                    self._out_pending = bytearray(frame[written:])
                    free = max(0, free - written)
                    queued += written
                    break
                free = max(0, free - written)
                queued += written
            else:
                free -= FRAME_BYTES
                queued += FRAME_BYTES


class ScreenAudioPlayer(QObject):
    """Pemutar audio sistem (suara video share screen) independen dengan slider volume & mute sendiri."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sink = None
        self._out = None
        self._rate = 0
        self._channels = 0
        self._volume = 100
        self._muted = False
        self._queue = deque(maxlen=4)    # maks ~80 ms buffer agar tetap sinkron dengan video (low-latency)
        self._pending = bytearray()
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._drain)
        self.active = False

    def start(self, sample_rate: int = 48000, channels: int = 2) -> bool:
        rate = 24000 if int(sample_rate) == 24000 else 48000
        ch = 1 if int(channels) == 1 else 2
        if self.active and self._rate == rate and self._channels == ch:
            return True
        self.stop()
        speaker = resolve_device("output")
        if speaker.isNull():
            return False
        fmt = QAudioFormat()
        fmt.setSampleRate(rate)
        fmt.setChannelCount(ch)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        sink = QAudioSink(speaker, fmt, self)
        sink.setBufferSize(fmt.bytesForDuration(60_000))
        io = sink.start()
        if io is None or sink.error().name != "NoError":
            sink.stop()
            sink.deleteLater()
            return False
        self._sink = sink
        self._out = io
        self._rate = rate
        self._channels = ch
        self.active = True
        self._timer.start()
        return True

    def stop(self):
        self._timer.stop()
        self.active = False
        if self._sink is not None:
            self._sink.stop()
            self._sink.deleteLater()
        self._sink = None
        self._out = None
        self._queue.clear()
        self._pending.clear()

    def set_volume(self, percent: int):
        self._volume = max(0, min(100, int(percent)))

    def set_muted(self, muted: bool):
        self._muted = bool(muted)

    def push_pcm(self, pcm: bytes, sample_rate: int = 48000, channels: int = 2):
        """Dipanggil dari thread jaringan screen-rx (thread-safe via deque)."""
        if not pcm:
            return
        self._queue.append((pcm, int(sample_rate), int(channels)))

    def _drain(self):
        if self._sink is None or self._out is None:
            return
        while self._queue:
            pcm, rate, ch = self._queue.popleft()
            if rate != self._rate or ch != self._channels:
                if not self.start(rate, ch):
                    return
                self._queue.appendleft((pcm, rate, ch))
                return
            if self._muted or self._volume <= 0:
                continue
            if self._volume != 100:
                pcm = _call_audio_native.scale_pcm(pcm, self._volume)
            self._pending += pcm
        if not self._pending:
            return
        # Cegah antrean menumpuk lebih dari ~70 ms agar tetap sinkron dengan video.
        max_buf = max(2048, self._rate * self._channels * 2 // 14)
        if len(self._pending) > max_buf:
            del self._pending[:len(self._pending) - max_buf]
        free = self._sink.bytesFree()
        if free <= 0:
            return
        chunk = bytes(self._pending[:free])
        written = self._out.write(chunk)
        if isinstance(written, int) and written > 0:
            del self._pending[:written]
        elif not isinstance(written, int):
            del self._pending[:len(chunk)]
