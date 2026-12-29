import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
if os.name == "nt":
    from core.release_trust import publisher, require_update


@unittest.skipUnless(os.name == "nt", "Windows trust policy")
class ReleasePolicy(unittest.TestCase):
    def test_accept_update(self):
        require_update("AA", "aa", "Ginkgo App", "Ginkgo App Setup", (1, 0, 3), (1, 0, 2))
        require_update("AA", "aa", "Ginkgo App" + " " * 50, "Ginkgo App Setup" + " " * 44, (1, 0, 3), (1, 0, 2))

    def test_reject_untrusted_packages(self):
        for name, identity, product, version in [
            ("missing pin", "", "Ginkgo App", 3), ("other publisher", "bb", "Ginkgo App", 3),
            ("other product", "aa", "Other", 3), ("downgrade", "aa", "Ginkgo App", 1),
        ]:
            with self.subTest(name), self.assertRaises(ValueError):
                require_update("aa", identity, product, "Ginkgo App Setup", (1, 0, version), (1, 0, 2))

    def test_unsigned_application(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder, "GinkgoApp.exe")
            file.write_bytes(b"MZ" + bytes(200))
            with self.assertRaises(ValueError):
                publisher(file)

    def test_timestamp_url_validation(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from sign_release import valid_timestamp_url
        self.assertTrue(valid_timestamp_url("http://timestamp.acs.microsoft.com"))
        self.assertTrue(valid_timestamp_url("https://timestamp.digicert.com"))
        for bad in ("", "ftp://timestamp.acs.microsoft.com", "http://user:pass@host", "http://host /x"):
            self.assertFalse(valid_timestamp_url(bad), bad)
