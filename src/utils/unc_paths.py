"""Ubah path folder lokal (E:\\folder\\folder 2) menjadi link UNC (\\\\192.168.1.5\\folder\\folder 2).

Syaratnya folder itu berada di dalam folder yang di-share Windows: UNC = \\\\<IP kita>\\<nama share>\\<sisa path>.
Daftar share dibaca dari registry LanmanServer (tanpa hak admin); kalau gagal, dari pywin32
(win32net.NetShareEnum, butuh hak admin). Daftar disimpan di cache dan diperbarui di thread latar,
jadi pengecekan saat paste hanya operasi string + pencarian di memori (tidak menyentuh disk/jaringan).
"""
import ctypes
import ntpath
import os
import re
import socket
import sys
import threading
import time

_DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")
_BAD_CHARS = re.compile(r'[\x00-\x1f<>"|?*`]')
MAX_PATH_LEN = 1024
CACHE_TTL = 10.0          # detik; lebih tua dari ini -> cache diperbarui di latar (paste tidak menunggu)

_lock = threading.Lock()
_shares = None            # [(path_ternormalisasi, nama_share)] atau None kalau belum pernah terbaca
_shares_time = 0.0
_refreshing = False


def _log_unc(msg: str):
    try:
        from data import userdata
        userdata.log(msg)
    except Exception:
        pass


def normalize_unc_path(path: str) -> str:
    """Normalkan path UNC (//host/share/ -> \\\\host\\share) agar siap dipakai Explorer & COM."""
    raw = (path or "").strip()
    if raw.startswith(("\\\\", "//")):
        body = raw.lstrip("\\/").replace("/", "\\")
        while "\\\\" in body:
            body = body.replace("\\\\", "\\")
        body = body.rstrip("\\")
        return ("\\\\" + body) if body else raw
    return raw


def _paths_equal(a: str, b: str) -> bool:
    """True bila dua path (UNC atau lokal) menunjuk lokasi yang sama (case-insensitive)."""
    if not a or not b:
        return False
    na = ntpath.normcase(ntpath.normpath(normalize_unc_path(a))).rstrip("\\")
    nb = ntpath.normcase(ntpath.normpath(normalize_unc_path(b))).rstrip("\\")
    return bool(na) and na == nb


def _reuse_explorer(path: str) -> bool:
    """Pakai jendela File Explorer yang sudah terbuka tanpa hak admin:
      - Jika tab aktif sudah menampilkan `path` yang sama: cukup angkat jendela ke depan.
      - Jika tab aktif menampilkan path berbeda (Windows 11 bertab): buka TAB BARU di jendela
        Explorer yang sama lalu arahkan tab baru tersebut ke `path` tanpa menimpa tab lama.
    Memakai COM bawaan Windows (IShellWindows + IShellBrowser) via ctypes (tanpa pywin32)."""
    if sys.platform != "win32":
        return False

    from ctypes import wintypes

    COINIT_APARTMENTTHREADED = 0x2
    CLSCTX_LOCAL_SERVER = 0x4
    VT_DISPATCH = 9
    VT_ERROR = 10
    DISP_E_PARAMNOTFOUND = 0x80020004
    GA_ROOT = 2
    GW_HWNDNEXT = 2
    SW_RESTORE = 9
    SBSP_SAMEBROWSER = 0x0001
    SBSP_ABSOLUTE = 0x0000
    SIGDN_DESKTOPABSOLUTEPARSING = 0x80028000
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002
    VK_CONTROL = 0x11
    VK_T = 0x54

    ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class VARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", wintypes.WORD),
            ("wReserved1", wintypes.WORD),
            ("wReserved2", wintypes.WORD),
            ("wReserved3", wintypes.WORD),
            ("pVal", ctypes.c_void_p),
            ("pVal2", ctypes.c_void_p),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]

    def _guid(d1, d2, d3, d4):
        return GUID(d1, d2, d3, (ctypes.c_ubyte * 8)(*d4))

    CLSID_ShellWindows = _guid(0x9BA05972, 0xF6A8, 0x11CF, (0xA4, 0x42, 0x00, 0xA0, 0xC9, 0x0A, 0x8F, 0x39))
    IID_IShellWindows = _guid(0x85CB6900, 0x4D95, 0x11CF, (0x96, 0x0C, 0x00, 0x80, 0xC7, 0xF4, 0xEE, 0x85))
    IID_IEnumVARIANT = _guid(0x00020404, 0x0000, 0x0000, (0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46))
    IID_IServiceProvider = _guid(0x6D5140C1, 0x7436, 0x11CE, (0x80, 0x34, 0x00, 0xAA, 0x00, 0x60, 0x09, 0xFA))
    SID_STopLevelBrowser = _guid(0x4C96BE40, 0x915C, 0x11CF, (0x99, 0xD3, 0x00, 0xAA, 0x00, 0x4A, 0xE8, 0x37))
    IID_IShellBrowser = _guid(0x000214E2, 0x0000, 0x0000, (0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46))
    IID_IFolderView = _guid(0xCDE725B0, 0xCCC9, 0x4519, (0x91, 0x7E, 0x32, 0x5D, 0x72, 0xFA, 0xB4, 0xCE))
    IID_IPersistFolder2 = _guid(0x1AC3D9F0, 0x175C, 0x11D1, (0x95, 0xBE, 0x00, 0x60, 0x97, 0x97, 0xEA, 0x4F))
    IID_IWebBrowserApp = _guid(0x0002DF05, 0x0000, 0x0000, (0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46))

    ole32 = ctypes.windll.ole32
    oleaut32 = ctypes.windll.oleaut32
    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    oleaut32.VariantClear.argtypes = [ctypes.POINTER(VARIANT)]
    oleaut32.VariantClear.restype = ctypes.c_long
    oleaut32.SysAllocString.argtypes = [wintypes.LPCWSTR]
    oleaut32.SysAllocString.restype = ctypes.c_void_p
    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    oleaut32.SysFreeString.restype = None

    shell32.SHParseDisplayName.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    shell32.SHParseDisplayName.restype = ctypes.c_long
    shell32.SHGetNameFromIDList.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHGetNameFromIDList.restype = ctypes.c_long

    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowExW.restype = wintypes.HWND
    user32.GetTopWindow.argtypes = [wintypes.HWND]
    user32.GetTopWindow.restype = wintypes.HWND
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    user32.AllowSetForegroundWindow.restype = wintypes.BOOL
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT

    def _vtbl(ptr_val):
        return ctypes.cast(ptr_val, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents

    def _release(ptr_val):
        if ptr_val:
            try:
                ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(_vtbl(ptr_val)[2])(ptr_val)
            except Exception:
                pass

    def _qi(ptr_val, iid):
        out = ctypes.c_void_p()
        qi_fn = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
        )(_vtbl(ptr_val)[0])
        if qi_fn(ptr_val, ctypes.byref(iid), ctypes.byref(out)) == 0 and out.value:
            return out.value
        return None

    def _class_name(hwnd) -> str:
        buf = ctypes.create_unicode_buffer(64)
        n = user32.GetClassNameW(hwnd, buf, 64)
        return buf.value[:n] if n > 0 else ""

    def _z_ranks() -> dict:
        ranks = {}
        h = user32.GetTopWindow(None)
        idx = 0
        while h and idx < 2048:
            ranks[int(h)] = idx
            h = user32.GetWindow(h, GW_HWNDNEXT)
            idx += 1
        return ranks

    def _tab_children(frame_hwnd) -> list:
        tabs = []
        child = user32.FindWindowExW(frame_hwnd, None, "ShellTabWindowClass", None)
        while child and len(tabs) < 128:
            tabs.append(int(child))
            child = user32.FindWindowExW(frame_hwnd, child, "ShellTabWindowClass", None)
        return tabs

    def _focus_frame(frame_hwnd) -> bool:
        try:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(frame_hwnd, ctypes.byref(pid))
            if pid.value:
                user32.AllowSetForegroundWindow(pid.value)
            if user32.IsIconic(frame_hwnd):
                user32.ShowWindow(frame_hwnd, SW_RESTORE)
            user32.SetForegroundWindow(frame_hwnd)
            deadline = time.monotonic() + 0.18
            while time.monotonic() < deadline:
                if int(user32.GetForegroundWindow() or 0) == int(frame_hwnd):
                    return True
                time.sleep(0.015)
            return int(user32.GetForegroundWindow() or 0) == int(frame_hwnd)
        except Exception:
            return False

    def _send_ctrl_t() -> bool:
        def _key(vk, flags=0):
            inp = INPUT()
            inp.type = INPUT_KEYBOARD
            inp.u.ki.wVk = vk
            inp.u.ki.dwFlags = flags
            return inp

        arr = (INPUT * 4)(
            _key(VK_CONTROL, 0),
            _key(VK_T, 0),
            _key(VK_T, KEYEVENTF_KEYUP),
            _key(VK_CONTROL, KEYEVENTF_KEYUP),
        )
        return user32.SendInput(4, arr, ctypes.sizeof(INPUT)) == 4

    def _current_path_of(sb_ptr) -> str:
        """Baca path folder aktif pada tab `sb_ptr` lewat QueryActiveShellView -> IPersistFolder2."""
        sv = ctypes.c_void_p()
        fv = None
        pf2 = ctypes.c_void_p()
        cur_pidl = ctypes.c_void_p()
        name_ptr = ctypes.c_void_p()
        try:
            qasv_fn = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
            )(_vtbl(sb_ptr)[15])
            if qasv_fn(sb_ptr, ctypes.byref(sv)) != 0 or not sv.value:
                return ""
            fv = _qi(sv.value, IID_IFolderView)
            if not fv:
                return ""
            get_folder_fn = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
            )(_vtbl(fv)[5])
            if get_folder_fn(fv, ctypes.byref(IID_IPersistFolder2), ctypes.byref(pf2)) != 0 or not pf2.value:
                return ""
            get_cur_fn = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
            )(_vtbl(pf2.value)[5])
            if get_cur_fn(pf2.value, ctypes.byref(cur_pidl)) != 0 or not cur_pidl.value:
                return ""
            hr_n = shell32.SHGetNameFromIDList(cur_pidl.value, SIGDN_DESKTOPABSOLUTEPARSING, ctypes.byref(name_ptr))
            if hr_n == 0 and name_ptr.value:
                return ctypes.wstring_at(name_ptr.value)
            return ""
        except Exception:
            return ""
        finally:
            if name_ptr.value:
                ole32.CoTaskMemFree(name_ptr.value)
            if cur_pidl.value:
                ole32.CoTaskMemFree(cur_pidl.value)
            _release(pf2.value)
            _release(fv)
            _release(sv.value)

    def _navigate_browser(sb_ptr, disp_ptr, pidl_val, target_path: str) -> bool:
        if pidl_val:
            browse_fn = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
            )(_vtbl(sb_ptr)[11])
            hr_br = browse_fn(sb_ptr, pidl_val, SBSP_SAMEBROWSER | SBSP_ABSOLUTE)
            if hr_br >= 0:
                return True
            _log_unc(f"[WARN] Reuse Explorer: BrowseObject failed (hr=0x{hr_br & 0xFFFFFFFF:08x}), trying Navigate")
        wb = _qi(disp_ptr, IID_IWebBrowserApp)
        if not wb:
            return False
        bstr = oleaut32.SysAllocString(target_path)
        try:
            if not bstr:
                return False
            opt = VARIANT()
            opt.vt = VT_ERROR
            opt.pVal = DISP_E_PARAMNOTFOUND
            nav_fn = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p, ctypes.c_void_p,
                ctypes.POINTER(VARIANT), ctypes.POINTER(VARIANT),
                ctypes.POINTER(VARIANT), ctypes.POINTER(VARIANT),
            )(_vtbl(wb)[11])
            return nav_fn(wb, bstr, ctypes.byref(opt), ctypes.byref(opt), ctypes.byref(opt), ctypes.byref(opt)) >= 0
        finally:
            if bstr:
                oleaut32.SysFreeString(bstr)
            _release(wb)

    def _collect_windows(sw_val) -> list:
        """Return [(sort_key, frame_hwnd, tab_hwnd, is_active_tab, sb_ptr, disp_ptr, var), ...]."""
        out = []
        enum_unk = ctypes.c_void_p()
        enum_var = None
        try:
            new_enum_fn = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
            )(_vtbl(sw_val)[9])
            if new_enum_fn(sw_val, ctypes.byref(enum_unk)) != 0 or not enum_unk.value:
                return out
            enum_var = _qi(enum_unk.value, IID_IEnumVARIANT)
            if not enum_var:
                return out
            next_fn = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, wintypes.ULONG,
                ctypes.POINTER(VARIANT), ctypes.POINTER(wintypes.ULONG),
            )(_vtbl(enum_var)[3])

            z_order = _z_ranks()
            seen = 0
            while seen < 256:
                var = VARIANT()
                fetched = wintypes.ULONG(0)
                if next_fn(enum_var, 1, ctypes.byref(var), ctypes.byref(fetched)) != 0 or fetched.value == 0:
                    oleaut32.VariantClear(ctypes.byref(var))
                    break
                seen += 1
                if var.vt != VT_DISPATCH or not var.pVal:
                    oleaut32.VariantClear(ctypes.byref(var))
                    continue

                disp_ptr = var.pVal
                sp = _qi(disp_ptr, IID_IServiceProvider)
                if not sp:
                    oleaut32.VariantClear(ctypes.byref(var))
                    continue
                sb = ctypes.c_void_p()
                try:
                    qs_fn = ctypes.WINFUNCTYPE(
                        ctypes.c_long, ctypes.c_void_p,
                        ctypes.POINTER(GUID), ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
                    )(_vtbl(sp)[3])
                    hr_qs = qs_fn(sp, ctypes.byref(SID_STopLevelBrowser), ctypes.byref(IID_IShellBrowser), ctypes.byref(sb))
                finally:
                    _release(sp)

                if hr_qs != 0 or not sb.value:
                    oleaut32.VariantClear(ctypes.byref(var))
                    continue

                tab_hwnd = wintypes.HWND()
                get_win_fn = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.HWND),
                )(_vtbl(sb.value)[3])
                if get_win_fn(sb.value, ctypes.byref(tab_hwnd)) != 0 or not tab_hwnd.value:
                    _release(sb.value)
                    oleaut32.VariantClear(ctypes.byref(var))
                    continue

                frame_hwnd = user32.GetAncestor(tab_hwnd.value, GA_ROOT) or tab_hwnd.value
                if _class_name(frame_hwnd) != "CabinetWClass" or not user32.IsWindowVisible(frame_hwnd):
                    _release(sb.value)
                    oleaut32.VariantClear(ctypes.byref(var))
                    continue

                if int(tab_hwnd.value) == int(frame_hwnd):
                    is_active_tab = True
                else:
                    first_tab = user32.FindWindowExW(frame_hwnd, None, "ShellTabWindowClass", None)
                    if first_tab:
                        is_active_tab = (int(tab_hwnd.value) == int(first_tab))
                    else:
                        is_active_tab = bool(user32.IsWindowVisible(tab_hwnd.value))
                is_iconic = bool(user32.IsIconic(frame_hwnd))
                z_rank = z_order.get(int(frame_hwnd), 999999)
                out.append((
                    (not is_active_tab, is_iconic, z_rank),
                    int(frame_hwnd), int(tab_hwnd.value), is_active_tab, sb.value, disp_ptr, var,
                ))
            out.sort(key=lambda item: item[0])
            return out
        finally:
            _release(enum_var)
            _release(enum_unk.value)

    def _free_windows(entries: list):
        for entry in entries:
            _release(entry[4])
            oleaut32.VariantClear(ctypes.byref(entry[6]))
        entries.clear()

    hr_init = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    should_uninit = hr_init in (0, 1)
    sw_ptr = ctypes.c_void_p()
    pidl = ctypes.c_void_p()
    candidates = []
    after_entries = []

    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_ShellWindows), None, CLSCTX_LOCAL_SERVER,
            ctypes.byref(IID_IShellWindows), ctypes.byref(sw_ptr),
        )
        if hr != 0 or not sw_ptr.value:
            _log_unc(f"[WARN] Reuse Explorer: CoCreateInstance(ShellWindows) failed (hr=0x{hr & 0xFFFFFFFF:08x})")
            return False

        candidates = _collect_windows(sw_ptr.value)
        if not candidates:
            return False

        # 1. Jika tab aktif pada jendela Explorer sudah membuka path yang SAMA, cukup fokuskan.
        for _rank, frame_hwnd, _tab_hwnd, is_active, sb_ptr, _disp, _var in candidates:
            if is_active and _paths_equal(_current_path_of(sb_ptr), path):
                _focus_frame(frame_hwnd)
                return True

        # 2. Path berbeda: jangan timpa tab aktif. Jika Windows 11 bertab, buka tab baru di
        #    jendela Explorer teratas lalu arahkan tab baru tersebut ke `path`.
        target_frame = candidates[0][1]
        existing_tabs = set(_tab_children(target_frame))
        if not existing_tabs:
            # Windows 10 (tidak punya ShellTabWindowClass / tab): jangan timpa folder yang sedang dibuka.
            return False

        hr_pidl = shell32.SHParseDisplayName(path, None, ctypes.byref(pidl), 0, None)
        pidl_val = pidl.value if hr_pidl == 0 else None

        if not _focus_frame(target_frame):
            _log_unc("[WARN] Reuse Explorer: could not focus Explorer window to open a new tab")
            return False
        # Beri jeda singkat agar XAML tab strip Explorer siap menerima Ctrl+T.
        time.sleep(0.03)
        if not _send_ctrl_t():
            _log_unc("[WARN] Reuse Explorer: SendInput(Ctrl+T) failed")
            return False

        # Tunggu tab baru (ShellTabWindowClass baru) terdaftar di IShellWindows (maks ~0.8 detik).
        deadline = time.monotonic() + 0.8
        while time.monotonic() < deadline:
            time.sleep(0.025)
            cur_tabs = set(_tab_children(target_frame))
            new_tabs = cur_tabs - existing_tabs
            if not new_tabs:
                continue
            _free_windows(after_entries)
            after_entries = _collect_windows(sw_ptr.value)
            for _rk, fh, th, _act, sb_ptr, disp_ptr, _vr in after_entries:
                if fh == target_frame and th in new_tabs:
                    if _navigate_browser(sb_ptr, disp_ptr, pidl_val, path):
                        _focus_frame(target_frame)
                        return True
                    _log_unc("[WARN] Reuse Explorer: navigation failed on newly opened tab")
                    return False

        _log_unc("[WARN] Reuse Explorer: timed out waiting for new Explorer tab")
        return False
    except Exception as exc:
        _log_unc(f"[WARN] Reuse Explorer failed: {type(exc).__name__}: {exc}")
        return False
    finally:
        _free_windows(after_entries)
        _free_windows(candidates)
        if pidl.value:
            ole32.CoTaskMemFree(pidl.value)
        _release(sw_ptr.value)
        if should_uninit:
            ole32.CoUninitialize()


def open_unc_folder(path: str, *, new_window: bool):
    path = normalize_unc_path(path)
    if not new_window and _reuse_explorer(path):
        return
    if new_window:
        try:
            os.startfile(path, "opennewwindow")
            return
        except OSError as exc:
            if exc.winerror != 1155:  # ERROR_NO_ASSOCIATION, verb tidak terdaftar
                raise
    os.startfile(path)


def looks_like_drive_path(text) -> bool:
    """Cek super cepat: teks diawali 'X:\\' atau 'X:/' (tanpa teks apa pun sebelumnya)."""
    return isinstance(text, str) and len(text) <= MAX_PATH_LEN and _DRIVE_RE.match(text) is not None


def _norm(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path))


def _shares_from_registry():
    import winreg
    out = []
    key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\LanmanServer\Shares")
    with key:
        index = 0
        while True:
            try:
                name, value, _ = winreg.EnumValue(key, index)
            except OSError:
                break
            index += 1
            fields = {}
            for line in value if isinstance(value, list) else []:
                k, _, v = str(line).partition("=")
                fields[k.strip().lower()] = v
            if fields.get("type", "0") != "0" or name.endswith("$") or not fields.get("path"):
                continue      # hanya share folder biasa (bukan printer/IPC/admin share)
            out.append((_norm(fields["path"]), name))
    return out


def _shares_from_pywin32():
    import win32net
    import win32netcon
    data = win32net.NetShareEnum(None, 2)[0]
    return [(_norm(s["path"]), s["netname"]) for s in data
            if s["type"] == win32netcon.STYPE_DISKTREE and not s["netname"].endswith("$") and s["path"]]


def _read_shares() -> list:
    if sys.platform != "win32":
        return []
    for reader in (_shares_from_registry, _shares_from_pywin32):
        try:
            shares = reader()
        except Exception:
            continue
        if shares:
            return shares
    return []


def _refresh():
    global _shares, _shares_time, _refreshing
    try:
        shares = _read_shares()
    finally:
        with _lock:
            _refreshing = False
    with _lock:
        _shares, _shares_time = shares, time.monotonic()


def refresh_async():
    """Perbarui daftar share di thread latar (tidak menumpuk kalau sedang berjalan)."""
    global _refreshing
    with _lock:
        if _refreshing:
            return
        _refreshing = True
    threading.Thread(target=_refresh, name="unc-shares", daemon=True).start()


def set_shares_for_test(shares):
    global _shares, _shares_time
    with _lock:
        _shares, _shares_time = [(_norm(p), n) for p, n in shares], time.monotonic()


def _cached_shares() -> list:
    """Cache saat ini (instan). Kalau basi/belum ada, perbarui di latar untuk paste berikutnya."""
    with _lock:
        shares, age = _shares, time.monotonic() - _shares_time
    if shares is None or age > CACHE_TTL:
        refresh_async()
    return shares or []


def local_device_name() -> str:
    """Nama perangkat Windows (NetBIOS/hostname pendek) untuk host pada link UNC."""
    raw = (os.environ.get("COMPUTERNAME") or "").strip()
    if not raw:
        try:
            raw = socket.gethostname().strip()
        except Exception:
            raw = ""
    return raw.split(".", 1)[0].strip()


def unc_host(local_ip: str, *, use_device_name: bool = False) -> str:
    """Host untuk link UNC: nama perangkat bila `use_device_name=True`, selain itu `local_ip`."""
    if use_device_name:
        name = local_device_name()
        if name:
            return name
    return local_ip


def to_unc(text: str, local_ip: str):
    """Link UNC (dibungkus backtick, siap ditempel) untuk path folder `text`, atau None.
    `text` harus SELURUHNYA satu path folder yang diawali 'X:\\' (spasi di dalam path ikut)."""
    if not local_ip or not looks_like_drive_path(text):
        return None
    path = text.rstrip()                       # newline/spasi di akhir hasil copy bukan bagian path
    if _BAD_CHARS.search(path) or ":" in path[2:]:
        return None
    full = ntpath.normpath(path)
    full_n = ntpath.normcase(full)
    best = None
    for share_path, name in _cached_shares():
        base = share_path.rstrip("\\")
        if full_n == share_path or full_n == base or full_n.startswith(base + "\\"):
            if best is None or len(base) > len(best[0]):
                best = (base, name)
    if best is None:
        return None
    rest = full[len(best[0]):].strip("\\")
    unc = f"\\\\{local_ip}\\{best[1]}" + (f"\\{rest}" if rest else "")
    return f"`{unc}`"
