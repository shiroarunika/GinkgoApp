import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from PySide6.QtCore import QLockFile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from data import profile_migration as migration, profile_settings as settings
from core.windows_dpapi import dpapi


def write(path, text):
    Path(path).write_bytes(text.encode())


class Profiles(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.old = Path(folder.name, "Roaming")
        self.new = Path(folder.name, "Local")
        self.old.mkdir()

    def run_migration(self):
        migration.migrate(self.old, self.new, write)

    def test_known_folders(self):
        for flag in (True, False):
            self.assertTrue(migration.known_folder(flag).is_absolute())

    def test_mixed_settings_and_assets(self):
        write(self.old / "config.conf", f"[theme]\ncurrent_theme=dark\n[rootacc]\npp_path={self.old}/profile/a.jpg\n"
              "[audio]\noutput_device=123\n[security]\nrequire_signed=true\n")
        write(self.old / "theme.json", '{"name":"Night","dark":{}}')
        write(self.old / "storage.json", json.dumps({"saved_files_dir":str(self.old / "downloads")}))
        write(self.old / "window_state.json", "{}")
        (self.old / "voicenotes").mkdir()
        write(self.old / "voicenotes" / "1.wav", "audio")
        self.run_migration()
        self.run_migration()
        self.assertEqual({f.name for f in self.old.iterdir()}, {"config.conf", "theme.json"})
        self.assertNotIn("output_device", (self.old / "config.conf").read_text())
        cfg = settings.read(self.old / "config.conf", self.new / "device.conf")
        self.assertEqual(cfg["audio"]["output_device"], "123")
        self.assertTrue(cfg["rootacc"]["pp_path"].startswith(str(self.new)))
        self.assertEqual(json.loads((self.new / "storage.json").read_text())["saved_files_dir"], str(self.new / "downloads"))
        self.assertEqual((self.new / "voicenotes/1.wav").read_text(), "audio")

    def test_lock(self):
        lock = QLockFile(str(self.old / "ginkgo.lock"))
        self.assertTrue(lock.tryLock(0))
        try:
            with self.assertRaises(OSError):
                self.run_migration()
        finally:
            lock.unlock()

    def test_changed_destination_after_interruption(self):
        write(self.old / "window_state.json", "{}")
        write(self.old / "config.conf", "[quick_reply]\nmode=urgent")
        def interrupt(path, value):
            if Path(path).name == "config.conf":
                raise PermissionError("locked file")
            write(path, value)
        with self.assertRaises(PermissionError):
            migration.migrate(self.old, self.new, interrupt)
        write(self.new / "window_state.json", "changed")
        with self.assertRaises(OSError):
            self.run_migration()
        self.assertEqual((self.old / "window_state.json").read_text(), "{}")

    def test_stale_synced_profile(self):
        self.run_migration()
        write(self.old / "vault.dat", "stale")
        with self.assertRaises(OSError):
            self.run_migration()
        self.assertFalse((self.new / "vault.dat").exists())

    def test_legacy_pending_import(self):
        stage = self.old / "import_pending/staged"
        stage.mkdir(parents=True)
        write(stage / "config.conf", f"[rootacc]\npp_path={self.old}/profile/me.jpg")
        self.run_migration()
        imported = (self.new / "import_pending/staged/config.conf").read_text()
        self.assertIn(str(self.new), imported)
        self.assertNotIn(str(self.old), imported)

    def test_malicious_roaming_override(self):
        self.old.mkdir(exist_ok=True)
        self.new.mkdir()
        write(self.old / "config.conf", "[security]\nrequire_signed=false\n[theme]\ncurrent_theme=white")
        write(self.new / "device.conf", "[security]\nrequire_signed=true")
        cfg = settings.read(self.old / "config.conf", self.new / "device.conf")
        self.assertTrue(cfg.getboolean("security", "require_signed"))
        self.assertEqual(cfg.get("theme", "current_theme"), "white")

    def test_conflict(self):
        self.new.mkdir()
        for folder in (self.old, self.new):
            write(folder / "vault.dat", folder.name)
        with self.assertRaises(OSError):
            self.run_migration()
        for folder in (self.old, self.new):
            self.assertEqual((folder / "vault.dat").read_text(), folder.name)

    def test_interrupted_copy(self):
        write(self.old / "secrets.conf", "[secrets]\nuuid=old")
        with self.assertRaises(OSError):
            migration.migrate(self.old, self.new, write, lambda _: self.fail_io())
        self.assertTrue((self.old / "secrets.conf").exists())
        self.run_migration()
        self.assertIn("uuid=old", (self.new / "secrets.conf").read_text())
        self.assertFalse((self.old / "secrets.conf").exists())

    def fail_io(self):
        raise OSError("simulated interruption")

    def test_disk_full(self):
        write(self.old / "secrets.conf", "original")
        with patch.object(migration.shutil, "disk_usage") as usage:
            usage.return_value.free = 0
            with self.assertRaises(OSError):
                self.run_migration()
        self.assertTrue((self.old / "secrets.conf").exists())

    def test_invalid_vault(self):
        write(self.old / "vault.dat", "unknown")
        with self.assertRaises(OSError):
            self.run_migration()
        self.assertEqual((self.old / "vault.dat").read_text(), "unknown")

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI")
    def test_windows_vault_and_wal(self):
        key = Fernet.generate_key()
        cipher = Fernet(key)
        (self.old / "vault.dat").write_bytes(b"DPAPI1:" + dpapi(key, True))
        (self.old / "secrets.dat").write_bytes(cipher.encrypt(b"[secrets]\nuuid=u1"))
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp, "history.db")
            c = sqlite3.connect(db)
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, target_id, payload)")
                c.execute("INSERT INTO messages VALUES (1,'peer',?)", (cipher.encrypt(b"hello"),))
                c.commit()
                shutil.copytree(tmp, self.old / "history")
            finally:
                c.close()
        self.run_migration()
        c = sqlite3.connect(self.new / "history/history.db")
        try:
            self.assertEqual(cipher.decrypt(c.execute("SELECT payload FROM messages").fetchone()[0]), b"hello")
        finally:
            c.close()
        self.run_migration()
        self.assertFalse((self.old / "vault.dat").exists())

    def test_signed_startup_with_old_profile(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), FIXTURE_ROOT=str(self.new.parent))
        env.pop("GINKGO_DATA_DIR", None)
        subprocess.run([sys.executable, "-B", "-c", r"""
from pathlib import Path
import importlib.util, os, sys
from cryptography.fernet import Fernet
from data import _history_native as engine, profile_migration as migration
from core.windows_dpapi import dpapi
base = Path(os.environ["FIXTURE_ROOT"])
old, local = base / 'Roaming/GinkgoApp', base / 'Local/GinkgoApp'
old.mkdir(parents=True)
cipher = Fernet(Fernet.generate_key())
(old / "vault.dat").write_bytes(b"DPAPI1:fixture")
(old / "secrets.dat").write_bytes(cipher.encrypt(b"[secrets]\nuuid=old-user\n"))
(old / "config.conf").write_text("[rootacc]\nusername=old-user\n[theme]\ncurrent_theme=dark")
(old / "storage.json").write_text(__import__('json').dumps({'saved_files_dir': str(base / 'downloads')}))
migration.known_folder = lambda is_local: base / ("Local" if is_local else "Roaming")
engine.BOUND_BUILD = 1
def service(op, data):
    if op == 1:
        assert data in (b"DPAPI1:fixture", b"GVA1Tfixture")
        return b"GVA1Tfixture"
    if op == 2:
        return cipher.encrypt(data)
    return cipher.decrypt(data)
engine.vault_call = service
spec = importlib.util.find_spec('data.userdata')
ud = importlib.util.module_from_spec(spec)
ud.__compiled__ = True
sys.modules['data.userdata'] = ud
spec.loader.exec_module(ud)
from core import vault
vault.ensure_available()
assert vault.history_credentials() == b""
assert (local / "vault.dat").read_bytes() == b"GVA1Tfixture"
assert vault.read_file(ud.DEVICE_FILE)[0].startswith(b"[rootacc]")
assert b"old-user" in vault.read_file(vault.SECRETS_FILE)[0]
assert not (old / "secrets.dat").exists()
assert "old-user" not in (old / "config.conf").read_text()
assert Path(ud.DOWNLOAD_DIR) == base / "downloads"
"""], cwd=ROOT, env=env, check=True, timeout=30)

    def test_roundtrip_in_isolated_process(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), GINKGO_DATA_DIR=str(self.new))
        subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
from config import reader
from data import userdata as ud, data_transfer as tx
from core import vault
reader.config.set('rootacc','username','testuser')
reader.save_config()
assert 'testuser' not in Path(ud.CONFIG_FILE).read_text()
backup = str(Path(ud.DATA_DIR, 'backup.ginkgobak'))
tx.export_data(backup, 'TestBackupPass123!')
with tx.Archive(backup, 'TestBackupPass123!') as archive:
    archive.stage()
reader.config.set('rootacc','username','other')
reader.save_config()
tx.apply_pending_import_early()
assert 'testuser' in Path(ud.DEVICE_FILE).read_text()
assert 'testuser' not in Path(ud.CONFIG_FILE).read_text()
key = Path(vault.VAULT_FILE)
key.write_bytes(b'unknown')
try:
    vault._load_or_create()
except vault.VaultUnavailable:
    assert key.read_bytes() == b'unknown'
else:
    raise AssertionError('key replaced')
"""], cwd=ROOT, env=env, check=True)
