import os
import sys

from PySide6.QtCore import QLockFile

from data import userdata as userdata

RESTART_FLAG = "--restarted"
RESTART_WAIT_MS = 20000
_lock = None


def acquire() -> bool:
    global _lock
    if _lock is not None:
        return True
    restarting = RESTART_FLAG in sys.argv
    while RESTART_FLAG in sys.argv:
        sys.argv.remove(RESTART_FLAG)
    lock = QLockFile(os.path.join(userdata.DATA_DIR, "ginkgo.lock"))
    if lock.tryLock(RESTART_WAIT_MS if restarting else 0):
        _lock = lock
        return True
    if lock.error() == QLockFile.LockError.LockFailedError:
        return False
    userdata.log(f"[WARN] The single-instance lock could not be created ({lock.error()}); continuing without it.")
    return True
