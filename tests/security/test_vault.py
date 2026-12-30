from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class VaultTests(unittest.TestCase):
    def run_isolated(self, source):
        with tempfile.TemporaryDirectory() as profile:
            env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), GINKGO_DATA_DIR=profile)
            subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
from unittest.mock import patch
from data import userdata, _history_native as native
from core import vault
from data.history_store import HistoryStore
from cryptography.fernet import Fernet, InvalidToken
""" + source], cwd=ROOT, env=env, check=True, timeout=30)

    def test_bound_migration_and_no_raw_key(self):
        self.run_isolated("""
cipher = Fernet(Fernet.generate_key())
userdata.BOUND_BUILD = True
path = Path(vault.VAULT_FILE)
path.write_bytes(b"DPAPI1:synthetic")
identity = cipher.encrypt(b"test identity")
Path(vault.SECRETS_FILE).write_bytes(identity)
def service(op, data):
    if op == 1:
        assert data in (b"DPAPI1:synthetic", b"GVA1Twrapped")
        return b"GVA1Twrapped"
    if op == 2:
        return cipher.encrypt(data)
    if op == 3:
        return cipher.decrypt(data)
with patch.object(native, 'vault_call', service):
    vault.ensure_available()
    assert vault.history_credentials() == b""
    assert vault._raw_key_32 is None
    assert path.read_bytes() == b"GVA1Twrapped"
    assert vault.protection_status() == "bound_tpm"
    assert vault.decrypt(identity) == b"test identity"
    assert vault.decrypt(vault.encrypt(b'check')) == b'check'
""")

    def test_failure_keeps_original_key(self):
        self.run_isolated("""
userdata.BOUND_BUILD = True
path = Path(vault.VAULT_FILE)
for original in (b"DPAPI1:synthetic", b"GVA1Twrapped", b"GVA1Swrapped"):
    path.write_bytes(original)
    with patch.object(native, "vault_call", side_effect=OSError("service offline")):
        try:
            vault.ensure_available()
        except vault.VaultUnavailable:
            pass
        else:
            raise AssertionError("unexpected fallback")
        assert path.read_bytes() == original
        assert vault._fernet is None
""")

    def test_reopen_failure_keeps_previous_envelope(self):
        self.run_isolated("""
userdata.BOUND_BUILD = True
path = Path(vault.VAULT_FILE)
path.write_bytes(b"DPAPI1:synthetic")
with patch.object(native, "vault_call", side_effect=[b"GVA1Twrapped", b"token", OSError("TPM offline")]):
    try:
        vault.ensure_available()
    except vault.VaultUnavailable:
        pass
    else:
        raise AssertionError("unexpected replacement")
assert path.read_bytes() == b"DPAPI1:synthetic"
""")

    def test_no_session_rolls_back_writes(self):
        self.run_isolated("""
import sqlite3
db = str(Path(userdata.HISTORY_DIR, "history.db"))
handle = native.engine_open(db, b"")
try:
    native.engine_apply_ops(handle, "p", "p", [(1, 0, {"content":"sensitive","type":"text"})])
except OSError:
    pass
else:
    raise AssertionError("failed to block write")
native.engine_close(handle)
with sqlite3.connect(db) as conn:
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
""")

    def test_history_search_gallery_export(self):
        self.run_isolated("""
store = HistoryStore()
media = str(Path(userdata.ROAMING_DIR, "clipboard", "clip.png"))
new = str(Path(userdata.DATA_DIR, "clipboard", "clip.png"))
store.apply_ops("p", [(1, i, {"msg_id":str(i), "type":"text","content":"sample " + str(i)}) for i in range(300)])
store.apply_ops("p", [(1, 300, {"msg_id":"picture","type":"image","content":media}),
                      (1, 301, {"msg_id":"text","type":"text","content":media})])
store.close()
assert len(store.search_disk("p","sample")) == 300
assert store.gallery_disk("p")[0]["content"] == new
assert store.find_message("p","text")["content"] == media
assert store.load_recent("p")[0] == 302
assert store.find_cached_message("picture")[1]["content"] == new
import json
assert len(json.loads(store.export_all_chats()[0][1])["messages"]) == 302
store.close()
""")

    def test_temporary_failure_preserves_legacy_history(self):
        self.run_isolated("""
from data import history_crypto
path = Path(userdata.HISTORY_DIR, 'peer.json')
path.write_bytes(b'gAAAA-example')
with patch.object(vault,'decode_stored',side_effect=vault.VaultUnavailable('offline')):
    try:
        history_crypto.load_history_decrypted(str(path))
    except OSError:
        pass
    else:
        raise AssertionError("temporary failure was swallowed")
assert path.read_bytes() == b'gAAAA-example'
""")

    def test_ram_cache_protected_and_wipe_preserves_history(self):
        self.run_isolated("""
from ui.chat.history import HistoryManager
mgr = HistoryManager()
mgr.set_active_peer("p1")
mgr.append("p1", {"msg_id": "m1", "type": "text", "content": "rahasia ram 1", "epoch": 100.0})
mgr.append("p1", {"msg_id": "m2", "type": "text", "content": "rahasia ram 2", "epoch": 101.0})
mgr.flush()
stats = mgr.cache_stats()
assert stats["peers"] == 1 and stats["ram_bytes"] > 0
assert stats["ram_protected"] is True
wiped = mgr.wipe_ram_cache(include_active=True)
assert wiped == 1
after = mgr.cache_stats()
assert after["peers"] == 0 and after["ram_bytes"] == 0
# Existing history.db remains intact and reloads seamlessly without migration.
reloaded = mgr.messages("p1")
assert [m["content"] for m in reloaded] == ["rahasia ram 1", "rahasia ram 2"]
mgr.stop()
""")

    @unittest.skipUnless(os.name == "nt", "Windows process hardening test")
    def test_process_hardening_blocks_vm_read_and_injection(self):
        import ctypes
        from ctypes import wintypes

        with tempfile.TemporaryDirectory() as profile:
            ready_file = Path(profile) / "ready.txt"
            stop_file = Path(profile) / "stop.txt"
            env = dict(
                os.environ,
                PYTHONPATH=str(ROOT / "src"),
                GINKGO_DATA_DIR=profile,
                GINKGO_HARDEN_PROCESS="1",
            )
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", f"""
import json, os, time
from pathlib import Path
from core import process_hardening
st = process_hardening.harden_current_process()
Path({str(ready_file)!r}).write_text(json.dumps({{"pid": os.getpid(), "status": st}}), encoding="utf-8")
end = time.monotonic() + 10.0
while time.monotonic() < end and not Path({str(stop_file)!r}).exists():
    time.sleep(0.05)
"""],
                cwd=ROOT,
                env=env,
            )
            try:
                import json, time
                deadline = time.monotonic() + 10.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists(), "Hardened child process did not start")
                payload = json.loads(ready_file.read_text(encoding="utf-8"))
                target_pid = int(payload["pid"])
                st = payload["status"]
                self.assertTrue(st["dacl"], f"DACL hardening failed: {st}")
                self.assertTrue(st["mitigations"], f"Mitigation policies failed: {st}")

                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                kernel32.OpenProcess.restype = wintypes.HANDLE
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

                PROCESS_VM_READ = 0x0010
                PROCESS_VM_WRITE = 0x0020
                PROCESS_CREATE_THREAD = 0x0002
                PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                SYNCHRONIZE = 0x00100000

                # Sibling same-user process must be denied memory reading and thread injection.
                h_read = kernel32.OpenProcess(PROCESS_VM_READ, False, target_pid)
                err_read = ctypes.get_last_error()
                if h_read:
                    kernel32.CloseHandle(h_read)
                self.assertFalse(h_read, "PROCESS_VM_READ unexpectedly succeeded on hardened process")
                self.assertEqual(err_read, 5)  # ERROR_ACCESS_DENIED

                h_inject = kernel32.OpenProcess(PROCESS_VM_WRITE | PROCESS_CREATE_THREAD, False, target_pid)
                err_inject = ctypes.get_last_error()
                if h_inject:
                    kernel32.CloseHandle(h_inject)
                self.assertFalse(h_inject, "PROCESS_VM_WRITE|CREATE_THREAD unexpectedly succeeded")
                self.assertEqual(err_inject, 5)

                # Limited query + synchronize (used by GinkgoVaultService) must remain allowed.
                h_query = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, target_pid)
                err_query = ctypes.get_last_error()
                self.assertTrue(
                    bool(h_query),
                    f"PROCESS_QUERY_LIMITED_INFORMATION|SYNCHRONIZE was blocked (pid={target_pid}, err={err_query})",
                )
                kernel32.CloseHandle(h_query)
            finally:
                stop_file.write_text("1", encoding="utf-8")
                child.wait(timeout=5)

    def test_hardening_runs_before_userdata_and_sanitizes_qt_env(self):
        with tempfile.TemporaryDirectory() as profile:
            env = dict(
                os.environ,
                PYTHONPATH=str(ROOT / "src"),
                GINKGO_DATA_DIR=profile,
                GINKGO_HARDEN_PROCESS="1",
                QT_PLUGIN_PATH=r"C:\Temp\evil_plugins",
                QT_QPA_PLATFORM_PLUGIN_PATH=r"C:\Temp\evil_qpa",
            )
            subprocess.run(
                [sys.executable, "-B", "-c", """
import os, sys
from core import process_hardening
assert "data.userdata" not in sys.modules
st = process_hardening.harden_current_process()
assert "data.userdata" not in sys.modules
if os.name == "nt":
    assert st["active"] is True
    assert "QT_PLUGIN_PATH" not in os.environ
    assert "QT_QPA_PLATFORM_PLUGIN_PATH" not in os.environ
"""],
                cwd=ROOT,
                env=env,
                check=True,
                timeout=30,
            )

    def test_bound_vault_diagnostics(self):
        sys.path.insert(0, str(ROOT / "src"))
        from core import bound_vault
        expected = bound_vault._expected_installed_exe()
        msg_path = bound_vault.diagnose_unavailable(exe_path=r"G:\dev\dist_nuitka\main.dist\GinkgoApp.exe", service_state="missing")
        self.assertIn("cannot run from", msg_path)
        self.assertIn("01 Build Nuitka Dev.bat", msg_path)
        msg_missing = bound_vault.diagnose_unavailable(exe_path=expected, service_state="missing")
        self.assertIn("not installed", msg_missing)
        msg_stopped = bound_vault.diagnose_unavailable(exe_path=expected, service_state="stopped")
        self.assertIn("stopped", msg_stopped)
        msg_denied = bound_vault.diagnose_unavailable(exe_path=expected, service_state="running")
        self.assertIn("denied access", msg_denied)

    def test_ephemeral_incognito_ram_protected_and_survives_cache_wipe(self):
        self.run_isolated("""
from ui.chat.history import HistoryManager
mgr = HistoryManager()
tid = "INCOGNITO-sess1"
mgr.append(tid, {"msg_id": "i1", "type": "text", "content": "secret incognito 1", "epoch": 100.0})
prev = mgr.append(tid, {"msg_id": "i2", "type": "text", "content": "secret incognito 2", "epoch": 101.0})
assert prev is not None and prev["msg_id"] == "i1"
st = mgr.cache_stats()
assert st["ephemeral_chats"] == 1 and st["ephemeral_messages"] == 2
assert st["ephemeral_ram_protected"] is True
assert len(mgr.search_messages(tid, "incognito 2")) == 1
m2 = mgr.find_message(tid, "i2")
assert m2 is not None and m2["content"] == "secret incognito 2"
mgr.update_message(tid, m2, {"status": "delivered"})
assert mgr.find_message(tid, "i2")["status"] == "delivered"
mgr.wipe_ram_cache(include_active=True)
assert [m["content"] for m in mgr.cached_messages(tid)] == ["secret incognito 1", "secret incognito 2"]
assert mgr.remove(tid, {"msg_id": "i1"}) is True
assert mgr.cached_message_count(tid) == 1
assert mgr.delete(tid) is True
assert mgr.cached_message_count(tid) == 0
mgr.stop()
""")

    def test_notification_context_default_off_and_avatar_in_data_dir(self):
        self.run_isolated("""
import configparser, os
from pathlib import Path
from config import reader
from utils import notif_helper
cfg = configparser.ConfigParser(interpolation=None)
cfg.read(Path("config/config.conf"), encoding="utf-8")
assert cfg.getboolean("notification", "show_context") is False
assert reader.get_show_notification_context() is False
av_dir = os.path.normcase(os.path.abspath(notif_helper._avatar_dir()))
data_dir = os.path.normcase(os.path.abspath(userdata.DATA_DIR))
assert os.path.commonpath([av_dir, data_dir]) == data_dir
""")
