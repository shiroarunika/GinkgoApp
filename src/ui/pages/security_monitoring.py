"""Secret window: start:securitymonitoring — Transparent Live Security Posture & Event Monitor.

Uses five native status levels (no emojis):
  - PASS    (green)  — verified
  - WARN    (amber)  — partial protection or suboptimal configuration
  - FAIL    (red)    — security check failed
  - UNKNOWN (gray)   — not yet verified
  - N/A     (blue)   — feature does not apply in current build/mode
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

from PySide6.QtCore import QRectF, Qt, QThread, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
    QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from appearance import qfont, scrollbar_stylesheet, theme
from config import reader as configreader
from core import process_hardening, security_events, vault, vault_lock, vault_media
from data import userdata
from networking.shared import get_bound_adapter_info
from ui.components.custom_window import CustomTitleBarWindow

STATUS_PASS = "PASS"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"
STATUS_UNKNOWN = "UNKNOWN"
STATUS_NA = "N/A"

_STATUS_COLORS = {
    STATUS_PASS:    ("#2E9E6B", "#1E4D37"),
    STATUS_WARN:    ("#D99A26", "#4F3B15"),
    STATUS_FAIL:    ("#E05252", "#521E1E"),
    STATUS_UNKNOWN: ("#9AA0A6", "#35393F"),
    STATUS_NA:      ("#4B8BF5", "#1C3559"),
}


class StatusBadge(QWidget):
    """Native Qt rounded status pill with anti-aliased colored dot and uppercase label (no emojis)."""

    def __init__(self, status: str = STATUS_UNKNOWN, parent=None):
        super().__init__(parent)
        self._status = STATUS_UNKNOWN
        self.setFixedSize(96, 24)
        self.set_status(status)

    def status(self) -> str:
        return self._status

    def set_status(self, status: str):
        norm = str(status or STATUS_UNKNOWN).upper()
        if norm not in _STATUS_COLORS:
            norm = STATUS_UNKNOWN
        self._status = norm
        self.update()

    def paintEvent(self, event):
        fg_hex, bg_hex = _STATUS_COLORS[self._status]
        fg = QColor(fg_hex)
        bg = QColor(bg_hex)
        bg.setAlpha(155)
        border = QColor(fg_hex)
        border.setAlpha(170)

        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        rect = QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5)
        p.setBrush(bg)
        p.setPen(QPen(border, 1.0))
        p.drawRoundedRect(rect, 11.0, 11.0)

        # Solid status dot
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        dot_r = 4.0
        p.drawEllipse(QRectF(10.0, (self.height() - dot_r * 2) / 2.0, dot_r * 2, dot_r * 2))

        # Status text
        p.setPen(fg)
        p.setFont(qfont("Bold", 7.5))
        p.drawText(
            QRectF(22.0, 0.0, self.width() - 26.0, self.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self._status,
        )


def _check_history_db(active: bool) -> tuple[str, str]:
    db_path = os.path.join(userdata.HISTORY_DIR, "history.db")
    if not os.path.isfile(db_path):
        return STATUS_NA, "history.db has not been created yet."
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            ver = con.execute("PRAGMA user_version").fetchone()[0]
            integrity = ""
            if active:
                row = con.execute("PRAGMA integrity_check").fetchone()
                integrity = str(row[0]) if row else "unknown"
        finally:
            con.close()
    except Exception as exc:
        return STATUS_FAIL, f"Could not inspect history.db: {type(exc).__name__}"

    if active and integrity != "ok":
        return STATUS_FAIL, f"Schema v{ver}, PRAGMA integrity_check returned: {integrity}"
    if ver == 3:
        detail = "Schema v3 (blind-indexed + separated HKDF history/index subkeys)"
        if active:
            detail += " · integrity OK"
        return STATUS_PASS, detail
    if ver == 2:
        detail = "Schema v2 (blind-indexed, unified master key)"
        if active:
            detail += " · integrity OK"
        return STATUS_PASS, detail
    return STATUS_WARN, f"Legacy schema v{ver} (expected v2 or v3)"


def _scan_managed_media() -> tuple[str, str]:
    dirs = (
        userdata.VOICE_DIR,
        userdata.CLIPBOARD_DIR,
        userdata.MY_PROFILE_DIR,
        userdata.PEER_PHOTO_DIR,
        userdata.DEFAULT_AVATAR_DIR,
        os.path.join(userdata.DATA_DIR, "thumbs"),
    )
    total = 0
    encrypted = 0
    plaintext = 0
    for folder in dirs:
        if not folder or not os.path.isdir(folder):
            continue
        try:
            for entry in os.scandir(folder):
                if not entry.is_file(follow_symlinks=False):
                    continue
                low = entry.name.lower()
                if low.endswith((".tmp", ".part", ".subkey_mig")) or ".corrupt-" in low:
                    continue
                total += 1
                if vault_media.is_encrypted_file(entry.path):
                    encrypted += 1
                else:
                    plaintext += 1
        except OSError:
            continue

    disabled = configreader.get_disable_file_encryption()
    if disabled:
        return STATUS_WARN, f"Disabled for managed media ({encrypted} encrypted, {plaintext} plaintext across {total} files)"
    if total == 0:
        return STATUS_NA, "No managed media or thumbnail files stored yet."
    if plaintext == 0:
        return STATUS_PASS, f"All {encrypted} managed media & thumbnail files are vault-encrypted."
    return STATUS_WARN, f"{plaintext} of {total} managed media files are unencrypted on disk."


def _check_view_tmp() -> tuple[str, str]:
    folder = os.path.join(userdata.DATA_DIR, "cache", "view_tmp")
    if not os.path.isdir(folder):
        return STATUS_PASS, "No temporary decrypted viewer files exist."
    try:
        files = [e.name for e in os.scandir(folder) if e.is_file(follow_symlinks=False)]
    except OSError:
        return STATUS_UNKNOWN, "Could not scan cache/view_tmp."
    if not files:
        return STATUS_PASS, "cache/view_tmp is clean (0 files)."
    return STATUS_WARN, f"{len(files)} temporary decrypted file(s) currently in cache/view_tmp."


def _check_data_dir_acl() -> tuple[str, str]:
    if sys.platform != "win32":
        return STATUS_NA, "Windows NTFS ACL check only applies on Windows."
    try:
        import subprocess
        out = subprocess.check_output(
            ["icacls", userdata.DATA_DIR],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        low = out.lower()
        broad = any(tok in low for tok in ("everyone:", "builtin\\users:", "authenticated users:"))
        if broad:
            return STATUS_WARN, "DATA_DIR grants permissions to broad group (Users/Everyone)."
        return STATUS_PASS, "DATA_DIR NTFS ACL restricted to owner / SYSTEM / Administrators."
    except Exception:
        return STATUS_UNKNOWN, "Could not query DATA_DIR NTFS ACL via icacls."


def _check_release_manifest() -> tuple[str, str]:
    if not userdata.BOUND_BUILD:
        return STATUS_NA, "Development build — Ed25519 release manifest verification applies to signed Release installs."
    try:
        from core.release_trust import check_startup
        exe_dir = Path(sys.executable).parent
        is_rel = check_startup(exe_dir)
        if is_rel:
            return STATUS_PASS, f"Ed25519 release manifest verified at {exe_dir}"
        return STATUS_WARN, f"Running outside Program Files release directory ({exe_dir})"
    except Exception as exc:
        return STATUS_FAIL, f"Manifest verification failed: {exc}"


def _process_working_set_mib() -> float:
    if sys.platform != "win32":
        return 0.0
    try:
        import ctypes
        from ctypes import wintypes

        class _PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return pmc.WorkingSetSize / (1024.0 * 1024.0)
    except Exception:
        pass
    return 0.0


def collect_security_snapshot(*, active_audit: bool = False, net=None, history=None) -> list[dict]:
    """Collect structured transparent security posture sections.

    Each section: {"title": str, "items": [{"id": str, "name": str, "status": str, "detail": str}]}
    """
    sections: list[dict] = []

    # ---- 1. Build & Release Integrity ----
    if userdata.BOUND_BUILD:
        build_status, build_detail = STATUS_PASS, "Signed Release (BOUND_BUILD = True)"
    else:
        build_status, build_detail = STATUS_NA, "Development Build (BOUND_BUILD = False)"

    if active_audit:
        man_status, man_detail = _check_release_manifest()
    elif userdata.BOUND_BUILD:
        man_status, man_detail = STATUS_UNKNOWN, "Click 'Run Security Check' to re-verify Ed25519 manifest."
    else:
        man_status, man_detail = STATUS_NA, "Not applicable in Development builds."

    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    expected_dir = os.path.normcase(os.path.realpath(os.path.join(pf, "Ginkgo App")))
    cur_dir = os.path.normcase(os.path.realpath(os.path.dirname(sys.executable or "")))
    if not userdata.BOUND_BUILD:
        loc_status, loc_detail = STATUS_NA, f"Dev runtime ({os.path.basename(sys.executable)})"
    elif cur_dir == expected_dir:
        loc_status, loc_detail = STATUS_PASS, f"Installed under {os.path.join(pf, 'Ginkgo App')}"
    else:
        loc_status, loc_detail = STATUS_WARN, f"Running from non-standard path: {cur_dir}"

    sections.append({
        "title": "Build & Release Integrity",
        "items": [
            {"id": "build_mode", "name": "Build Mode", "status": build_status, "detail": build_detail},
            {"id": "ed25519_manifest", "name": "Ed25519 Release Signature", "status": man_status, "detail": man_detail},
            {"id": "install_path", "name": "Install Location", "status": loc_status, "detail": loc_detail},
        ],
    })

    # ---- 2. Vault & Cryptography ----
    v_mode = vault.protection_status()
    if v_mode == "bound_tpm":
        v_status, v_detail = STATUS_PASS, "vault.dat sealed with TPM 2.0 + GinkgoVaultService (GVA1T)"
    elif v_mode == "bound":
        v_status, v_detail = STATUS_WARN, "vault.dat sealed with GinkgoVaultService DPAPI-only (GVA1S — no TPM)"
    elif v_mode == "dpapi":
        v_status, v_detail = STATUS_WARN if userdata.BOUND_BUILD else STATUS_PASS, "vault.dat protected by Windows DPAPI (Dev profile)"
    elif v_mode == "plain":
        v_status, v_detail = STATUS_FAIL, "vault.dat is UNPROTECTED (PLAIN1)"
    else:
        v_status, v_detail = STATUS_FAIL, f"vault.dat state: {v_mode}"

    # Deep TPM 2.0 check
    force_tpm = configreader.get_force_tpm()
    if active_audit:
        if userdata.BOUND_BUILD:
            tpm_ok, tpm_detail = vault.probe_tpm_deep()
            if tpm_ok:
                tpm_status = STATUS_PASS
                tpm_msg = f"Deep TPM 2.0 probe verified ({tpm_detail})"
            elif force_tpm:
                tpm_status = STATUS_FAIL
                tpm_msg = f"Force TPM 2.0 active, deep probe FAILED ({tpm_detail})"
            else:
                tpm_status = STATUS_WARN
                tpm_msg = f"Deep TPM 2.0 probe did not pass ({tpm_detail})"
        else:
            hw_ok, hw_detail = vault.probe_tpm_hardware_local()
            if hw_ok:
                tpm_status = STATUS_WARN
                tpm_msg = f"TPM 2.0 hardware present ({hw_detail}); full RSA-OAEP sealing requires Release GinkgoVaultService"
            else:
                tpm_status = STATUS_FAIL if force_tpm else STATUS_NA
                tpm_msg = f"Local TPM 2.0 hardware unavailable ({hw_detail})"
    else:
        tpm_status = STATUS_UNKNOWN
        tpm_msg = "Click 'Run Security Check' to execute live deep TPM 2.0 verification."

    # GinkgoVaultService health
    svc = vault.service_health()
    if not userdata.BOUND_BUILD:
        svc_status, svc_detail = STATUS_NA, "Local DPAPI vault (GinkgoVaultService used in Release builds)"
    elif svc == "connected":
        svc_status, svc_detail = STATUS_PASS, "Connected to signed GinkgoVaultService over named pipe"
    elif svc == "idle":
        svc_status, svc_detail = STATUS_WARN, "GinkgoVaultService session idle"
    else:
        svc_status, svc_detail = STATUS_FAIL, f"GinkgoVaultService unreachable ({svc})"

    # Argon2id App Lock
    if vault.is_app_locked():
        lp = vault_lock.get_lock_params(vault.VAULT_FILE) or {}
        lock_status = STATUS_PASS
        lock_detail = (
            f"Enabled — {lp.get('kdf', 'Argon2id')} ({lp.get('memory_kib', 65536) // 1024} MiB, "
            f"{lp.get('iterations', 3)} iter, {lp.get('lanes', 4)} lanes) + {lp.get('cipher', 'ChaCha20-Poly1305')}"
        )
    else:
        lock_status = STATUS_WARN
        lock_detail = "Disabled — app opens automatically without passphrase prompt."

    # Separate Vault Subkeys
    if vault.subkeys_enabled():
        sk_status = STATUS_PASS
        sk_detail = "Enabled — HKDF-SHA256 isolated subkeys (identity, history, index, media, state)"
    else:
        sk_status = STATUS_WARN
        sk_detail = "Unified master key — domain subkeys not separated yet."

    db_status, db_detail = _check_history_db(active=active_audit)

    if active_audit:
        med_status, med_detail = _scan_managed_media()
        acl_status, acl_detail = _check_data_dir_acl()
    else:
        if configreader.get_disable_file_encryption():
            med_status, med_detail = STATUS_WARN, "Managed media encryption is DISABLED in Advanced Settings."
        else:
            med_status, med_detail = STATUS_UNKNOWN, "Click 'Run Security Check' to scan managed media & thumbs for plaintext."
        acl_status, acl_detail = STATUS_UNKNOWN, "Click 'Run Security Check' to inspect DATA_DIR NTFS ACL."

    tmp_status, tmp_detail = _check_view_tmp()

    sections.append({
        "title": "Vault & Cryptography",
        "items": [
            {"id": "vault_env", "name": "Vault Key Protection", "status": v_status, "detail": v_detail},
            {"id": "tpm_deep", "name": "Deep TPM 2.0 Verification", "status": tpm_status, "detail": tpm_msg},
            {"id": "vault_svc", "name": "GinkgoVaultService", "status": svc_status, "detail": svc_detail},
            {"id": "app_lock", "name": "App Lock (Argon2id)", "status": lock_status, "detail": lock_detail},
            {"id": "subkeys", "name": "Separate Vault Subkeys", "status": sk_status, "detail": sk_detail},
            {"id": "history_db", "name": "History Database & Integrity", "status": db_status, "detail": db_detail},
            {"id": "media_enc", "name": "Managed Media & Thumbnails", "status": med_status, "detail": med_detail},
            {"id": "view_tmp", "name": "Decrypted Temp Cache", "status": tmp_status, "detail": tmp_detail},
            {"id": "data_acl", "name": "Profile Directory ACL", "status": acl_status, "detail": acl_detail},
        ],
    })

    # ---- 3. Process & RAM Hardening ----
    ph = process_hardening.status()
    if sys.platform != "win32":
        ph_status, ph_detail = STATUS_NA, "Windows process mitigations only apply on Windows."
    elif ph.get("dll_dirs") and ph.get("mitigations") and ph.get("dacl"):
        ph_status, ph_detail = STATUS_PASS, "DLL search hardening, process mitigations, and process DACL active."
    else:
        missing = [k for k in ("dll_dirs", "mitigations", "dacl") if not ph.get(k)]
        ph_status, ph_detail = STATUS_WARN, f"Partial hardening — inactive: {', '.join(missing)}"

    sc_on = configreader.get_block_screen_capture()
    sc_status = STATUS_PASS if sc_on else STATUS_WARN
    sc_detail = "WDA_EXCLUDEFROMCAPTURE active on all windows." if sc_on else "Screen capture protection is OFF."

    ws_mib = _process_working_set_mib()
    hist_ram = 0
    ram_protected = True
    if history is not None:
        try:
            st = history.store.stats() if hasattr(history, "store") else history.stats()
            hist_ram = int(st.get("ram_bytes") or 0)
            ram_protected = bool(st.get("ram_protected", True))
        except Exception:
            pass
    ram_enc_status = STATUS_PASS if ram_protected else STATUS_WARN
    ram_enc_detail = f"Encrypted in-RAM history cache ({hist_ram / 1024.0:.1f} KiB) · Working set: {ws_mib:.1f} MiB"

    strict_ram = configreader.get_strict_ram_usage()
    strict_status = STATUS_PASS if strict_ram else STATUS_NA
    strict_detail = "Strict RAM budget active (24 thumbs / 8 MiB / 60s TTL)." if strict_ram else "Standard RAM budget (300 thumbs / 32 MiB / 300s TTL)."

    sections.append({
        "title": "Process & RAM Hardening",
        "items": [
            {"id": "proc_harden", "name": "Win32 Process Hardening", "status": ph_status, "detail": ph_detail},
            {"id": "ram_enc", "name": "RAM History Encryption", "status": ram_enc_status, "detail": ram_enc_detail},
            {"id": "screen_cap", "name": "Screen Capture Protection", "status": sc_status, "detail": sc_detail},
            {"id": "strict_ram", "name": "Strict RAM Usage", "status": strict_status, "detail": strict_detail},
        ],
    })

    # ---- 4. Network & Chat Security ----
    req_signed = bool(configreader.config.getboolean("security", "require_signed", fallback=True))
    epk_disabled = bool(configreader.get_force_disable_ephemeral_key())
    fs_on = bool(configreader.get_forward_secrecy_enabled()) and not epk_disabled
    if epk_disabled:
        proto_status = STATUS_WARN if req_signed else STATUS_FAIL
        proto_detail = (
            f"Ephemeral keys force-disabled (static X25519 only, Forward Secrecy OFF) · Require signed={req_signed}"
        )
    elif req_signed and fs_on:
        proto_status, proto_detail = STATUS_PASS, "Ed25519 signatures required + X25519 Forward Secrecy enabled."
    elif req_signed or fs_on:
        proto_status, proto_detail = STATUS_WARN, f"Require signed={req_signed}, Forward Secrecy={fs_on}"
    else:
        proto_status, proto_detail = STATUS_FAIL, "Both Require Signed and Forward Secrecy are disabled."

    bound_name, bound_ip = configreader.get_bound_adapter()
    if bound_name or bound_ip:
        live = get_bound_adapter_info()
        if live is not None and live.get("active", True):
            import ipaddress
            ad_status = STATUS_PASS
            iface_name = live.get("iface") or live.get("name") or bound_name or live.get("ip", "")
            live_ip = live.get("ip") or bound_ip
            prefix = live.get("prefix")
            if prefix is None:
                try:
                    prefix = ipaddress.IPv4Network(f"{live_ip}/{live.get('mask') or '255.255.255.0'}", strict=False).prefixlen
                except ValueError:
                    prefix = 24
            ad_detail = f"Bound to {iface_name} ({live_ip}/{prefix})"
        else:
            ad_status = STATUS_FAIL
            ad_detail = f"Bound adapter '{bound_name or bound_ip}' is currently offline/missing."
    else:
        ad_status = STATUS_WARN
        ad_detail = "Auto (all active network interfaces)."

    exe_block = configreader.get_block_executable_files()
    exe_status = STATUS_PASS if exe_block else STATUS_WARN
    exe_detail = "Executable extensions & PE/ELF binaries are blocked." if exe_block else "Executable file blocking is OFF."

    clear_inact = configreader.get_clear_inactive_chat()
    grace = configreader.get_clear_inactive_grace_sec()
    clr_status = STATUS_PASS if clear_inact else STATUS_NA
    clr_detail = (
        f"Enabled — clears peer chat from history.db & RAM after {grace}s offline."
        if clear_inact else "Disabled — chat history persists when peers go offline."
    )

    defer_days = configreader.get_deleted_msg_retention_days()
    defer_count = 0
    if history is not None and hasattr(history, "deferred_deleted_stats"):
        try:
            defer_count = int((history.deferred_deleted_stats() or {}).get("count") or 0)
        except Exception:
            defer_count = 0
    if clear_inact:
        def_status = STATUS_NA
        def_detail = f"Inactive while 'Clear inactive chat immediately' is ON (pending in DB: {defer_count})."
    elif defer_days > 0:
        def_status = STATUS_WARN if defer_count > 0 else STATUS_PASS
        def_detail = f"Retaining deleted messages in history.db for {defer_days} day(s) ({defer_count} pending, tagged as deleted in exports)."
    else:
        def_status = STATUS_PASS if defer_count == 0 else STATUS_WARN
        def_detail = (
            "Immediate permanent removal (0 days, 0 pending)."
            if defer_count == 0 else f"Immediate removal (0 days), but {defer_count} previously deferred message(s) remain in history.db."
        )

    peer_detail = "Network service not active yet."
    peer_status = STATUS_UNKNOWN
    if net is not None:
        try:
            peers = net.get_peers()
            total_p = len(peers)
            blocked_p = sum(1 for p in peers.values() if p.get("blocked"))
            changed_p = sum(1 for p in peers.values() if p.get("key_changed"))
            if changed_p > 0:
                peer_status = STATUS_FAIL
                peer_detail = f"{changed_p} peer(s) have unverified identity key changes! (Total: {total_p}, Blocked: {blocked_p})"
            else:
                peer_status = STATUS_PASS
                peer_detail = f"{total_p} known peer(s), {blocked_p} blocked, 0 key mismatches."
        except Exception:
            peer_status = STATUS_UNKNOWN

    sections.append({
        "title": "Network & Chat Security",
        "items": [
            {"id": "proto_crypto", "name": "Transport & Identity Crypto", "status": proto_status, "detail": proto_detail},
            {"id": "peer_trust", "name": "Peer Identity Trust", "status": peer_status, "detail": peer_detail},
            {"id": "adapter_bind", "name": "Network Adapter Binding", "status": ad_status, "detail": ad_detail},
            {"id": "block_exe", "name": "Block Executable Files", "status": exe_status, "detail": exe_detail},
            {"id": "clear_inactive", "name": "Clear Inactive Chat", "status": clr_status, "detail": clr_detail},
            {"id": "deferred_delete", "name": "Deferred Message Deletion", "status": def_status, "detail": def_detail},
        ],
    })

    return sections


class _AuditWorker(QThread):
    finished_audit = Signal(list)

    def __init__(self, net=None, history=None, parent=None):
        super().__init__(parent)
        self._net = net
        self._history = history

    def run(self):
        security_events.emit("AUDIT", "security_check_started", "Running active security check...")
        sections = collect_security_snapshot(active_audit=True, net=self._net, history=self._history)
        counts = {s: 0 for s in (STATUS_PASS, STATUS_WARN, STATUS_FAIL, STATUS_UNKNOWN, STATUS_NA)}
        for sec in sections:
            for item in sec["items"]:
                counts[item["status"]] = counts.get(item["status"], 0) + 1
        security_events.emit(
            "AUDIT", "security_check_done",
            f"Security check finished: PASS={counts[STATUS_PASS]} WARN={counts[STATUS_WARN]} "
            f"FAIL={counts[STATUS_FAIL]} UNKNOWN={counts[STATUS_UNKNOWN]} N/A={counts[STATUS_NA]}",
            level="WARN" if counts[STATUS_FAIL] > 0 else "INFO",
        )
        self.finished_audit.emit(sections)


class SecurityMonitoringWindow(CustomTitleBarWindow):
    """Secret window triggered by `start:securitymonitoring` (or Ctrl+Shift+M)."""

    _event_received = Signal(object)

    def __init__(self, *, get_net=None, get_history=None, parent=None):
        super().__init__(
            "Ginkgo App — Security Monitoring",
            width=980,
            height=700,
            min_size=(760, 540),
            parent=parent,
        )
        self._get_net = get_net
        self._get_history = get_history
        self._worker: _AuditWorker | None = None
        self._events_paused = False
        self._viewing_events = False
        self._last_audit_ts: str = "Not run yet"

        self._event_received.connect(self._on_live_event)
        security_events.subscribe(self._on_event_bus_callback)

        self._build_ui()
        self.refresh_snapshot()

    def _on_event_bus_callback(self, ev):
        try:
            self._event_received.emit(ev)
        except RuntimeError:
            pass

    def showEvent(self, event):
        super().showEvent(event)
        security_events.subscribe(self._on_event_bus_callback)

    def closeEvent(self, event):
        security_events.unsubscribe(self._on_event_bus_callback)
        super().closeEvent(event)

    def _btn_style(self, primary: bool = False) -> str:
        if primary:
            return (
                f"QPushButton {{ background-color: {theme.dialog_button.primary_background};"
                f" color: {theme.dialog_button.primary_text}; border: none; border-radius: 8px; padding: 0 16px; }}"
                f"QPushButton:hover {{ background-color: {theme.dialog_button.primary_hover}; }}"
                f"QPushButton:disabled {{ opacity: 0.5; }}"
            )
        return (
            f"QPushButton {{ background-color: {theme.dialog_button.background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.dialog.input_border}; border-radius: 8px; padding: 0 14px; }}"
            f"QPushButton:hover {{ background-color: {theme.topbar.hover}; }}"
            f"QPushButton:checked {{ background-color: {theme.dialog_button.primary_background};"
            f" color: {theme.dialog_button.primary_text}; border-color: {theme.dialog_button.primary_background}; }}"
        )

    def _build_ui(self):
        root = QWidget()
        root.setStyleSheet(f"QWidget {{ background-color: {theme.window.background}; color: {theme.text.primary}; }}")
        lay = QVBoxLayout(root)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(12)

        # ---- Top Posture Bar + 2 Required Buttons (Run Security Check / View Event) ----
        top_card = QFrame()
        top_card.setStyleSheet(
            f"QFrame {{ background-color: {theme.popup.background};"
            f" border: 1px solid {theme.border.divider}; border-radius: 14px; }}"
        )
        tc = QHBoxLayout(top_card)
        tc.setContentsMargins(18, 14, 18, 14)
        tc.setSpacing(12)

        left_col = QVBoxLayout()
        left_col.setSpacing(4)
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        lbl_t = QLabel("Security Posture Overview")
        lbl_t.setFont(qfont("Bold", 13))
        lbl_t.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
        self._overall_badge = StatusBadge(STATUS_UNKNOWN)
        title_row.addWidget(lbl_t)
        title_row.addWidget(self._overall_badge)
        title_row.addStretch(1)
        left_col.addLayout(title_row)

        self._lbl_summary = QLabel("Evaluating live security state...")
        self._lbl_summary.setFont(qfont("Regular", 9))
        self._lbl_summary.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
        left_col.addWidget(self._lbl_summary)
        tc.addLayout(left_col, stretch=1)

        self.btn_run_check = QPushButton("Run Security Check")
        self.btn_run_check.setFont(qfont("SemiBold", 9.5))
        self.btn_run_check.setFixedHeight(36)
        self.btn_run_check.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_run_check.setStyleSheet(self._btn_style(primary=True))
        self.btn_run_check.clicked.connect(self.run_security_check)

        self.btn_view_event = QPushButton("View Event")
        self.btn_view_event.setCheckable(True)
        self.btn_view_event.setFont(qfont("SemiBold", 9.5))
        self.btn_view_event.setFixedHeight(36)
        self.btn_view_event.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_event.setStyleSheet(self._btn_style(primary=False))
        self.btn_view_event.toggled.connect(self._on_toggle_view_event)

        tc.addWidget(self.btn_run_check)
        tc.addWidget(self.btn_view_event)
        lay.addWidget(top_card)

        # ---- Status Legend Bar (5 native statuses) ----
        legend_row = QHBoxLayout()
        legend_row.setContentsMargins(4, 0, 4, 0)
        legend_row.setSpacing(10)
        self._count_labels: dict[str, QLabel] = {}
        for st, desc in (
            (STATUS_PASS, "Verified"),
            (STATUS_WARN, "Partial / Suboptimal"),
            (STATUS_FAIL, "Failed"),
            (STATUS_UNKNOWN, "Unverified"),
            (STATUS_NA, "Not Applicable"),
        ):
            badge = StatusBadge(st)
            cnt = QLabel("0")
            cnt.setFont(qfont("SemiBold", 8.5))
            cnt.setToolTip(desc)
            cnt.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
            legend_row.addWidget(badge)
            legend_row.addWidget(cnt)
            self._count_labels[st] = cnt
        legend_row.addStretch(1)
        self._lbl_audit_time = QLabel("Last active check: Not run yet")
        self._lbl_audit_time.setFont(qfont("Regular", 8.5))
        self._lbl_audit_time.setStyleSheet(f"color: {theme.text.secondary}; background: transparent;")
        legend_row.addWidget(self._lbl_audit_time)
        lay.addLayout(legend_row)

        # ---- Stacked Body: [0] Posture Dashboard, [1] Live Event Viewer ----
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_dashboard_view())
        self.stack.addWidget(self._build_event_view())
        lay.addWidget(self.stack, stretch=1)

        self.set_body_widget(root)

    def _build_dashboard_view(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }" + scrollbar_stylesheet())
        scroll.viewport().setStyleSheet("QWidget#qt_scrollarea_viewport { background: transparent; }")

        self._dash_host = QWidget()
        self._dash_host.setStyleSheet("background: transparent;")
        self._dash_lay = QVBoxLayout(self._dash_host)
        self._dash_lay.setContentsMargins(0, 4, 6, 12)
        self._dash_lay.setSpacing(14)
        self._dash_lay.addStretch(1)
        scroll.setWidget(self._dash_host)
        return scroll

    def _build_event_view(self) -> QWidget:
        page = QWidget()
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.cmb_ev_cat = QComboBox()
        self.cmb_ev_cat.addItems(["ALL", "VAULT", "SECURITY", "NET", "NETWORK", "TRANSFER", "CHAT", "RAM", "AUDIT", "UI", "SYSTEM"])
        self.cmb_ev_cat.setFixedWidth(120)
        self.cmb_ev_cat.currentIndexChanged.connect(self._render_events)

        self.cmb_ev_lvl = QComboBox()
        self.cmb_ev_lvl.addItems(["ALL", "INFO", "WARN", "ERROR", "ALERT"])
        self.cmb_ev_lvl.setFixedWidth(100)
        self.cmb_ev_lvl.currentIndexChanged.connect(self._render_events)

        self.edit_ev_search = QLineEdit()
        self.edit_ev_search.setPlaceholderText("Filter events by text or action...")
        self.edit_ev_search.setStyleSheet(
            f"QLineEdit {{ background-color: {theme.dialog.input_background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.dialog.input_border}; border-radius: 8px; padding: 6px 10px; }}"
        )
        self.edit_ev_search.textChanged.connect(self._render_events)

        self.btn_ev_pause = QPushButton("Pause")
        self.btn_ev_pause.setCheckable(True)
        self.btn_ev_pause.setFixedHeight(32)
        self.btn_ev_pause.setStyleSheet(self._btn_style(primary=False))
        self.btn_ev_pause.toggled.connect(self._on_toggle_pause_events)

        btn_ev_clear = QPushButton("Clear")
        btn_ev_clear.setFixedHeight(32)
        btn_ev_clear.setStyleSheet(self._btn_style(primary=False))
        btn_ev_clear.clicked.connect(self._on_clear_events)

        bar.addWidget(self.cmb_ev_cat)
        bar.addWidget(self.cmb_ev_lvl)
        bar.addWidget(self.edit_ev_search, stretch=1)
        bar.addWidget(self.btn_ev_pause)
        bar.addWidget(btn_ev_clear)
        lay.addLayout(bar)

        self.txt_events = QPlainTextEdit()
        self.txt_events.setReadOnly(True)
        self.txt_events.setFont(qfont("Regular", 9))
        self.txt_events.setStyleSheet(
            f"QPlainTextEdit {{ background-color: {theme.popup.background}; color: {theme.text.primary};"
            f" border: 1px solid {theme.border.divider}; border-radius: 12px; padding: 10px;"
            f" font-family: 'Cascadia Mono', 'Consolas', monospace; }}"
            + scrollbar_stylesheet()
        )
        lay.addWidget(self.txt_events, stretch=1)
        return page

    def _render_sections(self, sections: list[dict]):
        while self._dash_lay.count():
            it = self._dash_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()

        counts = {s: 0 for s in (STATUS_PASS, STATUS_WARN, STATUS_FAIL, STATUS_UNKNOWN, STATUS_NA)}

        for sec in sections:
            card = QFrame()
            card.setStyleSheet(
                f"QFrame {{ background-color: {theme.popup.background};"
                f" border: 1px solid {theme.border.divider}; border-radius: 14px; }}"
            )
            cl = QVBoxLayout(card)
            cl.setContentsMargins(18, 14, 18, 14)
            cl.setSpacing(8)

            hdr = QLabel(sec["title"])
            hdr.setFont(qfont("Bold", 10.5))
            hdr.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
            cl.addWidget(hdr)

            for idx, item in enumerate(sec["items"]):
                st = item["status"]
                counts[st] = counts.get(st, 0) + 1
                if idx > 0:
                    sep = QFrame()
                    sep.setFixedHeight(1)
                    sep.setStyleSheet(f"background-color: {theme.border.divider}; border: none;")
                    cl.addWidget(sep)

                row = QHBoxLayout()
                row.setSpacing(12)
                badge = StatusBadge(st)
                row.addWidget(badge, alignment=Qt.AlignmentFlag.AlignTop)

                text_col = QVBoxLayout()
                text_col.setSpacing(2)
                lbl_name = QLabel(item["name"])
                lbl_name.setFont(qfont("SemiBold", 9.5))
                lbl_name.setStyleSheet(f"color: {theme.text.primary}; background: transparent; border: none;")
                lbl_det = QLabel(item["detail"])
                lbl_det.setWordWrap(True)
                lbl_det.setFont(qfont("Regular", 8.5))
                lbl_det.setStyleSheet(f"color: {theme.text.secondary}; background: transparent; border: none;")
                text_col.addWidget(lbl_name)
                text_col.addWidget(lbl_det)
                row.addLayout(text_col, stretch=1)
                cl.addLayout(row)

            self._dash_lay.addWidget(card)

        self._dash_lay.addStretch(1)

        for st, lbl in self._count_labels.items():
            lbl.setText(str(counts.get(st, 0)))

        if counts[STATUS_FAIL] > 0:
            overall = STATUS_FAIL
            summary = f"{counts[STATUS_FAIL]} check(s) failed — immediate attention recommended."
        elif counts[STATUS_WARN] > 0:
            overall = STATUS_WARN
            summary = f"{counts[STATUS_PASS]} verified, {counts[STATUS_WARN]} warning(s), {counts[STATUS_UNKNOWN]} unverified."
        elif counts[STATUS_UNKNOWN] > 0:
            overall = STATUS_UNKNOWN
            summary = f"{counts[STATUS_PASS]} verified; run an active Security Check to verify remaining items."
        else:
            overall = STATUS_PASS
            summary = f"All {counts[STATUS_PASS]} applicable security checks passed."

        self._overall_badge.set_status(overall)
        self._lbl_summary.setText(summary)

    def refresh_snapshot(self):
        net = self._get_net() if callable(self._get_net) else None
        hist = self._get_history() if callable(self._get_history) else None
        sections = collect_security_snapshot(active_audit=False, net=net, history=hist)
        self._render_sections(sections)
        if self._viewing_events:
            self._render_events()

    def run_security_check(self):
        if self._worker is not None and self._worker.isRunning():
            return
        self.btn_run_check.setEnabled(False)
        self.btn_run_check.setText("Checking...")
        net = self._get_net() if callable(self._get_net) else None
        hist = self._get_history() if callable(self._get_history) else None
        self._worker = _AuditWorker(net=net, history=hist, parent=self)
        self._worker.finished_audit.connect(self._on_audit_finished)
        self._worker.start()

    def _on_audit_finished(self, sections: list):
        self._last_audit_ts = time.strftime("%H:%M:%S")
        self._lbl_audit_time.setText(f"Last active check: {self._last_audit_ts}")
        self.btn_run_check.setEnabled(True)
        self.btn_run_check.setText("Run Security Check")
        self._render_sections(sections)
        if self._viewing_events:
            self._render_events()

    def _on_toggle_view_event(self, checked: bool):
        self._viewing_events = bool(checked)
        self.btn_view_event.setText("Back to Status" if checked else "View Event")
        self.stack.setCurrentIndex(1 if checked else 0)
        if checked:
            self._render_events()

    def _on_toggle_pause_events(self, paused: bool):
        self._events_paused = bool(paused)
        self.btn_ev_pause.setText("Resume" if paused else "Pause")
        if not paused:
            self._render_events()

    def _on_clear_events(self):
        security_events.clear()
        self.txt_events.clear()

    def _ev_fields(self, ev) -> tuple[str, str, str, str, str]:
        if isinstance(ev, dict):
            return (
                str(ev.get("ts_str", "")),
                str(ev.get("level", "INFO")),
                str(ev.get("category", "")),
                str(ev.get("action", "")),
                str(ev.get("detail", "")),
            )
        ts_str = ev.formatted_time() if hasattr(ev, "formatted_time") else ""
        return (
            ts_str,
            str(getattr(ev, "level", "INFO")),
            str(getattr(ev, "category", "")),
            str(getattr(ev, "action", "")),
            str(getattr(ev, "detail", "")),
        )

    def _format_event(self, ev) -> str:
        ts_str, lvl, cat, act, det = self._ev_fields(ev)
        return f"[{ts_str}] [{lvl:5s}] [{cat:8s}] {act}: {det}"

    def _event_matches_filter(self, ev) -> bool:
        _ts, lvl, cat, act, det = self._ev_fields(ev)
        want_cat = self.cmb_ev_cat.currentText()
        want_lvl = self.cmb_ev_lvl.currentText()
        q = self.edit_ev_search.text().strip().lower()
        if want_cat != "ALL" and cat != want_cat:
            return False
        if want_lvl != "ALL" and lvl != want_lvl:
            return False
        if q:
            hay = f"{cat} {act} {det}".lower()
            if q not in hay:
                return False
        return True

    def _render_events(self):
        events = security_events.snapshot(limit=500)
        lines = [self._format_event(e) for e in events if self._event_matches_filter(e)]
        self.txt_events.setPlainText("\n".join(lines))
        bar = self.txt_events.verticalScrollBar()
        if bar is not None:
            bar.setValue(bar.maximum())

    def _on_live_event(self, ev):
        if self._events_paused or not self._viewing_events:
            return
        if not self._event_matches_filter(ev):
            return
        self.txt_events.appendPlainText(self._format_event(ev))
