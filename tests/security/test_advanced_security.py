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

    def test_incognito_shortcut_and_selection_trigger(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QStackedWidget, QWidget
        from ui.chat.mixins.incognito import IncognitoMixin
        from ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        refreshes = []

        class _FakeChat(IncognitoMixin, QWidget):
            def __init__(self, parent=None):
                super().__init__(parent)
                self.peer_search = QLineEdit(self)
                self.peer_search.textChanged.connect(self._on_peer_search_changed)
                self.incognito_select_bar = QWidget(self)
                self.incognito_select_bar.hide()
                self.lbl_incog_select = QLabel(self)
                self.btn_incog_start = QPushButton(self)
                self._incognito_select_mode = False
                self._incognito_selected_peer = None
                self._incognito_session = None
                self.net = None

            def _refresh_peer_list(self, immediate=False):
                refreshes.append(immediate)

        chat = _FakeChat()
        chat.peer_search.setText("alice")
        refreshes.clear()

        chat.open_incognito_selection()
        self.assertTrue(chat._incognito_select_mode)
        self.assertEqual(chat.peer_search.text(), "")
        self.assertFalse(chat.incognito_select_bar.isHidden())
        self.assertEqual(refreshes, [True])

        chat._cancel_incognito_selection()
        self.assertFalse(chat._incognito_select_mode)
        self.assertTrue(chat.incognito_select_bar.isHidden())

        # Verify MainWindow.open_incognito_selection switches back to chat_app
        selected_pages = []
        fake_win = mock.MagicMock(spec=MainWindow)
        fake_win._setup_mode = False
        fake_win._locked_on_session = False
        fake_win.chat_app = chat
        fake_win.stack = QStackedWidget()
        other_page = QWidget()
        fake_win.stack.addWidget(chat)
        fake_win.stack.addWidget(other_page)
        fake_win.stack.setCurrentWidget(other_page)
        fake_win._on_select_page = lambda page: selected_pages.append(page)

        MainWindow.open_incognito_selection(fake_win)
        self.assertEqual(selected_pages, ["lan_chat"])
        self.assertTrue(chat._incognito_select_mode)
        self.assertFalse(chat.incognito_select_bar.isHidden())

        # Verify Ctrl+Shift+I is wired in MainWindow.__init__
        import inspect
        src = inspect.getsource(MainWindow.__init__)
        self.assertIn('QKeySequence("Ctrl+Shift+I")', src)
        self.assertIn("self.open_incognito_selection", src)
        app.processEvents()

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

    def test_stage_images_and_file_receiver_with_files_and_folders(self):
        import socket
        import threading
        from ui.chat.mixins.attachments import AttachmentMixin
        from networking.ft_receiver import FileReceiver
        from networking.ft_sender import _stream_send_native

        with tempfile.TemporaryDirectory() as td:
            normal_file = os.path.join(td, "doc.txt")
            with open(normal_file, "wb") as fh:
                fh.write(b"hello ginkgo file transfer!")
            folder_src = os.path.join(td, "my_folder")
            os.makedirs(folder_src)
            with open(os.path.join(folder_src, "a.txt"), "wb") as fh:
                fh.write(b"folder content A")
            exe_file = os.path.join(td, "tool.exe")
            with open(exe_file, "wb") as fh:
                fh.write(b"MZ\x90\x00" + b"\x00" * 32)

            # 1. Test AttachmentMixin._stage_images for file + folder (block_exec OFF vs ON)
            class _DummyAttach(AttachmentMixin):
                def __init__(self):
                    self.active_peer_id = "peer_1"
                    self.active_groups = {}
                    self._staged_images = {}
                    self.text_input = mock.Mock()
                def _refresh_attachment_strip(self):
                    pass

            dummy = _DummyAttach()
            with mock.patch("config.reader.get_block_executable_files", return_value=False):
                dummy._stage_images([normal_file, folder_src, exe_file])
                self.assertEqual(len(dummy._staged_images["peer_1"]), 3)

            dummy._staged_images.clear()
            with (
                mock.patch("config.reader.get_block_executable_files", return_value=True),
                mock.patch("ui.chat.mixins.attachments.QMessageBox.warning") as warn_mock,
            ):
                dummy._stage_images([normal_file, folder_src, exe_file])
                self.assertEqual(len(dummy._staged_images["peer_1"]), 2)
                self.assertNotIn(os.path.abspath(exe_file), dummy._staged_images["peer_1"])
                warn_mock.assert_called_once()

            # 2. Test FileReceiver.receive_file_locked over a real socketpair (plain framing)
            class _NoopCrypto:
                def seal(self, data: bytes) -> bytes:
                    frame = data + (b"\x00" * 16)
                    return len(frame).to_bytes(4, "big") + frame
                def open(self, data: bytes) -> bytes:
                    return data[:-16]

            crypto = _NoopCrypto()
            dest_file = os.path.join(td, "recv_doc.txt")
            received_cb = []
            progress_ev = []

            class _FakeOffers:
                def pop_matching_transfer(self, tid, ip, fsize, is_pp, sid, aid, is_folder, is_vn):
                    return {
                        "path": dest_file, "size": fsize, "is_pp": False, "auto": True,
                        "claim_unique": False, "sender_id": sid, "is_group": False,
                        "group_id": "", "ip": ip, "name": "doc.txt", "is_folder": False,
                        "count": 0, "is_voicenote": False, "image_preview": "",
                        "reply_to": None, "incognito_id": "",
                    }
                def mark_receive_active(self, _tid): pass
                def unmark_receive_active(self, _tid): pass
                def send_result(self, sid, ip, tid, ok, reason=""):
                    received_cb.append((ok, reason))

            ctx = mock.Mock()
            ctx.running = True
            ctx.callbacks.on_file_received = lambda sid, p: received_cb.append(("file", p))
            recvr = FileReceiver(ctx, mock.Mock(), _FakeOffers(), lambda **kw: progress_ev.append(kw))
            hdr_dict = {
                "id": "peer_1", "name": "doc.txt", "size": os.path.getsize(normal_file),
                "is_pp": False, "transfer_id": "tid_1",
            }
            recvr._decrypt_header = lambda conn, ip: (crypto, "peer_1", hdr_dict)

            s_send, s_recv = socket.socketpair()
            try:
                t = threading.Thread(target=recvr.receive_file_locked, args=(s_recv, ("127.0.0.1", 12345)))
                t.start()
                _stream_send_native(s_send, normal_file, crypto, os.path.getsize(normal_file))
                s_send.close()
                t.join(timeout=5.0)
            finally:
                try:
                    s_send.close()
                except OSError:
                    pass
                try:
                    s_recv.close()
                except OSError:
                    pass

            self.assertTrue(os.path.isfile(dest_file))
            with open(dest_file, "rb") as fh:
                self.assertEqual(fh.read(), b"hello ginkgo file transfer!")
            self.assertIn((True, ""), received_cb)

            # 3. Test FileReceiver.receive_folder over a real socketpair
            dest_folder = os.path.join(td, "recv_folder")
            s_send2, s_recv2 = socket.socketpair()
            folder_res = []
            entry = {
                "path": dest_folder, "size": len(b"folder content A"), "count": 1,
                "sender_id": "peer_1", "is_group": False, "group_id": "", "incognito_id": "",
                "name": "my_folder", "auto": False, "claim_unique": False,
            }
            try:
                t2 = threading.Thread(
                    target=lambda: folder_res.append(recvr.receive_folder(s_recv2, crypto, entry, "tid_f1", ("127.0.0.1", 12345)))
                )
                t2.start()
                s_send2.sendall(crypto.seal(json.dumps({"rel": "a.txt", "size": len(b"folder content A")}).encode("utf-8")))
                s_send2.sendall(crypto.seal(b"folder content A"))
                s_send2.sendall(crypto.seal(json.dumps({"end": True}).encode("utf-8")))
                s_send2.close()
                t2.join(timeout=5.0)
            finally:
                try:
                    s_send2.close()
                except OSError:
                    pass
                try:
                    s_recv2.close()
                except OSError:
                    pass

            self.assertEqual(folder_res[0][0], "done")
            with open(os.path.join(dest_folder, "a.txt"), "rb") as fh:
                self.assertEqual(fh.read(), b"folder content A")

    def test_deferred_message_deletion_lifecycle_export_rekey_and_ui(self):
        import base64
        import time as _time
        from cryptography.fernet import Fernet
        from config import reader as configreader
        from data.history_store import HistoryStore
        from ui.chat.history import HistoryManager
        from PySide6.QtWidgets import QApplication
        from ui.pages.advanced_settings import AdvancedSettingsWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            hist_dir = os.path.join(td, "history")
            voice_dir = os.path.join(td, "voicenotes")
            os.makedirs(hist_dir, exist_ok=True)
            os.makedirs(voice_dir, exist_ok=True)
            key32 = os.urandom(32)
            fk = Fernet(base64.urlsafe_b64encode(key32))

            with (
                mock.patch.object(userdata, "DATA_DIR", td),
                mock.patch.object(userdata, "HISTORY_DIR", hist_dir),
                mock.patch.object(userdata, "VOICE_DIR", voice_dir),
                mock.patch.object(vault, "_fernet", fk),
                mock.patch.object(vault, "_raw_key_32", key32),
                mock.patch.object(vault, "_subkey_fernets", {}),
                mock.patch.object(vault, "SUBKEYS_MARKER", os.path.join(td, ".vault_subkeys")),
            ):
                # 1. Default retention = 0 days -> immediate permanent delete
                configreader.set_clear_inactive_chat(False)
                configreader.set_deleted_msg_retention_days(0)
                mgr = HistoryManager(base_dir=hist_dir)
                m_imm = {"msg_id": "m_imm", "type": "text", "content": "gone now", "epoch": 1700000001.0}
                mgr.append("peer_def", m_imm)
                mgr.flush()
                self.assertTrue(mgr.remove("peer_def", m_imm))
                mgr.flush()
                self.assertEqual(mgr.deferred_deleted_stats()["count"], 0)
                self.assertEqual(mgr.messages("peer_def"), [])

                # 2. Retention = 7 days -> deferred delete hidden from UI, preserved in export tagged as deleted
                configreader.set_deleted_msg_retention_days(7)
                vn_path = os.path.join(voice_dir, "vn_defer.wav")
                with open(vn_path, "wb") as fh:
                    fh.write(b"fake_voice_blob")
                m_keep = {"msg_id": "m_keep", "type": "text", "content": "still visible", "epoch": 1700000010.0}
                m_del = {"msg_id": "m_del", "type": "voice", "content": vn_path, "epoch": 1700000020.0}
                mgr.append("peer_def", m_keep)
                mgr.append("peer_def", m_del)
                mgr.flush()
                self.assertTrue(mgr.remove("peer_def", m_del))
                mgr.flush()

                # Hidden from UI messages, search, total count
                visible = mgr.messages("peer_def")
                self.assertEqual([m["msg_id"] for m in visible], ["m_keep"])
                self.assertEqual(mgr.total_message_count("peer_def"), 1)
                self.assertEqual(mgr.deferred_deleted_stats()["count"], 1)
                # Voice artifact NOT deleted yet while deferred!
                self.assertTrue(os.path.isfile(vn_path))

                # Export includes BOTH messages, with m_del tagged deleted=True
                exported = mgr._store.export_all_chats()
                self.assertEqual(len(exported), 1)
                parsed = json.loads(exported[0][1].decode("utf-8"))["messages"]
                self.assertEqual([m["msg_id"] for m in parsed], ["m_keep", "m_del"])
                self.assertFalse(parsed[0].get("deleted", False))
                self.assertTrue(parsed[1].get("deleted"))
                self.assertGreater(parsed[1].get("deleted_at", 0), 0)
                self.assertGreater(parsed[1].get("purge_after", 0), parsed[1]["deleted_at"])

                # 3. Subkey rekey (v2 -> v3 -> v2) preserves deleted_messages cleanly
                mgr._store.close()
                db_path = os.path.join(hist_dir, "history.db")
                self.assertTrue(_history_native.engine_rekey_subkeys(db_path, key32, True))
                self.assertTrue(_history_native.engine_rekey_subkeys(db_path, key32, False))
                self.assertEqual(mgr.deferred_deleted_stats()["count"], 1)

                # 4. Expired auto-purge removes expired rows & cleans up deferred media artifact
                purged_exp = mgr.purge_expired_deleted(now=_time.time() + 8 * 86400.0)
                self.assertEqual(purged_exp, 1)
                self.assertEqual(mgr.deferred_deleted_stats()["count"], 0)
                self.assertFalse(os.path.isfile(vn_path))

                # 5. Re-importing exported legacy JSON with deleted=True puts it in deleted_messages, not active chat
                legacy_dir = os.path.join(td, "history_reimp")
                os.makedirs(legacy_dir, exist_ok=True)
                stem = userdata.file_stem_for_id("peer_reimp")
                with open(os.path.join(legacy_dir, f"{stem}.json"), "wb") as fh:
                    fh.write(vault.encrypt(exported[0][1]))
                st_imp = HistoryStore(legacy_dir)
                tot_imp, rows_imp = st_imp.load_recent("peer_reimp", 20)
                self.assertEqual(tot_imp, 1)
                self.assertEqual([r["msg_id"] for r in rows_imp], ["m_keep"])
                self.assertEqual(st_imp.deferred_deleted_stats()["count"], 1)
                st_imp.close()

                # 6. Manual purge_all_deleted + UI graying when Clear Inactive Chat is ON
                m_del2 = {"msg_id": "m_del2", "type": "text", "content": "defer me", "epoch": 1700000030.0}
                mgr.append("peer_def", m_del2)
                mgr.flush()
                mgr.remove("peer_def", m_del2)
                mgr.flush()
                self.assertEqual(mgr.deferred_deleted_stats()["count"], 1)

                adv = AdvancedSettingsWindow(get_history=lambda: mgr)
                vals = [int(adv.cmb_deleted_retention.itemData(i)) for i in range(adv.cmb_deleted_retention.count())]
                self.assertEqual(vals, [0, 7, 14, 30])
                self.assertTrue(adv.cmb_deleted_retention.isEnabled())
                self.assertTrue(adv.btn_purge_deferred.isEnabled())

                # Turning Clear Inactive Chat ON grays out deferred deletion dropdown
                adv.sw_clear_inactive.setChecked(True)
                adv._on_toggle_clear_inactive(True)
                self.assertFalse(adv.cmb_deleted_retention.isEnabled())

                # Manual purge removes all deferred messages
                self.assertEqual(mgr.purge_all_deleted(), 1)
                self.assertEqual(mgr.deferred_deleted_stats()["count"], 0)
                adv._refresh_deferred_deletion_ui()
                self.assertFalse(adv.btn_purge_deferred.isEnabled())
                adv.close()

                configreader.set_clear_inactive_chat(False)
                configreader.set_deleted_msg_retention_days(0)
                mgr.stop()
        app.processEvents()

    def test_force_disable_ephemeral_key_and_security_tab_rename(self):
        from PySide6.QtWidgets import QApplication, QMessageBox
        from config import reader as configreader
        from networking import cipher, shared
        from ui.pages.advanced_settings import AdvancedSettingsWindow
        from ui.pages.security_monitoring import collect_security_snapshot, STATUS_WARN

        app = QApplication.instance() or QApplication([])
        prev_disable = configreader.get_force_disable_ephemeral_key()
        prev_fs = configreader.get_forward_secrecy_enabled()
        try:
            toggled_net = []
            fake_net = type("N", (), {"set_force_disable_ephemeral_key": lambda _s, v: toggled_net.append(v)})()
            adv = AdvancedSettingsWindow(get_net=lambda: fake_net)
            self.assertEqual(adv._nav_buttons[adv.TAB_SECURITY]._label, "Security")
            self.assertTrue(hasattr(adv, "sw_disable_ephemeral"))
            with mock.patch("ui.pages.advanced_settings.QMessageBox.warning", return_value=QMessageBox.StandardButton.Yes):
                adv._on_toggle_disable_ephemeral(True)
            self.assertEqual(toggled_net, [True])
            adv._on_toggle_disable_ephemeral(False)
            self.assertEqual(toggled_net, [True, False])
            adv.close()

            configreader.set_forward_secrecy_enabled(True)
            configreader.set_force_disable_ephemeral_key(True)
            self.assertTrue(shared.force_disable_ephemeral_key())
            self.assertFalse(shared.forward_secrecy_strict())
            self.assertFalse(shared.exchange_epk_tcp("127.0.0.1"))

            ring = cipher.EphemeralKeyRing(disabled_fn=shared.force_disable_ephemeral_key)
            self.assertEqual(ring.current_public_b64(), "")
            self.assertEqual(ring.rotate(), "")
            self.assertFalse(ring.maybe_rotate())

            # Re-enabling immediately allows ephemeral key generation again
            configreader.set_force_disable_ephemeral_key(False)
            self.assertTrue(shared.forward_secrecy_strict())
            self.assertNotEqual(ring.rotate(), "")

            # Security monitoring reflects forced disable accurately
            configreader.set_force_disable_ephemeral_key(True)
            snap = collect_security_snapshot(active_audit=False)
            all_items = {it["id"]: it for sec in snap for it in sec["items"]}
            self.assertEqual(all_items["proto_crypto"]["status"], STATUS_WARN)
            self.assertIn("force-disabled", all_items["proto_crypto"]["detail"].lower())
        finally:
            configreader.set_force_disable_ephemeral_key(prev_disable)
            configreader.set_forward_secrecy_enabled(prev_fs)
        app.processEvents()


if __name__ == "__main__":
    unittest.main()
