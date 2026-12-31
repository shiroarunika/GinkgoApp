"""Comprehensive tests for start:advancedsettings & start:securitymonitoring features."""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

if not os.environ.get("GINKGO_DATA_DIR"):
    _ISOLATED_DIR = tempfile.mkdtemp(prefix="ginkgo_adv_test_")
    os.environ["GINKGO_DATA_DIR"] = _ISOLATED_DIR
    atexit.register(shutil.rmtree, _ISOLATED_DIR, True)

from core import security_events, vault, vault_lock, vault_media
from data import _history_native, userdata
from networking import sanitize, shared as net_shared


class TestVaultLockArgon2id(unittest.TestCase):

    def test_lock_unlock_wrong_passphrase_and_tamper(self):
        inner = b"DPAPI1:" + os.urandom(48)
        locked = vault_lock.lock_blob(inner, "correct-horse-battery", iterations=1, lanes=2, memory_kib=8192)
        self.assertTrue(vault_lock.is_locked_blob(locked))
        self.assertNotIn(inner, locked)
        self.assertEqual(vault_lock.unlock_blob(locked, "correct-horse-battery"), inner)

        with self.assertRaises(vault_lock.WrongPassphraseError):
            vault_lock.unlock_blob(locked, "wrong-passphrase-123")

        tampered = bytearray(locked)
        tampered[-1] ^= 0xFF
        with self.assertRaises(vault_lock.WrongPassphraseError):
            vault_lock.unlock_blob(bytes(tampered), "correct-horse-battery")

    def test_enable_change_disable_on_file(self):
        with tempfile.TemporaryDirectory() as td:
            vf = os.path.join(td, "vault.dat")
            original = b"DPAPI1:" + os.urandom(64)
            with open(vf, "wb") as fh:
                fh.write(original)

            self.assertFalse(vault_lock.is_vault_locked(vf))
            vault_lock.enable_app_lock("InitialPassphrase!1", vf)
            self.assertTrue(vault_lock.is_vault_locked(vf))
            params = vault_lock.get_lock_params(vf)
            self.assertIsNotNone(params)
            self.assertEqual(params["kdf"], "Argon2id")
            self.assertEqual(vault_lock.verify_current_vault("InitialPassphrase!1", vf), original)

            vault_lock.change_passphrase("InitialPassphrase!1", "UpdatedPassphrase!2", vf)
            with self.assertRaises(vault_lock.WrongPassphraseError):
                vault_lock.verify_current_vault("InitialPassphrase!1", vf)
            self.assertEqual(vault_lock.verify_current_vault("UpdatedPassphrase!2", vf), original)

            vault_lock.disable_app_lock("UpdatedPassphrase!2", vf)
            self.assertFalse(vault_lock.is_vault_locked(vf))
            with open(vf, "rb") as fh:
                self.assertEqual(fh.read(), original)


class TestExecutableBlocking(unittest.TestCase):

    def test_extensions_and_magic_bytes(self):
        self.assertTrue(sanitize.is_executable_name("installer.exe"))
        self.assertTrue(sanitize.is_executable_name("script.ps1"))
        self.assertTrue(sanitize.is_executable_name("payload.BAT"))
        self.assertFalse(sanitize.is_executable_name("photo.png"))
        self.assertFalse(sanitize.is_executable_name("report.pdf"))

        self.assertTrue(sanitize.has_executable_magic(b"MZ\x90\x00\x03\x00"))
        self.assertTrue(sanitize.has_executable_magic(b"\x7fELF\x02\x01"))
        self.assertFalse(sanitize.has_executable_magic(b"\x89PNG\r\n\x1a\n"))

        with tempfile.TemporaryDirectory() as td:
            disguised = os.path.join(td, "innocent.jpg")
            with open(disguised, "wb") as fh:
                fh.write(b"MZ\x90\x00" + b"\x00" * 64)
            self.assertTrue(sanitize.is_executable_file(disguised))

            real_png = os.path.join(td, "real.png")
            with open(real_png, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            self.assertFalse(sanitize.is_executable_file(real_png))


class TestSubkeysAndHistoryMigration(unittest.TestCase):

    def test_full_subkey_migration_covers_all_required_files_and_history(self):
        with tempfile.TemporaryDirectory() as td:
            # Create isolated DATA_DIR tree with EVERY required file/folder
            dirs = {
                "HISTORY_DIR": os.path.join(td, "history"),
                "VOICE_DIR": os.path.join(td, "voicenotes"),
                "CLIPBOARD_DIR": os.path.join(td, "clipboard"),
                "MY_PROFILE_DIR": os.path.join(td, "profile"),
                "PEER_PHOTO_DIR": os.path.join(td, "peer_photos"),
                "DEFAULT_AVATAR_DIR": os.path.join(td, "default_avatars"),
                "TRANSFERS_DIR": os.path.join(td, "transfers"),
            }
            for d in dirs.values():
                os.makedirs(d, exist_ok=True)
            thumbs_dir = os.path.join(td, "thumbs")
            os.makedirs(thumbs_dir, exist_ok=True)

            key32 = os.urandom(32)
            import base64
            from cryptography.fernet import Fernet
            master_fernet = Fernet(base64.urlsafe_b64encode(key32))

            with (
                mock.patch.object(userdata, "DATA_DIR", td),
                mock.patch.object(userdata, "HISTORY_DIR", dirs["HISTORY_DIR"]),
                mock.patch.object(userdata, "VOICE_DIR", dirs["VOICE_DIR"]),
                mock.patch.object(userdata, "CLIPBOARD_DIR", dirs["CLIPBOARD_DIR"]),
                mock.patch.object(userdata, "MY_PROFILE_DIR", dirs["MY_PROFILE_DIR"]),
                mock.patch.object(userdata, "PEER_PHOTO_DIR", dirs["PEER_PHOTO_DIR"]),
                mock.patch.object(userdata, "DEFAULT_AVATAR_DIR", dirs["DEFAULT_AVATAR_DIR"]),
                mock.patch.object(userdata, "TRANSFERS_DIR", dirs["TRANSFERS_DIR"]),
                mock.patch.object(userdata, "PEERS_FILE", os.path.join(td, "peers.json")),
                mock.patch.object(userdata, "FIXED_GROUPS_FILE", os.path.join(td, "fixed_groups.json")),
                mock.patch.object(vault, "VAULT_FILE", os.path.join(td, "vault.dat")),
                mock.patch.object(vault, "SECRETS_FILE", os.path.join(td, "secrets.dat")),
                mock.patch.object(vault, "SUBKEYS_MARKER", os.path.join(td, ".vault_subkeys")),
                mock.patch.object(vault, "_fernet", master_fernet),
                mock.patch.object(vault, "_raw_key_32", key32),
                mock.patch.object(vault, "_subkey_fernets", {}),
            ):
                # Populate ALL files under unified master key (subkeys OFF)
                self.assertFalse(vault.subkeys_enabled())
                expected_files = {
                    (vault.SECRETS_FILE, "identity"): b"[secrets]\nprivate_key=abc\n",
                    (userdata.PEERS_FILE, "state"): b'{"peer1":{"name":"Alice"}}',
                    (userdata.FIXED_GROUPS_FILE, "state"): b'{"grp1":{"group_type":"fixed","admin_id":"me"}}',
                    (os.path.join(td, "peer_prefs.json"), "state"): b'{"peer1":{"notify":true}}',
                    (os.path.join(td, "window_state.json"), "state"): b'{"w":900,"h":650}',
                    (os.path.join(dirs["TRANSFERS_DIR"], "resume_state.json"), "state"): b'{"send:1:p":{}}',
                    (os.path.join(dirs["VOICE_DIR"], "v1.ogg"), "media"): b"OGG_VOICE_DATA",
                    (os.path.join(dirs["CLIPBOARD_DIR"], "c1.png"), "media"): b"PNG_CLIP_DATA",
                    (os.path.join(dirs["MY_PROFILE_DIR"], "me.jpg"), "media"): b"JPG_MY_PROFILE",
                    (os.path.join(dirs["PEER_PHOTO_DIR"], "p1.jpg"), "media"): b"JPG_PEER_PHOTO",
                    (os.path.join(dirs["DEFAULT_AVATAR_DIR"], "def1.png"), "media"): b"PNG_DEFAULT_AVATAR",
                    (os.path.join(thumbs_dir, "abc123.thm"), "media"): b"PNG_THUMB_BYTES",
                }
                for (path, dom), payload in expected_files.items():
                    vault.write_file(path, payload, domain=dom)

                # Populate history.db (v2 unified)
                db_path = os.path.join(dirs["HISTORY_DIR"], "history.db")
                eng = _history_native.engine_open(db_path, key32, 15, 300, 8 * 1024 * 1024, False)
                _history_native.engine_apply_ops(eng, "peer_alpha", "stem_alpha", [
                    (_history_native.OP_APPEND, 1, {"msg_id": "m1", "type": "text", "content": "secret hello", "epoch": 1700000001}),
                    (_history_native.OP_APPEND, 2, {"msg_id": "m2", "type": "text", "content": "second msg", "epoch": 1700000002}),
                ])
                _history_native.engine_close(eng)

                # Enable separate vault subkeys -> migrates everything + history.db v2 -> v3
                res = vault.migrate_subkeys(True)
                self.assertTrue(res["changed"])
                self.assertTrue(vault.subkeys_enabled())
                self.assertTrue(res["history_rekeyed"])
                self.assertTrue(os.path.isdir(res["backup_dir"]))

                # Verify schema version is now 3
                con = sqlite3.connect(db_path)
                try:
                    ver = con.execute("PRAGMA user_version").fetchone()[0]
                    self.assertEqual(ver, 3)
                finally:
                    con.close()

                # Verify EVERY single file decrypts with its isolated domain AND fails with unified/wrong domain!
                for (path, dom), payload in expected_files.items():
                    got, legacy = vault.read_file(path, allow_plaintext=False, domain=dom)
                    self.assertFalse(legacy)
                    self.assertEqual(got, payload, f"Mismatch for {path}")
                    wrong_dom = "state" if dom != "state" else "identity"
                    with self.assertRaises(vault.VaultError, msg=f"Cross-domain decrypt succeeded for {path}"):
                        vault.read_file(path, allow_plaintext=False, domain=wrong_dom)

                # Verify history.db opens & queries cleanly with use_subkeys=True
                eng2 = _history_native.engine_open(db_path, key32, 15, 300, 8 * 1024 * 1024, True)
                total, rows = _history_native.engine_get_recent(eng2, "peer_alpha", 10)
                self.assertEqual(total, 2)
                self.assertEqual([r[1]["content"] for r in rows], ["secret hello", "second msg"])
                found = _history_native.engine_find_message(eng2, "peer_alpha", "m1", False)
                self.assertIsNotNone(found)
                self.assertEqual(found["content"], "secret hello")
                _history_native.engine_close(eng2)

                # Migrate BACK to unified (v3 -> v2) and verify round-trip
                res2 = vault.migrate_subkeys(False)
                self.assertTrue(res2["changed"])
                self.assertFalse(vault.subkeys_enabled())
                for (path, dom), payload in expected_files.items():
                    got, _ = vault.read_file(path, allow_plaintext=False, domain=dom)
                    self.assertEqual(got, payload)

                eng3 = _history_native.engine_open(db_path, key32, 15, 300, 8 * 1024 * 1024, False)
                total3, rows3 = _history_native.engine_get_recent(eng3, "peer_alpha", 10)
                self.assertEqual(total3, 2)
                self.assertEqual([r[1]["content"] for r in rows3], ["secret hello", "second msg"])
                _history_native.engine_close(eng3)


class TestAdapterBindingAndEvents(unittest.TestCase):

    def test_bound_adapter_subnet_filter(self):
        fake_ifaces = [
            {"name": "Wi-Fi", "desc": "Intel Wi-Fi", "ip": "192.168.10.25", "prefix": 24},
            {"name": "Ethernet", "desc": "Realtek GbE", "ip": "10.0.5.12", "prefix": 24},
        ]
        with (
            mock.patch.object(net_shared, "list_local_ipv4_interfaces", return_value=fake_ifaces),
            mock.patch("config.reader.get_bound_adapter", return_value=("Ethernet", "10.0.5.12")),
        ):
            self.assertEqual(net_shared.get_bound_bind_ip(), "10.0.5.12")
            self.assertTrue(net_shared.ip_in_bound_subnet("10.0.5.99"))
            self.assertFalse(net_shared.ip_in_bound_subnet("192.168.10.50"))
            nets = net_shared.get_local_ipv4_networks()
            self.assertEqual(len(nets), 1)
            self.assertEqual(nets[0][0], "10.0.5.12")

    def test_security_events_ring_and_redaction(self):
        security_events.clear()
        home = os.path.expanduser("~")
        ev = security_events.emit("VAULT", "test_evt", f"Checked {home}\\vault.dat from 192.168.42.19")
        self.assertNotIn("192.168.42.19", ev.detail)
        self.assertNotIn(home, ev.detail)
        snap = security_events.snapshot(limit=10)
        self.assertEqual(len(snap), 1)
        self.assertEqual(snap[0].action, "test_evt")

    def test_bound_vault_probe_tpm_parses_tpm2_ok(self):
        from core.bound_vault import BoundVault
        bv = object.__new__(BoundVault)
        bv._call = lambda op, payload: b"TPM2_OK" if op == 8 else b""
        ok, detail = bv.probe_tpm()
        self.assertTrue(ok)
        self.assertEqual(detail, "TPM2_OK")

        bv._call = lambda op, payload: None
        ok2, detail2 = bv.probe_tpm()
        self.assertFalse(ok2)
        self.assertEqual(detail2, "TPM_PROBE_FAILED")

    def test_startup_unlock_dialog_does_not_prematurely_import_config_reader(self):
        import subprocess
        with tempfile.TemporaryDirectory() as profile:
            env = dict(os.environ, PYTHONPATH=str(SRC), GINKGO_DATA_DIR=profile, QT_QPA_PLATFORM="offscreen")
            code = """
import sys
from core import vault, vault_lock
vault.ensure_available()
vault.write_file(vault.SECRETS_FILE, b"[secrets]\\ntest_k=hello\\n", domain="identity")
vault_lock.enable_app_lock("MyStartupPassphrase!9", vault.VAULT_FILE)
"""
            subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=env, check=True, timeout=30)

            unlock_code = """
import sys
from core import vault, vault_lock
assert vault_lock.is_vault_locked(vault.VAULT_FILE)
from PySide6.QtWidgets import QApplication
from ui.components.lock_dialog import AppLockDialog
assert "config.reader" not in sys.modules, "lock_dialog imported config.reader prematurely!"
assert "appearance.theme" not in sys.modules, "lock_dialog imported appearance.theme prematurely!"
app = QApplication.instance() or QApplication([])
dlg = AppLockDialog(reason="Unlock Ginkgo App", allow_cancel=True)
dlg._input.setText("MyStartupPassphrase!9")
dlg._on_unlock()
assert dlg.unlocked_blob is not None
vault.provide_unlocked_vault(dlg.unlocked_blob, rewrap_passphrase=dlg.passphrase)
vault.ensure_available()
from config import reader as configreader
assert configreader._get_secret("test_k") == "hello"
app2 = QApplication.instance() or QApplication([])
assert app2 is app
"""
            subprocess.run([sys.executable, "-B", "-c", unlock_code], cwd=ROOT, env=env, check=True, timeout=30)


class TestSecretWindowsSmoke(unittest.TestCase):

    def test_windows_instantiate_and_follow_constraints(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from ui.pages.advanced_settings import AdvancedSettingsWindow
        from ui.pages.security_monitoring import (
            STATUS_FAIL, STATUS_NA, STATUS_PASS, STATUS_UNKNOWN, STATUS_WARN,
            SecurityMonitoringWindow, collect_security_snapshot,
        )

        app = QApplication.instance() or QApplication([])
        adv = AdvancedSettingsWindow()
        # 1. Sidebar MUST have 4 text-only buttons with NO icons
        self.assertEqual(len(adv._nav_buttons), 4)
        for btn in adv._nav_buttons:
            self.assertTrue(btn.icon().isNull())
        # 2. "Disable RAM encryption" MUST NOT exist
        self.assertFalse(hasattr(adv, "sw_disable_ram_enc"))
        adv.close()

        mon = SecurityMonitoringWindow()
        self.assertEqual(mon.btn_run_check.text(), "Run Security Check")
        self.assertEqual(mon.btn_view_event.text(), "View Event")
        valid_statuses = {STATUS_PASS, STATUS_WARN, STATUS_FAIL, STATUS_UNKNOWN, STATUS_NA}
        sections = collect_security_snapshot(active_audit=True)
        self.assertGreaterEqual(len(sections), 4)
        for sec in sections:
            for item in sec["items"]:
                self.assertIn(item["status"], valid_statuses)
        mon.close()
        app.processEvents()

    def test_peer_search_secret_triggers(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QLineEdit, QWidget
        from ui.chat.mixins.incognito import IncognitoMixin

        app = QApplication.instance() or QApplication([])
        opened = []

        class _FakeMain(QWidget):
            def open_advanced_settings(self):
                opened.append("advanced")

            def open_security_monitoring(self):
                opened.append("monitoring")

        class _FakeChat(IncognitoMixin, QWidget):
            def __init__(self, parent):
                super().__init__(parent)
                self.peer_search = QLineEdit(self)

            def _refresh_peer_list(self, immediate=False):
                pass

        main = _FakeMain()
        chat = _FakeChat(main)
        chat.peer_search.setText("start:advancedsettings")
        chat._on_peer_search_changed(chat.peer_search.text())
        app.processEvents()
        self.assertEqual(chat.peer_search.text(), "")
        self.assertEqual(opened, ["advanced"])

        chat.peer_search.setText("start:securitymonitoring")
        chat._on_peer_search_changed(chat.peer_search.text())
        app.processEvents()
        self.assertEqual(chat.peer_search.text(), "")
        self.assertEqual(opened, ["advanced", "monitoring"])

    def test_lock_dialogs_with_theme_loaded_and_wrong_passphrase_warning(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        import appearance.theme  # noqa: F401
        import appearance.fonts  # noqa: F401
        from ui.components.lock_dialog import AppLockDialog, SetupAppLockDialog

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            vf = os.path.join(td, "vault.dat")
            with open(vf, "wb") as fh:
                fh.write(b"DPAPI1:" + os.urandom(48))
            vault_lock.enable_app_lock("RealPassphrase!77", vf)

            # Patch userdata.DATA_DIR so verify_current_vault() reads our temp vault.dat
            with mock.patch.object(userdata, "DATA_DIR", td):
                # 1. AppLockDialog with appearance ALREADY loaded (must NOT stack-overflow!)
                dlg = AppLockDialog(reason="Unlock Ginkgo App", allow_cancel=True)
                self.assertFalse(dlg._btn_cancel.autoDefault())
                self.assertFalse(dlg._btn_cancel.isDefault())
                self.assertFalse(dlg._btn_ok.autoDefault())
                self.assertFalse(dlg._btn_ok.isDefault())

                dlg._input.setText("WrongPassword!00")
                dlg._on_unlock()
                self.assertIsNone(dlg.unlocked_blob)
                self.assertFalse(dlg._err.isHidden())
                self.assertIn("Incorrect passphrase", dlg._err.text())

                dlg._input.setText("RealPassphrase!77")
                dlg._on_unlock()
                self.assertIsNotNone(dlg.unlocked_blob)
                dlg.close()

                # 2. SetupAppLockDialog ('disable' & 'change') with appearance ALREADY loaded
                for mode in ("disable", "change", "enable", "confirm"):
                    sdlg = SetupAppLockDialog(mode)
                    if mode in ("disable", "change", "confirm"):
                        sdlg._old_edit.setText("WrongCurrent!00")
                        if mode == "change":
                            sdlg._new_edit.setText("NewValidPass!99")
                            sdlg._confirm_edit.setText("NewValidPass!99")
                        sdlg._on_submit()
                        self.assertFalse(sdlg._err.isHidden())
                        self.assertIn("incorrect", sdlg._err.text().lower())
                    sdlg.close()
        app.processEvents()

    def test_adapter_bind_reset_ui_and_monitoring_real_schema(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from ui.pages.advanced_settings import AdvancedSettingsWindow
        from ui.pages.security_monitoring import STATUS_PASS, collect_security_snapshot

        app = QApplication.instance() or QApplication([])
        real_schema_ifaces = [
            {
                "ip": "192.168.100.25",
                "mask": "255.255.255.0",
                "iface": "Wi-Fi",
                "desc": "Intel(R) Wi-Fi 6",
                "is_lan": True,
                "is_virtual": False,
                "is_static": False,
            },
            {
                "ip": "10.10.0.5",
                "mask": "255.255.255.0",
                "iface": "Ethernet",
                "desc": "Realtek PCIe GbE",
                "is_lan": True,
                "is_virtual": False,
                "is_static": True,
            },
        ]
        rebound = []
        with (
            mock.patch("ui.pages.advanced_settings.list_local_ipv4_interfaces", return_value=real_schema_ifaces),
            mock.patch.object(net_shared, "list_local_ipv4_interfaces", return_value=real_schema_ifaces),
        ):
            adv = AdvancedSettingsWindow(on_adapter_bound=lambda: rebound.append("rebind"))
            # Pick Ethernet card (index 2 after Auto and Wi-Fi)
            eth = [it for it in adv._adapters_list if it["name"] == "Ethernet"][0]
            adv._on_pick_adapter(eth)
            adv._on_bind_selected_adapter()
            self.assertEqual(rebound, ["rebind"])
            self.assertIn("Ethernet", adv._ad_detail_labels["active_bind"].text())
            self.assertIn("online", adv._ad_detail_labels["active_bind"].text())

            # Security monitoring must render PASS with no KeyError on real schema
            sections = collect_security_snapshot(active_audit=False)
            ad_item = [it for sec in sections for it in sec["items"] if it["id"] == "adapter_bind"][0]
            self.assertEqual(ad_item["status"], STATUS_PASS)
            self.assertIn("Ethernet", ad_item["detail"])
            self.assertIn("10.10.0.5/24", ad_item["detail"])

            # Reset back to Auto
            adv._on_reset_adapter()
            self.assertEqual(len(rebound), 2)
            self.assertIn("Auto", adv._ad_detail_labels["active_bind"].text())
            adv.close()
        app.processEvents()


if __name__ == "__main__":
    unittest.main()
