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
from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QAudioSource

from config import reader as configreader
from data import userdata
from networking.call_media import FRAME_BYTES
from networking.sanitize import VOICE_SAMPLE_RATE

from .voice import (MIC_PERMISSION_DENIED_MSG, _candidate_formats, _fmt_name, _PcmConverter,
                    apply_mic_volume, resolve_device, voice_format)

try:
    from . import _call_audio_native
except ImportError:
    _call_audio_native = None

from PySide6.QtCore import QMicrophonePermission

TICK_MS = 10
MIC_BUFFER_US = 60_000                   # antrean mikrofon di perangkat: 60 ms
SINK_BUFFER_US = 100_000                 # antrean speaker maksimum: 100 ms
PLAYOUT_TARGET_BYTES = FRAME_BYTES * 2   # yang dijaga di antrean speaker: 40 ms


class CallAudio(QObject):
    failed = Signal(str)                 # pesan untuk user; pemanggil mengakhiri panggilan

    def __init__(self, send_frame, pull_frame, parent=None):
        super().__init__(parent)
        self._send_frame = send_frame
        self._pull_frame = pull_frame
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
        self.active = False

    # ------------------------------------------------------------------
    def start(self) -> bool:
        if self.active or self._source is not None or self._sink is not None:
            self.stop()
        mic, speaker = resolve_device("input"), resolve_device("output")
        if mic.isNull():
            self.failed.emit("No microphone was found. Connect a microphone and try again.")
            return False
        if speaker.isNull():
            self.failed.emit("No speaker or headphones were found.")
            return False
        app = QCoreApplication.instance()
        if QMicrophonePermission is not None and app is not None \
                and app.checkPermission(QMicrophonePermission()) != Qt.PermissionStatus.Granted:
            self.failed.emit(MIC_PERMISSION_DENIED_MSG)
            return False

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
                if _call_audio_native is None:
                    self._conv = _PcmConverter(fmt)
                    userdata.log("[INFO] Call: using the Python PCM processor (native extension unavailable).")
                else:
                    self._capture = _call_audio_native.new_capture(
                        fmt.sampleRate(), max(1, fmt.channelCount()), fmt.sampleFormat().name,
                        VOICE_SAMPLE_RATE, FRAME_BYTES,
                    )
                break
            last_error = error.name
            source.stop()
            source.deleteLater()
        if self._source is None:
            self.failed.emit(f"The microphone could not be opened (error: {last_error}). Check that no other "
                             "program is using it exclusively.")
            return False

        sink_format = voice_format()
        self._sink = QAudioSink(speaker, sink_format, self)
        self._sink.setBufferSize(sink_format.bytesForDuration(SINK_BUFFER_US))
        self._out = self._sink.start()
        sink_err = self._sink.error()
        if self._out is None or sink_err.name != "NoError":
            self.stop()
            self.failed.emit(f"The speaker could not be opened (error: {sink_err.name}).")
            return False
        self.active = True
        self._timer.start()
        return True

    def set_speaker_volume(self, percent: int):
        """Atur volume suara panggilan telepon secara langsung selama call (0..200%)."""
        self._speaker_volume_override = max(0, min(200, int(percent)))

    def _current_speaker_volume(self) -> int:
        if self._speaker_volume_override is not None:
            return self._speaker_volume_override
        return self._read_volume(configreader.get_speaker_volume)

    def stop(self):
        self._timer.stop()
        self.active = False
        for device in (self._source, self._sink):
            if device is not None:
                device.stop()
                device.deleteLater()
        self._source = self._io = self._sink = self._out = self._conv = None
        self._capture = None
        self._acc = bytearray()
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
            self.stop()
            self.failed.emit("The microphone stopped working. Check that it is still connected.")
            return
        sink_err = self._sink.error() if self._sink is not None else None
        if sink_err is not None and sink_err.name == "FatalError":
            self.stop()
            self.failed.emit("The speaker or headphones stopped working. Check that it is still connected.")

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
        if self._conv is None:
            return
        pcm = apply_mic_volume(self._conv.feed(raw), volume)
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
                scale = _call_audio_native.scale_pcm if _call_audio_native is not None else apply_mic_volume
                frame = scale(frame, volume)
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
        self._queue = deque(maxlen=12)   # maks ~240 ms buffer agar tetap sinkron dengan video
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
        sink.setBufferSize(fmt.bytesForDuration(160_000))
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
                scale = _call_audio_native.scale_pcm if _call_audio_native is not None else apply_mic_volume
                pcm = scale(pcm, self._volume)
            self._pending += pcm
        if not self._pending:
            return
        # Cegah antrean menumpuk lebih dari ~200 ms.
        max_buf = max(4096, self._rate * self._channels * 2 // 5)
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
