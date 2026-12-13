"""Pemutar suara notifikasi custom (QtMultimedia) dan pembaca durasi untuk impor.

Pemutar HARUS dibuat di thread GUI (ensure_player), tetapi notifikasi datang dari thread jaringan.
Karena itu notif_helper hanya memegang fungsi `request`, yang memancarkan signal Qt; signal itu
sampai di thread GUI lewat antrean, sehingga aman dipanggil dari thread mana pun.

- Hanya MAX_PLAY_MS pertama yang diputar; suara yang lebih panjang dipotong saat diputar.
- Notifikasi yang datang saat suara sebelumnya masih berbunyi tidak diputar lagi (tidak saling
  memotong); pratinjau di Settings sebaliknya menghentikan suara yang sedang berbunyi.
- Keluaran selalu ke perangkat bawaan sistem, sama seperti suara bawaan Windows.
"""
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


def ensure_player():
    """Buat (sekali) pemutar dan daftarkan ke notif_helper. Hanya dari thread GUI. None bila belum ada QApplication."""
    global _instance
    if _instance is None:
        app = QCoreApplication.instance()
        if app is None:
            return None
        _instance = NotificationSoundPlayer(app)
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
        self._preview_cutoff.stop()     # supaya sisa timer pratinjau tidak mematikan dering panggilan
        self._win_timer.stop()
        self._player.stop()

    def _on_error(self, _error, text: str = ""):
        userdata.log(f"[WARN] The call ringtone could not be played: {text or 'unknown error'}")


def ensure_ringtone_player():
    global _ringtone_instance
    if _ringtone_instance is None:
        app = QCoreApplication.instance()
        if app is None:
            return None
        _ringtone_instance = CallRingtonePlayer(app)
        _ringtone_instance.preload_current()
    return _ringtone_instance


def probe_duration_ms(path: str, timeout_ms: int = PROBE_TIMEOUT_MS):
    """Durasi file audio dalam milidetik, atau None kalau tidak bisa dibaca sebagai audio (atau terlalu
    lama dimuat). Memutar event loop lokal paling lama `timeout_ms`; hanya dari thread GUI."""
    player = QMediaPlayer()
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    status = QMediaPlayer.MediaStatus

    def _on_status(value):
        if value in (status.LoadedMedia, status.BufferedMedia, status.InvalidMedia):
            loop.quit()

    player.mediaStatusChanged.connect(_on_status)
    player.errorOccurred.connect(lambda *_a: loop.quit())
    player.setSource(QUrl.fromLocalFile(path))
    if player.mediaStatus() not in (status.LoadedMedia, status.BufferedMedia, status.InvalidMedia):
        timer.start(timeout_ms)
        loop.exec()
    timer.stop()
    duration = int(player.duration()) if player.mediaStatus() in (status.LoadedMedia, status.BufferedMedia) else None
    player.setSource(QUrl())
    player.deleteLater()
    return duration
