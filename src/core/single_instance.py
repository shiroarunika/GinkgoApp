"""Satu instance per akun Windows.

Dua instance yang jalan bersamaan berbagi identitas, port, dan file histori yang sama: pesan
datang ke salah satunya secara acak dan penulisan histori saling menimpa. QLockFile (file kunci di
folder data) dilepas otomatis oleh OS bila proses mati, dan kunci yang tertinggal dari proses
yang sudah mati dianggap basi oleh Qt.

Saat aplikasi dijalankan ulang dari Settings, proses baru dimulai SEBELUM yang lama keluar
(lihat setting_ui_qt.restart_application) dan membawa RESTART_FLAG: ia menunggu kunci dilepas.
"""
import os
import sys

from PySide6.QtCore import QLockFile

from data import userdata as userdata

RESTART_FLAG = "--restarted"
RESTART_WAIT_MS = 20000
_lock = None     # harus tetap direferensikan selama aplikasi berjalan


def acquire() -> bool:
    """True bila instance ini boleh jalan. False bila instance lain sudah berjalan."""
    global _lock
    if _lock is not None:      # sudah dipegang proses ini (mis. oleh penerapan impor data saat start)
        return True
    restarting = RESTART_FLAG in sys.argv
    while RESTART_FLAG in sys.argv:        # jangan diwariskan ke restart berikutnya
        sys.argv.remove(RESTART_FLAG)
    lock = QLockFile(os.path.join(userdata.DATA_DIR, "ginkgo.lock"))
    if lock.tryLock(RESTART_WAIT_MS if restarting else 0):
        _lock = lock
        return True
    if lock.error() == QLockFile.LockError.LockFailedError:
        return False
    # Kunci tidak bisa dibuat karena sebab lain (izin folder, dsb): jangan memblokir aplikasi.
    userdata.log(f"[WARN] The single-instance lock could not be created ({lock.error()}); continuing without it.")
    return True
