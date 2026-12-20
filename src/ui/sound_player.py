"""Pemutar suara notifikasi custom (QtMultimedia) dan pembaca durasi untuk impor.

Pemutar HARUS dibuat di thread GUI (ensure_player), tetapi notifikasi datang dari thread jaringan.
Karena itu notif_helper hanya memegang fungsi `request`, yang memancarkan signal Qt; signal itu
sampai di thread GUI lewat antrean, sehingga aman dipanggil dari thread mana pun.

- Hanya MAX_PLAY_MS pertama yang diputar; suara yang lebih panjang dipotong saat diputar.
- Notifikasi yang datang saat suara sebelumnya masih berbunyi tidak diputar lagi (tidak saling
  memotong); pratinjau di Settings sebaliknya menghentikan suara yang sedang berbunyi.
- Keluaran selalu ke perangkat bawaan sistem, sama seperti suara bawaan Windows.
"""
import os

from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, QTimer, QUrl, Qt, Signal, Slot
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

from data import userdata
from utils import notif_helper, notif_sound

PROBE_TIMEOUT_MS = 4000


class NotificationSoundPlayer(QObject):
    _play_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._output = QAudioOutput(self)
        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._output)
        self._loaded = ""
        self._warned = set()
        self._cutoff = QTimer(self)
        self._cutoff.setSingleShot(True)
        self._cutoff.setInterval(notif_sound.MAX_PLAY_MS)
        self._cutoff.timeout.connect(self.stop)
        self._player.errorOccurred.connect(self._on_error)
        self._play_requested.connect(self._on_request, Qt.ConnectionType.QueuedConnection)

    # ------------------------------------------------------------------
    def request(self, path: str):
        """Dari thread mana pun: putar `path` kalau tidak ada suara yang sedang berbunyi."""
        self._play_requested.emit(path)

    def preview(self, path: str):
        """Hanya dari thread GUI: putar `path` sekarang juga (menghentikan suara yang sedang berbunyi)."""
        self.stop()
        self._play(path)

    def preload(self, path=None):
        """Muat suara yang dipilih lebih dulu supaya notifikasi pertama tidak terlambat. None = kosongkan."""
        target = path or ""
        if target == self._loaded:
            return
        self._loaded = target
        self._player.setSource(QUrl.fromLocalFile(target) if target else QUrl())

    def preload_current(self):
        self.preload(notif_sound.current_sound())

    def stop(self):
        self._cutoff.stop()
        self._player.stop()

    # ------------------------------------------------------------------
    @Slot(str)
    def _on_request(self, path: str):
        if self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return
        self._play(path)

    def _play(self, path: str):
        if path != self._loaded:
            self.preload(path)
        else:
            self._player.setPosition(0)
        self._player.play()
        self._cutoff.start()

    def _on_error(self, _error, text: str = ""):
        key = (self._loaded, text)
        if key in self._warned:
            return
        self._warned.add(key)
        userdata.log(f"[WARN] The notification sound could not be played: {text or 'unknown error'}")


_instance = None
_ringtone_instance = None


def _clear_player_singleton(*_args):
    global _instance
    _instance = None
    try:
        notif_helper.set_sound_backend(None)
    except Exception:
        pass


def ensure_player():
    """Buat (sekali) pemutar dan daftarkan ke notif_helper. Hanya dari thread GUI. None bila belum ada QApplication."""
    global _instance
    if _instance is None:
        app = QCoreApplication.instance()
        if app is None:
            return None
        _instance = NotificationSoundPlayer(app)
        _instance.destroyed.connect(_clear_player_singleton)
        notif_helper.set_sound_backend(_instance.request)
        _instance.preload_current()
    return _instance


class CallRingtonePlayer(QObject):
    """Pemutar ringtone panggilan masuk (loop sampai diterima/ditolak/berakhir)."""
    WINDOWS_LOOP_MS = 2500

    def __init__(self, parent=None):
        super().__init__(parent)
        self._output = QAudioOutput(self)
        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._output)
        self._win_timer = QTimer(self)
        self._win_timer.setInterval(self.WINDOWS_LOOP_MS)
        self._win_timer.timeout.connect(notif_helper.play_windows_default_sound)
        self._preview_cutoff = QTimer(self)          # hanya untuk pratinjau di Settings
        self._preview_cutoff.setSingleShot(True)
        self._preview_cutoff.setInterval(notif_sound.MAX_PLAY_MS)
        self._preview_cutoff.timeout.connect(self.stop)
        self._player.errorOccurred.connect(self._on_error)
        self._loaded = ""
        self._ringing = False

    def preload(self, path=None):
        target = path or ""
        if target == self._loaded:
            return
        self._loaded = target
        self._player.setSource(QUrl.fromLocalFile(target) if target else QUrl())

    def preload_current(self):
        self.preload(notif_sound.current_sound("ringtone"))

    def start(self):
        """Mulai berdering (loop) kalau saklar Call ringtone aktif."""
        from config import reader as configreader
        self.stop()
        if not configreader.get_call_ringtone_enabled():
            return
        self._ringing = True
        path = notif_sound.current_sound("ringtone")
        if path is None:
            notif_helper.play_windows_default_sound()
            self._win_timer.start()
            return
        self.preload(path)
        self._player.setLoops(QMediaPlayer.Loops.Infinite)
        self._player.setPosition(0)
        self._player.play()

    def preview(self, path: str):
        """Putar sekali untuk pratinjau di Settings, paling lama MAX_PLAY_MS."""
        self.stop()
        self.preload(path)
        self._player.setLoops(1)
        self._player.setPosition(0)
        self._player.play()
        self._preview_cutoff.start()

    def stop(self):
        self._ringing = False
        self._preview_cutoff.stop()     # supaya sisa timer pratinjau tidak mematikan dering panggilan
        self._win_timer.stop()
        self._player.stop()

    def _on_error(self, _error, text: str = ""):
        userdata.log(f"[WARN] The call ringtone could not be played: {text or 'unknown error'}")
        if self._ringing and not self._win_timer.isActive():
            notif_helper.play_windows_default_sound()
            self._win_timer.start()


def _clear_ringtone_singleton(*_args):
    global _ringtone_instance
    _ringtone_instance = None


def stop_all():
    """Hentikan pemutar suara/ringtone yang sudah aktif tanpa membuat instance baru."""
    if _instance is not None:
        try:
            _instance._cutoff.stop()
            _instance._player.stop()
        except Exception:
            pass
    if _ringtone_instance is not None:
        try:
            _ringtone_instance.stop()
        except Exception:
            pass


def ensure_ringtone_player():
    global _ringtone_instance
    if _ringtone_instance is None:
        app = QCoreApplication.instance()
        if app is None:
            return None
        _ringtone_instance = CallRingtonePlayer(app)
        _ringtone_instance.destroyed.connect(_clear_ringtone_singleton)
        _ringtone_instance.preload_current()
    return _ringtone_instance


def _probe_wav_duration_ms(path: str):
    """Baca durasi file WAV langsung dari header (O(1), tanpa QMediaPlayer/FFmpeg)."""
    import wave
    try:
        with wave.open(path, "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            if rate <= 0 or frames <= 0:
                return None
            return int(round(frames * 1000.0 / rate))
    except Exception:
        return None


def _has_plausible_audio_header(path: str) -> bool:
    """Cek ringan 16 byte pertama agar file sampah/teks ditolak instan sebelum masuk backend FFmpeg."""
    ext = os.path.splitext(path)[1].lower()
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return False
    if len(head) < 4:
        return False
    if ext == ".mp3":
        return head.startswith(b"ID3") or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    if ext in (".ogg", ".opus"):
        return head.startswith(b"OggS")
    if ext in (".m4a", ".mp4"):
        return len(head) >= 8 and head[4:8] == b"ftyp"
    if ext == ".aac":
        return head.startswith(b"ID3") or (head[0] == 0xFF and (head[1] & 0xF0) == 0xF0)
    return True


def probe_duration_ms(path: str, timeout_ms: int = PROBE_TIMEOUT_MS):
    """Durasi file audio dalam milidetik, atau None kalau tidak bisa dibaca sebagai audio (atau terlalu
    lama dimuat). File WAV dibaca langsung lewat header agar instan dan bebas crash backend multimedia."""
    if not path or not os.path.isfile(path):
        return None
    try:
        if os.path.getsize(path) <= 0:
            return None
    except OSError:
        return None
    if path.lower().endswith(".wav"):
        return _probe_wav_duration_ms(path)
    if not _has_plausible_audio_header(path):
        return None

    player = QMediaPlayer(QCoreApplication.instance())
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    status = QMediaPlayer.MediaStatus
    done = [False]

    def _finish():
        done[0] = True
        if loop.isRunning():
            loop.quit()

    def _on_status(value):
        if value == status.InvalidMedia:
            _finish()
        elif value in (status.LoadedMedia, status.BufferedMedia) and player.duration() > 0:
            _finish()

    def _on_duration(ms):
        if ms > 0 and player.mediaStatus() in (status.LoadedMedia, status.BufferedMedia):
            _finish()

    player.mediaStatusChanged.connect(_on_status)
    player.durationChanged.connect(_on_duration)
    player.errorOccurred.connect(lambda *_a: _finish())
    player.setSource(QUrl.fromLocalFile(path))
    if not done[0] and not (
        player.mediaStatus() in (status.LoadedMedia, status.BufferedMedia) and player.duration() > 0
    ):
        timer.start(timeout_ms)
        loop.exec()
    timer.stop()
    dur = int(player.duration()) if player.mediaStatus() in (status.LoadedMedia, status.BufferedMedia) else 0
    duration = dur if dur > 0 else None
    try:
        player.mediaStatusChanged.disconnect(_on_status)
        player.durationChanged.disconnect(_on_duration)
    except (RuntimeError, TypeError):
        pass
    player.stop()
    player.setSource(QUrl())
    player.deleteLater()
    return duration
