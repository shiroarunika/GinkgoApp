r"""Menu klik kanan File Explorer: "Copy folder link" / "Copy file link".

Satu entri otomatis. Hasilnya siap ditempel ke chat dan dikenali `_LINK_PATTERN` (ui/chat/helpers.py):
  * path lokal (E:\...)               -> disalin APA ADANYA, tanpa backtick dan tanpa konversi. Konversi ke UNC
                                         sudah dikerjakan chat saat paste (utils/unc_paths.py, mode paste UNC);
                                         dibungkus backtick akan membuat hook paste itu tidak mengenalinya.
  * path yang sudah UNC (\\server\share\...) -> dibungkus backtick (aman terhadap spasi)

Entri dipasang di registry milik user (HKCU, tanpa hak admin) dan memanggil aplikasi INI dengan CLI_FLAG.
main.py menangani flag itu paling awal, sebelum Qt diimpor, sehingga prosesnya sesaat. Sumber kebenaran
saklar di Settings adalah registry itu sendiri (sama seperti core/startup.py), bukan config.conf.

Catatan Windows 11: entri registry klasik muncul di "Show more options" (atau Shift + klik kanan). Entri di
menu utama Windows 11 ditangani core/explorer_menu_win11.py (DLL IExplorerCommand + sparse package) dan
dipanggil dari set_enabled() / repair() di sini.
"""
import re
import sys
import time

from core import startup as startup
from utils import unc_paths as unc_paths

try:
    import winreg
except ImportError:          # bukan Windows
    winreg = None

CLI_FLAG = "--copy-explorer-link"          # harus sama dengan yang dicek di main.py
_KEY_NAME = "GinkgoCopyLink"
_CLASSES = r"Software\Classes"
_IS_BUILD = bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()    # Nuitka: sys.frozen TIDAK di-set

# Batas bagian setelah awalan ('\\' atau 'X:\') pada alternatif backtick di _LINK_PATTERN: [^`\n]{1,300}
_PATTERN_BODY_MAX = 300

# (cabang di HKCU\Software\Classes, teks menu, penanda path)
#   %1 = item yang diklik kanan; %V = folder yang sedang dibuka (klik kanan di area kosong).
_TARGETS = (
    (r"Directory\shell", "Copy folder link", "%1"),
    (r"Directory\Background\shell", "Copy folder link", "%V"),
    (r"Drive\shell", "Copy folder link", "%1"),
    (r"*\shell", "Copy file link", "%1"),
)


# ----------------------------------------------------------------------
# REGISTRY

def supported() -> bool:
    return winreg is not None


def _key_path(branch: str) -> str:
    return f"{_CLASSES}\\{branch}\\{_KEY_NAME}"


def _expected() -> dict:
    """Perintah yang seharusnya tertulis untuk tiap cabang (exe hasil bungkus, atau pythonw + skrip di mode dev)."""
    base = startup._command()
    return {branch: f'{base} {CLI_FLAG} "{placeholder}"' for branch, _label, placeholder in _TARGETS}


def _icon():
    """Ikon menu: ikon exe aplikasi. Di mode dev dilewati (ikonnya akan jadi ikon Python)."""
    if not _IS_BUILD:
        return None
    return startup._command().strip('"') + ",0"


def _read_command(branch: str):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _key_path(branch) + "\\command") as key:
            value, _ = winreg.QueryValueEx(key, "")
        return str(value)
    except OSError:
        return None


def is_enabled() -> bool:
    """True kalau SEMUA entri ada dan menunjuk ke salinan aplikasi INI. Entri yang menunjuk ke lokasi lain
    (mis. folder versi lama) dianggap mati: menyalakan saklar menulis ulang ke lokasi ini."""
    if winreg is None:
        return False
    return all(startup._same(_read_command(branch) or "", command) for branch, command in _expected().items())


def _install():
    icon = _icon()
    commands = _expected()
    for branch, label, placeholder in _TARGETS:
        path = _key_path(branch)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, label)
            if icon:
                winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon)
            if placeholder == "%1":      # beberapa item terpilih: entri disembunyikan (satu klik = satu link)
                winreg.SetValueEx(key, "MultiSelectModel", 0, winreg.REG_SZ, "Single")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path + "\\command") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, commands[branch])


def _uninstall():
    for branch, _label, _placeholder in _TARGETS:
        path = _key_path(branch)
        for sub in (path + "\\command", path):         # anak dulu: DeleteKey gagal kalau masih punya anak
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
            except FileNotFoundError:
                pass


def _modern():
    from core import explorer_menu_win11
    return explorer_menu_win11


def set_enabled(enabled: bool) -> str:
    """Nyalakan / matikan. Melempar exception kalau registry klasik gagal ditulis. Mengembalikan catatan untuk
    user ('' kalau tidak ada), mis. petunjuk Developer Mode untuk entri menu utama Windows 11: kegagalan bagian
    itu TIDAK menggagalkan entri klasik."""
    if winreg is None:
        raise OSError("The Explorer menu is only available on Windows.")
    if enabled:
        _install()
    else:
        _uninstall()
    note = ""
    try:
        if enabled:
            note = _modern().register()[1]
        else:
            _modern().unregister()
    except Exception as exc:                  # noqa: BLE001
        note = f"The main-menu entry for Windows 11 could not be set up: {exc}"
    return note


def repair() -> bool:
    """Dipanggil saat aplikasi mulai. Kalau user pernah menyalakan menu tetapi entrinya kini menunjuk ke
    lokasi lain (aplikasi dipindah / diperbarui ke folder baru) atau ada yang hilang, tulis ulang ke lokasi
    ini. Kalau user belum menyalakannya, tidak menyentuh registry. True kalau ada yang diperbaiki."""
    if winreg is None:
        return False
    changed = False
    if any(_read_command(branch) is not None for branch, _label, _placeholder in _TARGETS) and not is_enabled():
        _install()
        changed = True
    try:
        if _modern().repair():
            changed = True
    except Exception:                         # noqa: BLE001 - bagian Windows 11 tidak boleh mengganggu start
        pass
    return changed


# ----------------------------------------------------------------------
# MEMBENTUK LINK

def _clean_path(raw: str) -> str:
    path = (raw or "").strip().strip('"').strip()
    if re.fullmatch(r"[A-Za-z]:", path):
        # "E:\" di baris perintah dibaca Windows sebagai E:" (backslash + kutip = kutip literal): akar drive pulih di sini
        path += "\\"
    elif len(path) > 3:
        path = path.rstrip("\\")
    return path


def _finish(body: str, wrap: bool, warnings: list) -> str:
    """Bungkus dengan backtick sesuai aturan, dan catat peringatan untuk path yang tak bisa dikenali penuh."""
    if "`" in body:
        warnings.append("This path contains a backtick (`), so Ginkgo cannot recognise it as a complete link in chat.")
        return body
    has_space = any(ch.isspace() for ch in body)
    prefix = 2 if body.startswith("\\\\") else 3
    if wrap and len(body) - prefix > _PATTERN_BODY_MAX:
        if not has_space:
            return body              # tanpa spasi, alternatif tanpa backtick menangkapnya utuh dan tanpa batas panjang
        warnings.append(f"This path is longer than {_PATTERN_BODY_MAX} characters, so Ginkgo may not recognise "
                        "it as a complete link in chat.")
    return f"`{body}`" if wrap else body


def build_link(raw_path: str):
    """(teks untuk clipboard, daftar peringatan) untuk path yang dikirim Explorer. Melempar ValueError kalau
    lokasinya tidak punya path (mis. 'This PC')."""
    path = _clean_path(raw_path)
    warnings: list = []
    if path.startswith("\\\\"):
        return _finish(path, True, warnings), warnings
    if unc_paths.looks_like_drive_path(path):
        return path, warnings          # lokal: apa adanya (chat yang mengubahnya jadi UNC saat paste)
    raise ValueError("This location has no file system path.")


# ----------------------------------------------------------------------
# CLIPBOARD & PESAN (Windows saja; ctypes murni, tanpa Qt supaya cepat)

def set_clipboard_text(text: str):
    """Taruh `text` di clipboard sebagai teks Unicode. Melempar OSError kalau gagal."""
    if sys.platform != "win32":
        raise OSError("The clipboard helper only works on Windows.")
    import ctypes
    from ctypes import wintypes

    cf_unicodetext, gmem_moveable = 13, 0x0002
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    data = (text + "\0").encode("utf-16-le")
    # Pemilik clipboard harus berupa jendela sungguhan: OpenClipboard(NULL) membuat SetClipboardData gagal.
    hwnd = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
    if not hwnd:
        raise OSError("Could not create a helper window for the clipboard.")
    try:
        for _ in range(20):                      # clipboard bisa sedang dipegang program lain sepersekian detik
            if user32.OpenClipboard(hwnd):
                break
            time.sleep(0.05)
        else:
            raise OSError("The clipboard is busy (another program is using it).")
        try:
            user32.EmptyClipboard()
            handle = kernel32.GlobalAlloc(gmem_moveable, len(data))
            if not handle:
                raise OSError("Out of memory while preparing the clipboard text.")
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                kernel32.GlobalFree(handle)
                raise OSError("Could not lock the clipboard memory.")
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(cf_unicodetext, handle):
                kernel32.GlobalFree(handle)      # kalau berhasil, handle dimiliki sistem: JANGAN di-free
                raise OSError("Windows refused the clipboard text.")
        finally:
            user32.CloseClipboard()
    finally:
        user32.DestroyWindow(hwnd)


def _message_box(text: str, error: bool = False):
    if sys.platform != "win32":
        print(text, file=sys.stderr)
        return
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, text, "Ginkgo App", 0x10 if error else 0x30)   # ikon error / peringatan


def run_cli(args, clipboard=None) -> int:
    """Titik masuk dari menu Explorer: `GinkgoApp.exe --copy-explorer-link "<path>"`. Kode keluar proses."""
    clipboard = clipboard or set_clipboard_text
    try:
        text, warnings = build_link(" ".join(args))      # " ".join: jaga-jaga kalau path berspasi tidak terkutip
        clipboard(text)
    except Exception as exc:                              # noqa: BLE001 - proses sesaat: laporkan, jangan diam
        _message_box(f"Could not copy the link.\n\n{exc}", error=True)
        return 1
    if warnings:
        _message_box("The link was copied, but:\n\n" + "\n".join(warnings))
    return 0
