r"""Entri "Copy folder link" / "Copy file link" di MENU UTAMA klik kanan Windows 11.

Entri registry klasik (core/explorer_menu.py) hanya muncul di "Show more options". Menu utama Windows 11
hanya menampilkan perintah yang (1) diimplementasikan sebagai COM IExplorerCommand dan (2) didaftarkan lewat
manifest paket yang memberi aplikasi package identity. Aplikasi ini tidak dipaketkan, jadi dipakai "sparse
package": manifest kecil tanpa isi, menunjuk ke folder aplikasi (ExternalLocation).

Bagian-bagiannya:
  * native/explorer_cmd/GinkgoExplorerCmd.dll : DLL kecil (IExplorerCommand). Invoke() hanya menjalankan
    `<Command> --copy-explorer-link "<path>"`, jadi logika link tetap di core/explorer_menu.py.
  * modul ini                                 : menulis nilai registry untuk DLL, membuat manifest + logo, lalu
    mendaftarkannya dengan `Add-AppxPackage -Register <manifest> -ExternalLocation <folder aplikasi>`.

Dua jalur pendaftaran paket (dicoba berurutan oleh register()):
  1. MSIX bertanda tangan (GinkgoExplorerMenu.msix di sebelah exe, dibuat scripts/build_explorer_msix.ps1 dengan
     makeappx + signtool, dipasang installer bersama sertifikatnya ke LocalMachine\TrustedPeople). Tidak butuh
     Developer Mode; hak admin hanya diperlukan SEKALI, oleh installer, untuk memercayai sertifikat. Setelah itu
     tiap user Windows di PC itu bisa menyalakan saklarnya sendiri tanpa admin.
  2. Manifest lepas tanpa tanda tangan: hanya diizinkan Windows dalam Developer Mode (Settings > System > For developers).

Batasan (dari cara kerja Windows, bukan pilihan kode):
  * Hanya Windows 11 (build >= 22000) dan hanya build hasil bungkus (DLL harus berada di sebelah exe).
  * Setelah didaftarkan, File Explorer kadang harus di-restart (atau sign out/in) sebelum entri muncul.
  * DLL hanya x64 (Windows 11 ARM64 tidak didukung).
"""
import ntpath
import os
import shutil
import struct
import subprocess
import sys
import zlib

from core import startup as startup

try:
    import winreg
except ImportError:          # bukan Windows
    winreg = None

PACKAGE_NAME = "GinkgoApp.ExplorerMenu"
VERB_CLSID = "B5C4F3A2-8D1E-4F6A-9C27-3E5A7D9B1F40"      # harus sama dengan CLSID_GinkgoCopyLink di GinkgoExplorerCmd.cpp
DLL_NAME = "GinkgoExplorerCmd.dll"
MSIX_NAME = "GinkgoExplorerMenu.msix"                    # paket bertanda tangan (opsional), di sebelah exe
PUBLISHER = "CN=GinkgoApp"                                # harus sama dengan subjek sertifikat penanda tangan
PACKAGE_REVISION = 2                                      # naikkan bila isi manifest berubah: memicu daftar ulang
MIN_BUILD = 22000                                         # Windows 11 21H2

_REG_KEY = r"Software\GinkgoApp\ExplorerMenu"             # dibaca DLL: Command, Icon
_DEV_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock"
_IS_BUILD = bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()    # Nuitka: sys.frozen TIDAK di-set
_CREATE_NO_WINDOW = 0x08000000

DEV_MODE_NOTE = (
    "The classic right-click entry is on. To also show it in the main Windows 11 menu, install Ginkgo App as "
    "administrator with the Explorer menu option ticked, or turn on Developer Mode (Settings > System > "
    "For developers), then switch this option off and on again."
)
TRUST_NOTE = (
    "The classic right-click entry is on, but Windows did not accept the signed package for the main menu. "
    "The signing certificate is probably not trusted on this PC: reinstall Ginkgo App as administrator with the "
    "Explorer menu option ticked."
)
RESTART_NOTE = (
    "The main Windows 11 menu entry was registered. If it does not show up yet, restart File Explorer "
    "(Task Manager > Windows Explorer > Restart) or sign out and back in."
)

_MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<Package
  xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
  xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10"
  xmlns:uap10="http://schemas.microsoft.com/appx/manifest/uap/windows10/10"
  xmlns:desktop4="http://schemas.microsoft.com/appx/manifest/desktop/windows10/4"
  xmlns:desktop5="http://schemas.microsoft.com/appx/manifest/desktop/windows10/5"
  xmlns:com="http://schemas.microsoft.com/appx/manifest/com/windows10"
  xmlns:rescap="http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities"
  IgnorableNamespaces="uap uap10 desktop4 desktop5 com rescap">
  <Identity Name="{name}" Publisher="{publisher}" Version="1.0.0.1" ProcessorArchitecture="neutral" />
  <Properties>
    <DisplayName>Ginkgo App Explorer menu</DisplayName>
    <PublisherDisplayName>Ginkgo App</PublisherDisplayName>
    <Logo>Assets\\StoreLogo.png</Logo>
    <uap10:AllowExternalContent>true</uap10:AllowExternalContent>
  </Properties>
  <Resources>
    <Resource Language="en-us" />
  </Resources>
  <Dependencies>
    <TargetDeviceFamily Name="Windows.Desktop" MinVersion="10.0.19041.0" MaxVersionTested="10.0.22621.0" />
  </Dependencies>
  <Capabilities>
    <rescap:Capability Name="runFullTrust" />
    <rescap:Capability Name="unvirtualizedResources" />
  </Capabilities>
  <Applications>
    <Application Id="GinkgoApp" Executable="{exe}" uap10:TrustLevel="mediumIL" uap10:RuntimeBehavior="win32App">
      <uap:VisualElements AppListEntry="none" DisplayName="Ginkgo App" Description="Ginkgo App"
        BackgroundColor="transparent" Square150x150Logo="Assets\\Square150x150Logo.png"
        Square44x44Logo="Assets\\Square44x44Logo.png" />
      <Extensions>
        <com:Extension Category="windows.comServer">
          <com:ComServer>
            <com:SurrogateServer DisplayName="Ginkgo copy link">
              <com:Class Id="{clsid}" Path="{dll}" ThreadingModel="STA" />
            </com:SurrogateServer>
          </com:ComServer>
        </com:Extension>
        <desktop4:Extension Category="windows.fileExplorerContextMenus">
          <desktop4:FileExplorerContextMenus>
            <desktop5:ItemType Type="Directory\\Background">
              <desktop5:Verb Id="GinkgoCopyLinkBackground" Clsid="{clsid}" />
            </desktop5:ItemType>
            <desktop5:ItemType Type="Directory">
              <desktop5:Verb Id="GinkgoCopyLinkFolder" Clsid="{clsid}" />
            </desktop5:ItemType>
            <desktop5:ItemType Type="*">
              <desktop5:Verb Id="GinkgoCopyLinkFile" Clsid="{clsid}" />
            </desktop5:ItemType>
          </desktop4:FileExplorerContextMenus>
        </desktop4:Extension>
      </Extensions>
    </Application>
  </Applications>
</Package>
"""


# ----------------------------------------------------------------------
# KELAYAKAN

def _long_path(path: str) -> str:
    """Ubah path pendek 8.3 (C:\\PROGRA~1\\GINKGO~1) jadi path panjang. Add-AppxPackage kadang gagal
    (FileNotFoundException) pada path 8.3 walau berkasnya ada."""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetLongPathNameW(path, buf, len(buf))
        if 0 < n < len(buf):
            return buf.value
    except Exception:                      # noqa: BLE001 - cadangan: pakai path apa adanya
        pass
    return path


def _exe_path():
    """Exe aplikasi hasil bungkus; None di mode dev (di sana tidak ada exe untuk dijadikan ExternalLocation)."""
    if not _IS_BUILD:
        return None
    return _long_path(startup._command().strip('"'))


def _windows_build() -> int:
    try:
        return sys.getwindowsversion().build
    except AttributeError:               # bukan Windows
        return 0


def supported() -> bool:
    exe = _exe_path()
    return bool(winreg is not None and exe and _windows_build() >= MIN_BUILD
                and os.path.isfile(ntpath.join(ntpath.dirname(exe), DLL_NAME)))


def developer_mode() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _DEV_KEY) as key:
            value, _ = winreg.QueryValueEx(key, "AllowDevelopmentWithoutDevLicense")
        return int(value) == 1
    except (OSError, AttributeError, ValueError):
        return False


# ----------------------------------------------------------------------
# BERKAS PAKET (manifest + logo placeholder; logo tidak pernah tampil karena AppListEntry="none")

def _package_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "GinkgoApp", "explorer_pkg")


def _solid_png(size: int, rgb=(0x2E, 0x7D, 0x6B)) -> bytes:
    """PNG kotak polos size x size (tanpa Pillow)."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    row = b"\x00" + bytes(rgb) * size
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * size, 9))
            + chunk(b"IEND", b""))


def render_manifest(exe_name: str) -> str:
    from xml.sax.saxutils import escape as _xml_escape
    return _MANIFEST.format(
        name=PACKAGE_NAME, publisher=PUBLISHER,
        exe=_xml_escape(exe_name, {'"': "&quot;", "'": "&apos;"}),
        clsid=VERB_CLSID, dll=DLL_NAME,
    )


def _logo_source_dir():
    """Cari folder berisi logo asli: di sebelah exe, lalu naik dari lokasi berkas ini sampai 6 tingkat.
    Di tiap tingkat dicari assets\\explorer_menu\\ lalu assets\\ (penanda: StoreLogo.png)."""
    bases = []
    exe = _exe_path()
    if exe:
        bases.append(ntpath.dirname(exe))
    folder = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        bases.append(folder)
        folder = os.path.dirname(folder)
    for base in bases:
        for sub in (("assets", "explorer_menu"), ("assets",)):
            path = os.path.join(base, *sub)
            if os.path.isfile(os.path.join(path, "StoreLogo.png")):
                return path
    return None


def write_package_files(folder: str, exe_name: str) -> str:
    """Tulis AppxManifest.xml + Assets ke `folder`; kembalikan path manifest. Dipakai register() (manifest lepas)
    dan scripts/build_explorer_msix.ps1 (isi paket MSIX), jadi manifest hanya punya satu sumber.
    Logo diambil dari folder assets proyek bila ada; kalau tidak, dibuat kotak polos sebagai cadangan."""
    assets = os.path.join(folder, "Assets")
    os.makedirs(assets, exist_ok=True)
    src_dir = _logo_source_dir()
    for name, size in (("StoreLogo.png", 50), ("Square44x44Logo.png", 44), ("Square150x150Logo.png", 150)):
        dest = os.path.join(assets, name)
        src = os.path.join(src_dir, name) if src_dir else None
        if src and os.path.isfile(src):
            if os.path.abspath(src).lower() != os.path.abspath(dest).lower():
                shutil.copyfile(src, dest)
        else:
            print(f"[PERINGATAN] Logo {name} tidak ditemukan, memakai kotak hijau (folder dicari: {src_dir})")
            with open(dest, "wb") as fh:
                fh.write(_solid_png(size))
    manifest = os.path.join(folder, "AppxManifest.xml")
    with open(manifest, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write(render_manifest(exe_name))
    return manifest


def _write_package_files(exe_name: str) -> str:
    return write_package_files(_package_dir(), exe_name)


# ----------------------------------------------------------------------
# POWERSHELL

_PS_UNICODE_SINGLE_QUOTES = ("\u2018", "\u2019", "\u201a", "\u201b")


def _powershell_exe() -> str:
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def _ps_quote(value: str) -> str:
    if any(ch in value for ch in _PS_UNICODE_SINGLE_QUOTES):
        import base64
        b64 = base64.b64encode(value.encode("utf-8")).decode("ascii")
        return f"([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}')))"
    return "'" + value.replace("'", "''") + "'"


def _run_powershell(script: str):
    """(kode keluar, keluaran gabungan). Dipisah supaya bisa diganti saat tes."""
    result = subprocess.run(
        [_powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, timeout=120, creationflags=_CREATE_NO_WINDOW)
    return result.returncode, ((result.stdout or "") + (result.stderr or "")).strip()


def _remove_script() -> str:
    return f"Get-AppxPackage -Name {_ps_quote(PACKAGE_NAME)} | Remove-AppxPackage"


# ----------------------------------------------------------------------
# REGISTRY (nilai untuk DLL + penanda)

def _set_value(name: str, value: str):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _REG_KEY) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def _get_value(name: str):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REG_KEY) as key:
            value, _ = winreg.QueryValueEx(key, name)
        return str(value)
    except OSError:
        return None


def _delete_registry():
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _REG_KEY)
    except OSError:
        pass


# ----------------------------------------------------------------------
# API

def _msix_path():
    """Paket bertanda tangan di sebelah exe, atau None kalau tidak ada."""
    exe = _exe_path()
    path = ntpath.join(ntpath.dirname(exe), MSIX_NAME) if exe else None
    return path if path and os.path.isfile(path) else None


def _stamp(exe: str) -> str:
    return f"{exe}|{PACKAGE_REVISION}"


def register():
    """Daftarkan entri menu utama. -> (berhasil, catatan untuk user; '' kalau tidak ada yang perlu dikatakan)."""
    if not supported():
        return False, ""
    exe = _exe_path()
    msix = _msix_path()
    dev_mode = developer_mode()
    if not msix and not dev_mode:
        return False, DEV_MODE_NOTE
    stamp = _stamp(exe)
    _set_value("Attempted", stamp)
    _set_value("Command", startup._command())
    _set_value("Icon", exe + ",0")
    location = _ps_quote(ntpath.dirname(exe))
    remove = "$ErrorActionPreference = 'Stop'; " + _remove_script() + "; "

    output = ""
    if msix:                                       # jalur 1: MSIX bertanda tangan (tanpa Developer Mode)
        code, output = _run_powershell(remove + f"Add-AppxPackage -Path {_ps_quote(msix)} -ExternalLocation {location}")
        if code == 0:
            _set_value("Registered", stamp)
            return True, RESTART_NOTE
        if not dev_mode:
            return False, TRUST_NOTE + "\n\n" + _tail(output, code)
    manifest = _write_package_files(ntpath.basename(exe))      # jalur 2: manifest lepas (Developer Mode)
    code, output = _run_powershell(remove + f"Add-AppxPackage -Register {_ps_quote(manifest)} -ExternalLocation {location}")
    if code != 0:
        return False, "Windows could not register the main-menu entry:\n" + _tail(output, code)
    _set_value("Registered", stamp)
    return True, RESTART_NOTE


def _tail(output: str, code: int) -> str:
    return "\n".join(output.splitlines()[-6:]) if output else f"exit code {code}"


def unregister():
    """Cabut entri menu utama bila pernah didaftarkan. Tidak pernah melempar exception."""
    try:
        if winreg is None or _get_value("Registered") is None and _get_value("Attempted") is None:
            return
        if _windows_build() >= MIN_BUILD:
            _run_powershell(_remove_script())
        _delete_registry()
        try:
            import shutil
            shutil.rmtree(_package_dir(), ignore_errors=True)
        except OSError:
            pass
    except Exception:                      # noqa: BLE001 - pembersihan best-effort
        pass


def repair() -> bool:
    """Saat aplikasi mulai: kalau entri pernah berhasil didaftarkan tetapi aplikasi kini berada di lokasi lain, atau
    isi manifest berubah (PACKAGE_REVISION naik), daftarkan ulang. Satu percobaan per kombinasi (supaya tidak
    mengulang tiap start bila pendaftaran gagal, mis. Developer Mode dimatikan)."""
    if winreg is None or not supported():
        return False
    stamp = _stamp(_exe_path())
    registered = _get_value("Registered")
    if registered is None or registered.lower() == stamp.lower():
        return False
    attempted = _get_value("Attempted")
    if attempted is not None and attempted.lower() == stamp.lower():
        return False
    return register()[0]
