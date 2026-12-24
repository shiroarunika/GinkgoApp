"""Rekam dan putar pesan suara (QtMultimedia). Format tunggal: WAV PCM 16-bit mono 16 kHz.

- VoiceRecorder : rekam dari mikrofon ke file WAV di VOICE_DIR (maks VOICE_MAX_SECONDS).
- VoicePlayer   : putar satu file WAV lewat QAudioSink, bisa jeda dan geser (seek). Hanya satu
                  pesan suara yang diputar pada satu waktu.
- Mikrofon dibuka dengan format ASLI perangkat (preferredFormat) lalu dikonversi sendiri ke WAV
  16 kHz mono (_PcmConverter), karena membuka langsung 16 kHz sering gagal di backend WASAPI Qt.
- Pemilihan perangkat: [audio] input_device / output_device di config.conf (id perangkat hex);
  kosong atau perangkat sudah tidak ada = bawaan sistem.
"""
import os
import struct
import time

from PySide6.QtCore import (QBuffer, QByteArray, QCoreApplication, QIODevice,
                            QMicrophonePermission, QObject, QTimer, Qt, Signal)
from PySide6.QtMultimedia import QAudio, QAudioFormat, QAudioSink, QAudioSource, QMediaDevices

from config import reader as configreader
from data import userdata
from networking.sanitize import (VOICE_HEADER_BYTES, VOICE_MAX_SECONDS, VOICE_SAMPLE_RATE,
                                 VOICENOTE_SAMPLE_RATE, voicenote_duration_ms,
                                 voicenote_sample_rate)

from . import _call_audio_native

BYTES_PER_MS = VOICENOTE_SAMPLE_RATE * 2 // 1000  # 16 byte per milidetik (128 kbps)
MIN_RECORD_MS = 500                               # rekaman lebih pendek dari ini dibuang
SILENCE_PEAK = 2                                  # puncak amplitudo <= ini dianggap tidak ada suara


def voice_format(sample_rate: int = VOICE_SAMPLE_RATE) -> QAudioFormat:
    fmt = QAudioFormat()
    fmt.setSampleRate(int(sample_rate))
    fmt.setChannelCount(1)
    fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
    return fmt


def format_ms(ms: int) -> str:
    total = max(0, int(ms)) // 1000
    return f"{total // 60}:{total % 60:02d}"


# ----------------------------------------------------------------------
# Perangkat
def device_id_hex(device) -> str:
    return bytes(device.id().data()).hex()


def list_devices(kind: str) -> list:
    """kind: "input" (mikrofon) | "output" (speaker). Daftar QAudioDevice."""
    return list(QMediaDevices.audioInputs() if kind == "input" else QMediaDevices.audioOutputs())


def default_device(kind: str):
    return QMediaDevices.defaultAudioInput() if kind == "input" else QMediaDevices.defaultAudioOutput()


def make_device_watcher(parent=None) -> QMediaDevices:
    """Objek yang memberi sinyal audioInputsChanged / audioOutputsChanged saat perangkat dicolok/dicabut."""
    return QMediaDevices(parent)


def resolve_device(kind: str):
    """Perangkat yang SEDANG dipakai: pilihan user kalau masih ada, kalau tidak bawaan sistem.
    Bisa QAudioDevice kosong (isNull()) kalau komputer tidak punya perangkat itu."""
    saved = configreader.get_audio_device(kind)
    if saved:
        for dev in list_devices(kind):
            if device_id_hex(dev) == saved:
                return dev
    return default_device(kind)


# ----------------------------------------------------------------------
# Format mikrofon -> format pesan suara
_SUPPORTED_FORMATS = frozenset({"Int16", "Int32", "UInt8", "Float"})


def _fmt_name(fmt: QAudioFormat) -> str:
    return f"{fmt.sampleRate()}Hz/{fmt.channelCount()}ch/{fmt.sampleFormat().name}"


def _candidate_formats(device) -> list:
    """Urutan format yang dicoba: format asli perangkat dulu, lalu format umum."""
    cands = [device.preferredFormat(), voice_format()]
    for rate, ch in ((48000, 1), (44100, 1), (48000, 2), (44100, 2)):
        f = QAudioFormat()
        f.setSampleRate(rate)
        f.setChannelCount(ch)
        f.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        cands.append(f)
    seen, out = set(), []
    for f in cands:
        key = (f.sampleRate(), f.channelCount(), f.sampleFormat().name)
        if key in seen or f.sampleFormat().name not in _SUPPORTED_FORMATS or f.sampleRate() <= 0:
            continue
        seen.add(key)
        out.append(f)
    return out


# ----------------------------------------------------------------------
def write_wav(path: str, pcm: bytes, sample_rate: int = VOICENOTE_SAMPLE_RATE) -> None:
    """Tulis WAV berheader kanonis 44 byte (default 8 kHz 16-bit mono = 128 kbps)."""
    rate = int(sample_rate)
    n = len(pcm)
    header = (b"RIFF" + struct.pack("<I", 36 + n) + b"WAVEfmt "
              + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
              + b"data" + struct.pack("<I", n))
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(header)
        f.write(pcm)
    userdata.replace_file(tmp, path)


MIC_PERMISSION_DENIED_MSG = (
    "Microphone access was denied. Enable microphone access for desktop apps in "
    "Windows Settings > Privacy & security > Microphone, then try again."
)


def ensure_microphone_permission(context: QObject, on_granted, on_denied) -> None:
    """Pastikan izin mikrofon sudah diberikan sebelum membuka QAudioSource."""
    app = QCoreApplication.instance()
    if app is None:
        on_granted()
        return
    perm = QMicrophonePermission()
    status = app.checkPermission(perm)
    if status == Qt.PermissionStatus.Granted:
        on_granted()
        return
    if status == Qt.PermissionStatus.Denied:
        userdata.log("[WARN] Voice: microphone permission denied")
        on_denied(MIC_PERMISSION_DENIED_MSG)
        return
    userdata.log("[INFO] Voice: requesting microphone permission")

    def _on_result(result):
        if result.status() == Qt.PermissionStatus.Granted:
            on_granted()
        else:
            userdata.log(f"[WARN] Voice: microphone permission request ended with {result.status().name}")
            on_denied(MIC_PERMISSION_DENIED_MSG)

    app.requestPermission(perm, context, _on_result)


def call_audio_device_warning(mic_device=None, speaker_device=None) -> str:
    """Pesan peringatan non-fatal bila mikrofon/speaker tidak tersedia atau izin ditolak."""
    mic = resolve_device("input") if mic_device is None else mic_device
    speaker = resolve_device("output") if speaker_device is None else speaker_device
    mic_missing = mic.isNull()
    speaker_missing = speaker.isNull()
    if mic_missing and speaker_missing:
        return "No microphone or speaker detected — call continues without audio."
    issues = []
    if mic_missing:
        issues.append("No microphone detected — the other person cannot hear you.")
    else:
        app = QCoreApplication.instance()
        if QMicrophonePermission is not None and app is not None \
                and app.checkPermission(QMicrophonePermission()) != Qt.PermissionStatus.Granted:
            issues.append("Microphone access denied — the other person cannot hear you.")
    if speaker_missing:
        issues.append("No speaker or headphones detected — you will not hear audio.")
    return " ".join(issues)


def apply_mic_volume(pcm: bytes, volume_percent: int) -> bytes:
    """Skala PCM 16-bit mono signed (0..200%) via C _call_audio_native. 100% = tanpa perubahan."""
    if not pcm or volume_percent == 100:
        return pcm
    return _call_audio_native.scale_pcm(pcm, max(0, min(200, int(volume_percent))))


class VoiceRecorder(QObject):
    tick = Signal(int)            # durasi rekaman sejauh ini (ms)
    limit_reached = Signal()      # sudah mencapai VOICE_MAX_SECONDS (pemanggil memanggil finish())
    failed = Signal(str)          # pesan untuk user

    def __init__(self, parent=None):
        super().__init__(parent)
        self._source = None
        self._io = None
        self._pcm = bytearray()
        self._capture = None
        self._raw_bytes = 0
        self._ticks = 0
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._on_tick)
        self.active = False

    def start(self, device) -> bool:
        if self.active or self._source is not None:
            self.cancel()
        if device is None or device.isNull():
            self.failed.emit("No microphone was found. Connect a microphone and try again.")
            return False
        app = QCoreApplication.instance()
        if app is not None and app.checkPermission(QMicrophonePermission()) != Qt.PermissionStatus.Granted:
            userdata.log("[WARN] Voice: start() blocked because microphone permission is not granted")
            self.failed.emit(MIC_PERMISSION_DENIED_MSG)
            return False
        userdata.log(f"[INFO] Voice: opening microphone '{device.description()}', "
                     f"preferred {_fmt_name(device.preferredFormat())}")
        source = io = fmt = None
        last_err = "unknown"
        for cand in _candidate_formats(device):
            src_try = QAudioSource(device, cand, self)
            io_try = src_try.start()
            err = src_try.error()
            ok = io_try is not None and err.name == "NoError"
            userdata.log(f"[INFO] Voice: try {_fmt_name(cand)} -> {'OK' if ok else err.name}")
            if ok:
                source, io, fmt = src_try, io_try, cand
                break
            last_err = err.name
            src_try.stop()
            src_try.deleteLater()
        if source is None:
            self.failed.emit(f"The microphone could not be opened (error: {last_err}, device: "
                             f"{device.description()}). Check that no other program is using it "
                             "exclusively and that Windows allows desktop apps to use the microphone.")
            return False
        try:
            self._capture = _call_audio_native.new_capture(
                fmt.sampleRate(), max(1, fmt.channelCount()), fmt.sampleFormat().name,
                VOICENOTE_SAMPLE_RATE, BYTES_PER_MS * 20,
            )
        except Exception:
            source.stop()
            source.deleteLater()
            raise
        self._source, self._io = source, io
        self._pcm = bytearray()
        self._raw_bytes = 0
        self._ticks = 0
        self.active = True
        self._timer.start()
        return True

    def _drain(self):
        if self._io is not None and self._capture is not None:
            raw = bytes(self._io.readAll().data())
            self._raw_bytes += len(raw)
            if raw:
                vol = configreader.get_mic_volume()
                for frame in _call_audio_native.capture_frames(self._capture, raw, vol):
                    self._pcm += frame

    def _elapsed_ms(self) -> int:
        return len(self._pcm) // BYTES_PER_MS

    def _on_tick(self):
        self._drain()
        self._ticks += 1
        err = self._source.error() if self._source is not None else None
        if err is not None and err.name != "NoError" and (self._raw_bytes == 0 or err.name == "FatalError"):
            userdata.log(f"[WARN] Voice: capture error {err.name} after {self._raw_bytes} bytes")
            self.cancel()
            self.failed.emit(f"The microphone stopped working (error: {err.name}). "
                             "Check that it is still connected and not used exclusively by another program.")
            return
        if self._ticks == 20 and self._raw_bytes == 0:       # 2 detik tanpa satu byte pun
            userdata.log("[WARN] Voice: no audio data received within 2 seconds")
            self.cancel()
            self.failed.emit("The microphone opened but no audio arrived. It may be blocked by Windows "
                             "privacy settings or taken exclusively by another program.")
            return
        ms = self._elapsed_ms()
        self.tick.emit(ms)
        if ms >= VOICE_MAX_SECONDS * 1000:
            self._timer.stop()
            self.limit_reached.emit()

    def _teardown(self):
        self._timer.stop()
        self._drain()
        if self._source is not None:
            self._source.stop()
            self._source.deleteLater()
        self._source = self._io = self._capture = None
        self.active = False

    def cancel(self):
        self._teardown()
        self._pcm = bytearray()

    def finish(self) -> str:
        """Hentikan dan simpan. Return path WAV, atau "" kalau terlalu pendek / tanpa suara / gagal
        (alasannya dikirim lewat sinyal failed)."""
        self._teardown()
        pcm = bytes(self._pcm[: VOICE_MAX_SECONDS * VOICENOTE_SAMPLE_RATE * 2])
        self._pcm = bytearray()
        pcm = pcm[: len(pcm) // 2 * 2]
        if len(pcm) // BYTES_PER_MS < MIN_RECORD_MS:
            self.failed.emit("The recording was too short, so it was not sent.")
            return ""
        samples = memoryview(pcm).cast("h")
        if max((abs(s) for s in samples), default=0) <= SILENCE_PEAK:
            self.failed.emit("No sound was captured, so nothing was sent. Check the microphone selected in "
                             "Settings > Mic, and that it is not muted or blocked in Windows privacy settings.")
            return ""
        os.makedirs(userdata.VOICE_DIR, exist_ok=True)
        path = os.path.join(userdata.VOICE_DIR, time.strftime("voice_%Y%m%d_%H%M%S") + ".wav")
        path = userdata.unique_path(path)
        try:
            write_wav(path, pcm)
        except OSError as e:
            self.failed.emit(f"The recording could not be saved: {e}")
            return ""
        return path


# ----------------------------------------------------------------------
_current_player = None     # pesan suara yang sedang diputar (satu pada satu waktu)


class VoicePlayer(QObject):
    position = Signal(int)        # posisi putar (ms)
    state_changed = Signal(bool)  # True = sedang memutar
    finished = Signal()           # sampai di akhir; posisi kembali ke 0

    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self._path = path
        self.duration_ms = max(0, voicenote_duration_ms(path))
        self._sample_rate = voicenote_sample_rate(path) if self.duration_ms > 0 else VOICENOTE_SAMPLE_RATE
        self._pcm = None          # dimuat lazy saat pertama kali diputar (hemat RAM di chat panjang)
        self._buf = None
        self._sink = None
        self._playing = False
        self._pos_ms = 0          # posisi saat ini kalau tidak memutar
        self._base_ms = 0         # posisi awal sesi putar yang sedang berjalan
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._on_tick)
        self.destroyed.connect(self._on_destroyed)

    def _ensure_pcm(self) -> bool:
        if self._pcm is not None:
            return bool(self._pcm)
        if self.duration_ms <= 0 or not self._path:
            self._pcm = b""
            return False
        try:
            with open(self._path, "rb") as f:
                f.seek(VOICE_HEADER_BYTES)
                self._pcm = f.read()
        except OSError:
            self._pcm = b""
            self.duration_ms = 0
            return False
        return bool(self._pcm)

    def _on_destroyed(self, *_args):
        global _current_player
        if _current_player is self:
            _current_player = None

    @property
    def playable(self) -> bool:
        return self.duration_ms > 0

    @property
    def playing(self) -> bool:
        return self._playing

    def current_ms(self) -> int:
        if self._playing and self._sink is not None:
            return min(self.duration_ms, self._base_ms + self._sink.processedUSecs() // 1000)
        return self._pos_ms

    def toggle(self):
        if self._playing:
            self.pause()
        else:
            self.play()

    def play(self):
        global _current_player
        if not self.playable:
            return
        if _current_player is not None and _current_player is not self:
            try:
                _current_player.pause()
            except RuntimeError:
                _current_player = None        # bubble pemutar lama sudah dibuang (chat dimuat ulang)
        if self._pos_ms >= self.duration_ms - 20:
            self._pos_ms = 0
        if not self._start_sink(self._pos_ms):
            return
        _current_player = self
        self._playing = True
        self._timer.start()
        self.state_changed.emit(True)

    def _start_sink(self, from_ms: int) -> bool:
        self._stop_sink()
        if not self._ensure_pcm():
            return False
        device = resolve_device("output")
        if device.isNull():
            return False
        self._base_ms = from_ms
        bytes_per_ms = self._sample_rate * 2 // 1000
        offset = (from_ms * bytes_per_ms) & ~1
        # Buat QAudioSink SEBELUM QBuffer agar saat QObject::~QObject() menghancurkan child sesuai
        # urutan pembuatan, sink dihentikan/dihapus lebih dulu daripada buffer yang dibacanya.
        sink = QAudioSink(device, voice_format(self._sample_rate), self)
        buf = QBuffer(self)
        vol_lock = getattr(configreader, "_config_lock", None)
        if vol_lock is not None:
            with vol_lock:
                spk_vol = configreader.get_speaker_volume()
        else:
            spk_vol = configreader.get_speaker_volume()
        scaled = apply_mic_volume(self._pcm, spk_vol)
        buf.setData(QByteArray(scaled))
        buf.open(QIODevice.OpenModeFlag.ReadOnly)
        buf.seek(offset)
        sink.start(buf)
        if sink.error().name != "NoError":
            sink.stop()
            sink.deleteLater()
            buf.close()
            buf.deleteLater()
            return False
        self._sink = sink
        self._buf = buf
        return True

    def _stop_sink(self):
        if self._sink is not None:
            self._sink.stop()
            self._sink.deleteLater()
            self._sink = None
        if self._buf is not None:
            self._buf.close()
            self._buf.deleteLater()
            self._buf = None

    def pause(self):
        global _current_player
        if not self._playing:
            return
        self._pos_ms = self.current_ms()
        self._playing = False
        self._timer.stop()
        self._stop_sink()
        if _current_player is self:
            _current_player = None
        self.state_changed.emit(False)
        self.position.emit(self._pos_ms)

    def stop(self):
        """Berhenti total (mis. bubble dibuang)."""
        global _current_player
        self._playing = False
        self._timer.stop()
        self._stop_sink()
        if _current_player is self:
            _current_player = None

    def seek(self, ms: int):
        ms = max(0, min(int(ms), self.duration_ms))
        if self._playing:
            if not self._start_sink(ms):
                self.pause()
                return
        else:
            self._pos_ms = ms
        self.position.emit(ms)

    def _on_tick(self):
        global _current_player
        ms = self.current_ms()
        sink_stopped = False
        if self._sink is not None:
            err = self._sink.error()
            st = self._sink.state()
            if err.name != "NoError" or st == QAudio.State.StoppedState:
                sink_stopped = True
        # Sink yang kehabisan data (buffer di ujung), error/tercabut, atau mencapai durasi = selesai.
        if ms >= self.duration_ms - 30 or self._sink is None or sink_stopped:
            self._playing = False
            self._timer.stop()
            self._stop_sink()
            if _current_player is self:
                _current_player = None
            self._pos_ms = 0
            self.state_changed.emit(False)
            self.position.emit(0)
            self.finished.emit()
            return
        self.position.emit(ms)
