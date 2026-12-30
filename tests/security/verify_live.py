"""Read-only live security check for an installed GinkgoApp instance."""
import csv
import ctypes
from ctypes import wintypes
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]


def check_service() -> None:
    print("=== 1. GinkgoVault Windows Service ===", flush=True)
    res = subprocess.run(["sc.exe", "query", "GinkgoVault"], capture_output=True, text=True)
    lines = [ln.strip() for ln in res.stdout.splitlines() if any(k in ln for k in ("SERVICE_NAME", "STATE"))]
    if lines:
        for ln in lines:
            print(" ", ln, flush=True)
    else:
        print("  Service GinkgoVault not found or unavailable.", flush=True)


def check_local_profile() -> None:
    print("\n=== 2. Local Profile Migration & Vault Mode ===", flush=True)
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "GinkgoApp"
    marker = local / ".profile-v1.json"
    vault_file = local / "vault.dat"
    print("  .profile-v1.json:", marker.read_text(encoding="utf-8").strip() if marker.exists() else "MISSING", flush=True)
    if vault_file.exists():
        head = vault_file.read_bytes()[:5]
        mode = {
            b"GVA1T": "App-bound + TPM 2.0 (GVA1T)",
            b"GVA1S": "App-bound Software (GVA1S)",
            b"DPAPI": "Legacy DPAPI",
        }.get(head, repr(head))
        print("  vault.dat:", mode, flush=True)
    else:
        print("  vault.dat: MISSING", flush=True)


def check_live_process() -> list[int]:
    print("\n=== 3. Live GinkgoApp.exe RAM Access & Injection Protection ===", flush=True)
    tl = subprocess.run(
        ["tasklist.exe", "/FI", "IMAGENAME eq GinkgoApp.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True,
    )
    pids = [
        int(row[1])
        for row in csv.reader(io.StringIO(tl.stdout))
        if len(row) >= 2 and row[0].lower() == "ginkgoapp.exe" and row[1].isdigit()
    ]
    if not pids:
        print("  GinkgoApp.exe is not currently running.", flush=True)
        return []

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    checks = [
        ("PROCESS_VM_READ (external RAM read)", 0x0010, True),
        ("PROCESS_VM_WRITE|CREATE_THREAD (DLL/thread injection)", 0x0022, True),
        ("PROCESS_DUP_HANDLE (handle duplication)", 0x0040, True),
        ("PROCESS_QUERY_LIMITED_INFORMATION (normal status query)", 0x1000, False),
    ]
    for pid in pids:
        print(f"  PID {pid}:", flush=True)
        for label, mask, expect_blocked in checks:
            handle = k32.OpenProcess(mask, False, pid)
            err = ctypes.get_last_error()
            if handle:
                k32.CloseHandle(handle)
                tag = "PASS (allowed)" if not expect_blocked else "FAIL (ALLOWED!)"
            else:
                tag = f"PASS (BLOCKED, err={err})" if expect_blocked and err == 5 else f"INFO (blocked, err={err})"
            print(f"    [{tag}] {label}", flush=True)
    return pids


def check_window_capture_protection(pids: list[int]) -> None:
    print("\n=== 4. Live Window Screen-Capture Protection (WDA_EXCLUDEFROMCAPTURE) ===", flush=True)
    if not pids:
        print("  Skipped (GinkgoApp.exe is not running).", flush=True)
        return

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowDisplayAffinity.restype = wintypes.BOOL

    pid_set = set(pids)
    found = []

    def _cb(hwnd, _lparam):
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pid_set and user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            aff = wintypes.DWORD(0)
            ok = bool(user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(aff)))
            found.append((int(hwnd), pid.value, buf.value, ok, int(aff.value)))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not found:
        print("  No visible top-level GinkgoApp window found (may be hidden in tray).", flush=True)
        return
    for hwnd, pid, title, ok, aff in found:
        label = title or "<untitled>"
        if ok and aff == 0x11:
            state = "PROTECTED (WDA_EXCLUDEFROMCAPTURE=0x11 -> black/hidden in screen capture)"
        elif ok and aff == 0x00:
            state = "OFF (WDA_NONE=0x00 -> toggle 'Block screenshots & screen capture' is off)"
        elif ok:
            state = f"CUSTOM (affinity=0x{aff:02x})"
        else:
            state = f"UNKNOWN (GetWindowDisplayAffinity failed, err={ctypes.get_last_error()})"
        print(f"  HWND=0x{hwnd:x} (PID {pid}, '{label}'): {state}", flush=True)


def check_native_ram_encryption() -> None:
    print("\n=== 5. Native RAM Encryption Check (CryptProtectMemory + Wipe) ===", flush=True)
    probe = """
import gc
from ui.chat.history import HistoryManager

mgr = HistoryManager()
mgr.set_active_peer("peer_test")
mgr.append("peer_test", {"msg_id": "m1", "type": "text", "content": "SENTINEL_REGULAR_CHAT_9911", "epoch": 100.0})
mgr.flush()

incog = "INCOGNITO-verify1"
mgr.append(incog, {"msg_id": "i1", "type": "text", "content": "SENTINEL_INCOGNITO_CHAT_8822", "epoch": 101.0})

st = mgr.cache_stats()
print(f"  Regular RAM cache:   peers={st['peers']}, ram_bytes={st['ram_bytes']}, ram_protected={st['ram_protected']}")
print(f"  Incognito RAM store: chats={st['ephemeral_chats']}, msgs={st['ephemeral_messages']}, ram_protected={st['ephemeral_ram_protected']}")
assert st["ram_protected"] is True
assert st["ephemeral_ram_protected"] is True

wiped = mgr.wipe_ram_cache(include_active=True)
gc.collect()
st_after = mgr.cache_stats()
print(f"  After wipe_ram_cache: wiped_peers={wiped}, ram_bytes={st_after['ram_bytes']}, incognito_preserved={st_after['ephemeral_messages']}")
assert st_after["peers"] == 0 and st_after["ram_bytes"] == 0
assert mgr.cached_message_count(incog) == 1
assert mgr.delete(incog) is True
assert mgr.cached_message_count(incog) == 0

reloaded = mgr.messages("peer_test")
assert len(reloaded) == 1 and reloaded[0]["content"] == "SENTINEL_REGULAR_CHAT_9911"
print("  PASS: Regular + Incognito RAM encrypted via CryptProtectMemory, wipe verified, history intact.")
mgr.stop()
"""
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), GINKGO_DATA_DIR=tmp)
        subprocess.run([sys.executable, "-B", "-c", probe], cwd=ROOT, env=env, check=True)


def main() -> int:
    check_service()
    check_local_profile()
    pids = check_live_process()
    check_window_capture_protection(pids)
    check_native_ram_encryption()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
