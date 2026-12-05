"""Jalankan Ginkgo App otomatis saat user login ke Windows.

Memakai kunci Run milik user (HKCU, tanpa hak admin). Sumber kebenarannya registry itu sendiri,
bukan config.conf, jadi kalau user mematikannya lewat Task Manager > Startup apps, saklar di
Settings ikut menunjukkan kondisi yang sebenarnya. Hanya Windows; di OS lain supported() = False.
"""
import os
import sys

try:
    import winreg
except ImportError:          # bukan Windows
    winreg = None

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
_NAME = "GinkgoApp"


def supported() -> bool:
    return winreg is not None


def _command() -> str:
    """Perintah yang dijalankan Windows saat login: exe hasil bungkus, atau pythonw + skrip (mode dev)."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    script = os.path.abspath(sys.argv[0])
    if "__compiled__" in globals():                      # Nuitka: sys.frozen TIDAK di-set
        # argv[0] bisa berupa nama tanpa folder (dijalankan dari cmd), sys.executable bisa berbeda antar
        # versi Nuitka: pakai yang pertama berupa .exe yang benar-benar ada.
        for candidate in (script, sys.executable):
            if candidate and candidate.lower().endswith(".exe") and os.path.isfile(candidate):
                return f'"{os.path.abspath(candidate)}"'
        return f'"{script}"'
    python = sys.executable
    pythonw = os.path.join(os.path.dirname(python), "pythonw.exe")
    if os.path.basename(python).lower() == "python.exe" and os.path.exists(pythonw):
        python = pythonw                                  # tanpa jendela konsol
    return f'"{python}" "{script}"'


def _same(a: str, b: str) -> bool:
    return os.path.normcase(a.strip()) == os.path.normcase(b.strip())


def _disabled_by_user() -> bool:
    """Task Manager menandai nonaktif dengan byte pertama ganjil di StartupApproved\\Run."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _APPROVED_KEY) as key:
            data, _ = winreg.QueryValueEx(key, _NAME)
        return bool(data) and (data[0] & 1) == 1
    except (FileNotFoundError, OSError):
        return False


def is_enabled() -> bool:
    """True kalau Windows akan menjalankan salinan aplikasi INI saat login. Entri yang menunjuk ke
    lokasi lain (mis. folder versi lama) dianggap mati: menyalakan saklar menulis ulang ke lokasi ini."""
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, _NAME)
    except (FileNotFoundError, OSError):
        return False
    return _same(str(value), _command()) and not _disabled_by_user()


def set_enabled(enabled: bool):
    """Nyalakan / matikan. Melempar exception kalau registry gagal ditulis."""
    if winreg is None:
        raise OSError("Start at login is only available on Windows.")
    if enabled:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.SetValueEx(key, _NAME, 0, winreg.REG_SZ, _command())
        try:                                              # hapus tanda "dinonaktifkan" dari Task Manager
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _NAME)
        except (FileNotFoundError, OSError):
            pass
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _NAME)
        except FileNotFoundError:
            pass
