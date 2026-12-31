import atexit
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC_DIR = os.path.join(_REPO_ROOT, "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

# Isolate app data before importing config/userdata modules.
if not os.environ.get("GINKGO_DATA_DIR"):
    _TEST_DATA_DIR = tempfile.mkdtemp(prefix="ginkgo_addon_test_")
    os.environ["GINKGO_DATA_DIR"] = _TEST_DATA_DIR
    atexit.register(shutil.rmtree, _TEST_DATA_DIR, True)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from config import reader as configreader  # noqa: E402
from core import addons  # noqa: E402
from ui.chat.mixins.chat_view import ChatViewMixin  # noqa: E402
from ui.components.toggle_switch import ToggleSwitch  # noqa: E402
from ui.pages.settings import SettingUI  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class AddonCoreTests(unittest.TestCase):
    def setUp(self):
        addons.remove_addon(addons.PHOTO_VIEWER_ID)

    def tearDown(self):
        addons.remove_addon(addons.PHOTO_VIEWER_ID)

    def test_cannot_add_when_not_installed(self):
        with mock.patch.object(addons, "addon_dir_candidates", return_value=[tempfile.gettempdir()]):
            self.assertFalse(addons.is_installed(addons.PHOTO_VIEWER_ID))
            with self.assertRaises(FileNotFoundError):
                addons.add_addon(addons.PHOTO_VIEWER_ID)
            self.assertFalse(addons.is_added(addons.PHOTO_VIEWER_ID))
            self.assertFalse(addons.is_active(addons.PHOTO_VIEWER_ID))

    def test_add_toggle_remove_when_installed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_exe = os.path.join(tmpdir, "Raw Viewer.exe")
            with open(fake_exe, "wb") as f:
                f.write(b"MZ")

            with mock.patch.object(addons, "addon_dir_candidates", return_value=[tmpdir]):
                self.assertTrue(addons.is_installed(addons.PHOTO_VIEWER_ID))
                self.assertEqual(addons.executable_path(addons.PHOTO_VIEWER_ID), fake_exe)

                self.assertTrue(addons.add_addon(addons.PHOTO_VIEWER_ID))
                self.assertTrue(addons.is_added(addons.PHOTO_VIEWER_ID))
                self.assertTrue(addons.is_enabled(addons.PHOTO_VIEWER_ID))
                self.assertTrue(addons.is_active(addons.PHOTO_VIEWER_ID))

                addons.set_enabled(addons.PHOTO_VIEWER_ID, False)
                self.assertTrue(addons.is_added(addons.PHOTO_VIEWER_ID))
                self.assertFalse(addons.is_enabled(addons.PHOTO_VIEWER_ID))
                self.assertFalse(addons.is_active(addons.PHOTO_VIEWER_ID))

                addons.set_enabled(addons.PHOTO_VIEWER_ID, True)
                self.assertTrue(addons.is_active(addons.PHOTO_VIEWER_ID))

                addons.remove_addon(addons.PHOTO_VIEWER_ID)
                self.assertFalse(addons.is_added(addons.PHOTO_VIEWER_ID))
                self.assertFalse(addons.is_enabled(addons.PHOTO_VIEWER_ID))
                self.assertFalse(addons.is_active(addons.PHOTO_VIEWER_ID))

    def test_open_photo_with_addon_launches_raw_viewer(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_exe = os.path.join(tmpdir, "Raw Viewer.exe")
            photo_jpg = os.path.join(tmpdir, "sample.jpg")
            photo_cr2 = os.path.join(tmpdir, "camera.CR2")
            doc_txt = os.path.join(tmpdir, "notes.txt")
            for p in (fake_exe, photo_jpg, photo_cr2, doc_txt):
                with open(p, "wb") as f:
                    f.write(b"data")

            with mock.patch.object(addons, "addon_dir_candidates", return_value=[tmpdir]):
                # Not added yet: must not launch Raw Viewer
                with mock.patch("core.addons.subprocess.Popen") as popen:
                    self.assertFalse(addons.open_photo_with_addon(photo_jpg))
                    popen.assert_not_called()

                addons.add_addon(addons.PHOTO_VIEWER_ID)

                # Added & enabled: launches Raw Viewer for raster and RAW photos
                with mock.patch("core.addons.subprocess.Popen") as popen:
                    self.assertTrue(addons.open_photo_with_addon(photo_jpg))
                    self.assertEqual(popen.call_args[0][0], [fake_exe, os.path.abspath(photo_jpg)])

                with mock.patch("core.addons.subprocess.Popen") as popen:
                    self.assertTrue(addons.open_photo_with_addon(photo_cr2))
                    self.assertEqual(popen.call_args[0][0], [fake_exe, os.path.abspath(photo_cr2)])

                # Non-photo file: must not launch Raw Viewer
                with mock.patch("core.addons.subprocess.Popen") as popen:
                    self.assertFalse(addons.open_photo_with_addon(doc_txt))
                    popen.assert_not_called()

                # Popen OSError: falls back cleanly by returning False
                with mock.patch("core.addons.subprocess.Popen", side_effect=OSError("blocked")):
                    self.assertFalse(addons.open_photo_with_addon(photo_jpg))


class ChatViewPhotoOpenTests(unittest.TestCase):
    def setUp(self):
        addons.remove_addon(addons.PHOTO_VIEWER_ID)

    def tearDown(self):
        addons.remove_addon(addons.PHOTO_VIEWER_ID)

    def test_open_local_file_uses_raw_viewer_when_active(self):
        class _DummyChat(ChatViewMixin):
            pass

        dummy = _DummyChat()
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_exe = os.path.join(tmpdir, "Raw Viewer.exe")
            photo = os.path.join(tmpdir, "pic.png")
            doc = os.path.join(tmpdir, "readme.txt")
            for p in (fake_exe, photo, doc):
                with open(p, "wb") as f:
                    f.write(b"x")

            with mock.patch.object(addons, "addon_dir_candidates", return_value=[tmpdir]):
                addons.add_addon(addons.PHOTO_VIEWER_ID)
                with (
                    mock.patch("core.addons.subprocess.Popen") as popen,
                    mock.patch("os.startfile", create=True) as startfile,
                ):
                    dummy._open_local_file(photo)
                    popen.assert_called_once()
                    startfile.assert_not_called()

                with (
                    mock.patch("core.addons.subprocess.Popen") as popen,
                    mock.patch("os.startfile", create=True) as startfile,
                ):
                    dummy._open_local_file(doc)
                    popen.assert_not_called()
                    startfile.assert_called_once_with(doc)


class SettingsAddonUITests(unittest.TestCase):
    def setUp(self):
        addons.remove_addon(addons.PHOTO_VIEWER_ID)

    def tearDown(self):
        addons.remove_addon(addons.PHOTO_VIEWER_ID)

    def test_addon_tab_add_toggle_remove_flow(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_exe = os.path.join(tmpdir, "Raw Viewer.exe")
            with open(fake_exe, "wb") as f:
                f.write(b"MZ")

            with mock.patch.object(addons, "addon_dir_candidates", return_value=[tmpdir]):
                win = SettingUI()
                try:
                    win._select_category(SettingUI.TAB_ADDON)
                    self.assertEqual(win.box_addons._count, 0)
                    self.assertEqual(win.box_available_addons._count, 1)

                    add_btns = [
                        b for b in win.box_available_addons.findChildren(QPushButton)
                        if b.property("addon_id") == addons.PHOTO_VIEWER_ID
                    ]
                    self.assertEqual(len(add_btns), 1)
                    self.assertTrue(add_btns[0].isEnabled())
                    add_btns[0].click()

                    self.assertEqual(win.box_addons._count, 1)
                    self.assertEqual(win.box_available_addons._count, 0)
                    self.assertTrue(addons.is_active(addons.PHOTO_VIEWER_ID))

                    switches = [
                        s for s in win.box_addons.findChildren(ToggleSwitch)
                        if s.property("addon_id") == addons.PHOTO_VIEWER_ID
                    ]
                    self.assertEqual(len(switches), 1)
                    self.assertTrue(switches[0].isChecked())
                    switches[0]._apply(False)
                    self.assertFalse(addons.is_enabled(addons.PHOTO_VIEWER_ID))
                    self.assertTrue(addons.is_added(addons.PHOTO_VIEWER_ID))

                    rm_btns = [
                        b for b in win.box_addons.findChildren(QPushButton)
                        if b.property("addon_id") == addons.PHOTO_VIEWER_ID
                    ]
                    self.assertEqual(len(rm_btns), 1)
                    rm_btns[0].click()
                    self.assertEqual(win.box_addons._count, 0)
                    self.assertEqual(win.box_available_addons._count, 1)
                    self.assertFalse(addons.is_added(addons.PHOTO_VIEWER_ID))
                finally:
                    win.stop_background_jobs()
                    win.deleteLater()

    def test_addon_tab_disables_add_when_not_installed(self):
        with tempfile.TemporaryDirectory() as empty_dir:
            with mock.patch.object(addons, "addon_dir_candidates", return_value=[empty_dir]):
                win = SettingUI()
                try:
                    win._select_category(SettingUI.TAB_ADDON)
                    self.assertEqual(win.box_addons._count, 0)
                    self.assertEqual(win.box_available_addons._count, 1)

                    add_btns = [
                        b for b in win.box_available_addons.findChildren(QPushButton)
                        if b.property("addon_id") == addons.PHOTO_VIEWER_ID
                    ]
                    self.assertEqual(len(add_btns), 1)
                    self.assertFalse(add_btns[0].isEnabled())
                finally:
                    win.stop_background_jobs()
                    win.deleteLater()


class InstallerScriptTests(unittest.TestCase):
    def test_iss_bundles_optional_photo_viewer_addon(self):
        iss_path = os.path.join(_REPO_ROOT, "installer", "GinkgoApp.iss")
        with open(iss_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn('GroupDescription: "Install Raw Viewer?"', content)
        self.assertIn('Name: "rawviewer_none"', content)
        self.assertIn('Description: "No, don\'t install Raw Viewer"', content)
        self.assertIn('Name: "rawviewer_addon"', content)
        self.assertIn('Description: "Install as Add-on"', content)
        self.assertIn('Name: "rawviewer_app_addon"', content)
        self.assertIn('Description: "Install as application and Add-ons"', content)
        self.assertIn("Flags: exclusive", content)
        self.assertIn('Source: "..\\add-on\\Raw Viewer.exe"', content)
        self.assertIn('DestDir: "{app}\\add-on"', content)
        self.assertIn("Tasks: rawviewer_addon or rawviewer_app_addon", content)
        self.assertIn('Name: "{autoprograms}\\Raw Viewer"', content)
        self.assertIn("Tasks: rawviewer_app_addon", content)


if __name__ == "__main__":
    unittest.main()
