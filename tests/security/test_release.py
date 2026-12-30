import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import release_keys as keys
from core import release_public, release_trust as trust


def public(key):
    return key.public_key().public_bytes_raw()


class ReleasePolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.root = Ed25519PrivateKey.generate()
        self.release = Ed25519PrivateKey.generate()
        self.auth = keys.authorize(self.root, public(self.release), 2)
        config = patch.multiple(release_public, ROOT_HEX=public(self.root).hex(), AUTH_HEX=self.auth.hex())
        config.start()
        self.addCleanup(config.stop)

    def test_release_key_location(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(keys.private_path(), ROOT.parent / "GinkgoPrivate/release/release.pem")
            os.environ["GINKGO_RELEASE_KEY"] = str(self.dir / "test.pem")
            self.assertEqual(keys.private_path(), self.dir / "test.pem")

    def test_provision(self):
        path = self.dir / "release.pem"
        pin = keys.generate(path, b"test only")
        self.assertEqual(public(keys.read_key(path, b"test only", pin)), pin)
        self.assertEqual(path.with_suffix(".pub").read_bytes(), pin)
        for password, expected in [(b"wrong", pin), (b"test only", public(self.root))]:
            with self.assertRaises(ValueError):
                keys.read_key(path, password, expected)
        with self.assertRaises(ValueError):
            keys.generate(path, b"other")
        with self.assertRaises(ValueError):
            keys.private_path(ROOT / "key.pem")
        with patch.object(release_public, "ROOT_HEX", ""), self.assertRaises(ValueError):
            trust.policy()

    def test_root_and_release_roles(self):
        root = public(self.root)
        self.assertEqual(trust.policy()[2], public(self.release))
        with self.assertRaises(ValueError):
            keys.authorize(self.root, root, 1)
        with self.assertRaises(ValueError):
            keys.authorize(self.root, public(self.release), 0)
        for auth in (self.auth[1:], self.auth + b"x", b"\x01" + self.auth[1:],
                     keys.authorize(Ed25519PrivateKey.generate(), public(self.release), 2)):
            with self.assertRaises(ValueError):
                trust.authorized_key(root, auth)

    def test_activate_keeps_root_and_increases_generation(self):
        target = self.dir / "release_public.py"
        alternate = Ed25519PrivateKey.generate()
        with patch.object(release_public, "__file__", str(target)):
            with patch.multiple(release_public, ROOT_HEX="", AUTH_HEX=""):
                keys.activate(public(self.root), self.auth)
            saved = target.read_bytes()
            self.assertIn(self.auth.hex().encode(), saved)
            other = keys.authorize(alternate, public(self.release), 3)
            with self.assertRaises(ValueError):
                keys.activate(public(alternate), other)
            with self.assertRaises(ValueError):
                keys.activate(public(self.root), keys.authorize(self.root, public(alternate), 2))
            self.assertEqual(target.read_bytes(), saved)
            next_auth = keys.authorize(self.root, public(alternate), 3)
            keys.activate(public(self.root), next_auth)
            self.assertIn(next_auth.hex().encode(), target.read_bytes())

    def test_installer_and_rotation(self):
        path = self.dir / "setup.exe"
        path.write_bytes(b"sample installer")
        detached = Path(str(path) + ".sig")
        new = Ed25519PrivateKey.generate()
        for generation, signer, valid in [(2, self.release, True), (3, new, True),
                                          (1, new, False), (2, new, False)]:
            auth = keys.authorize(self.root, public(signer), generation)
            detached.write_bytes(auth + signer.sign(trust.installer_message(path, auth)))
            if valid:
                self.assertTrue(trust.verify_installer(path))
            else:
                with self.assertRaises(ValueError):
                    trust.verify_installer(path)
        for signer in (new, self.root):
            detached.write_bytes(self.auth + signer.sign(trust.installer_message(path, self.auth)))
            with self.assertRaises(ValueError):
                trust.verify_installer(path)
        bundle = self.auth + self.release.sign(trust.installer_message(path, self.auth))
        for blob in (bundle[:-1], bundle + b"x"):
            detached.write_bytes(blob)
            with self.assertRaises(ValueError):
                trust.verify_installer(path)
        detached.write_bytes(bundle)
        path.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            trust.verify_installer(path)
        detached.unlink()
        with self.assertRaises(FileNotFoundError):
            trust.verify_installer(path)

    def test_product_and_downgrade(self):
        trust.require_update("Ginkgo App ", "Ginkgo App Setup  ", (1, 0, 3), (1, 0, 2))
        for product, description, version in [
                ("Other", "Ginkgo App Setup", 3), ("Ginkgo App", "Other", 3),
                ("Ginkgo App", "Ginkgo App Setup", 1)]:
            with self.assertRaises(ValueError):
                trust.require_update(product, description, (1, 0, version), (1, 0, 2))

    def payload(self, version, dll):
        for name in trust.COMPONENTS:
            path = self.dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
        data = trust.manifest(self.dir, version, dll)
        (self.dir / "release.manifest").write_bytes(data)
        (self.dir / "release.sig").write_bytes(self.release.sign(data))

    def test_manifest(self):
        dll = trust.CRYPTO_NAMES[0]
        (self.dir / dll).write_bytes(b"test provider")
        self.payload("1.0.0", dll)
        trust.verify_manifest(self.dir, "1.0.0", dll)
        for name in (*trust.COMPONENTS, dll, "release.manifest", "release.sig"):
            path = self.dir / name
            before = path.read_bytes()
            path.write_bytes(before + b"x")
            with self.assertRaises(ValueError):
                trust.verify_manifest(self.dir, "1.0.0", dll)
            path.write_bytes(before)

    @unittest.skipUnless(sys.platform == "win32", "Windows installation path")
    def test_nuitka_short_path_still_checks_signature_and_location(self):
        import win32api
        from win32com.shell import shell
        from core import bound_vault

        self.dir = self.dir / "Program Files" / "Ginkgo App"
        self.dir.mkdir(parents=True)
        short = Path(win32api.GetShortPathName(str(self.dir)))
        dll = trust.CRYPTO_NAMES[0]
        (self.dir / dll).write_bytes(b"provider")
        self.payload("1.0.0", dll)
        with patch.object(shell, "SHGetFolderPath", return_value=str(self.dir.parent)), \
                patch.dict(os.environ, ProgramFiles=str(self.dir.parent)):
            self.assertTrue(trust.check_startup(short))
            exe = str(short / "GinkgoApp.exe")
            self.assertIn("stopped", bound_vault.diagnose_unavailable(exe, "stopped"))
            other = self.dir.parent / "Ginkgo App Copy"
            shutil.copytree(self.dir, other)
            with self.assertRaisesRegex(ValueError, "Unexpected release location"):
                trust.check_startup(other)
            (self.dir / "release.sig").write_bytes(bytes(64))
            with self.assertRaisesRegex(ValueError, "signature rejected"):
                trust.check_startup(short)

    @unittest.skipUnless(sys.platform == "win32", "Windows installation path")
    def test_startup_requires_complete_release(self):
        from win32com.shell import shell
        self.dir = self.dir / "Ginkgo App"
        self.dir.mkdir()
        dll = trust.CRYPTO_NAMES[0]
        (self.dir / dll).write_bytes(b"test provider")
        self.payload("1.0.0", dll)
        with patch.object(shell, "SHGetFolderPath", return_value=str(self.dir.parent)):
            self.assertTrue(trust.check_startup(self.dir))
            self.assertFalse(trust.check_startup(self.dir.parent / "Ginkgo App Dev"))
            (self.dir / "data/_history_native.pyd").write_bytes(b"Dev")
            with self.assertRaises(ValueError):
                trust.check_startup(self.dir)
            (self.dir / "release.manifest").unlink()
            with self.assertRaises(FileNotFoundError):
                trust.check_startup(self.dir)

    @unittest.skipUnless(sys.platform == "win32", "Windows native verifier")
    def test_native_manifest(self):
        from _native_build import find_compiler
        from _release_build import crypto_dll, release_defines, release_version
        compiler = find_compiler()
        if not compiler:
            self.skipTest("C++ compiler unavailable")
        dll = crypto_dll()
        shutil.copyfile(dll, self.dir / dll.name)
        self.payload(release_version(), dll.name)
        exe = self.dir / "verify.exe"
        source = ROOT / "tests/security/native_release_test.cpp"

        def compile_verifier():
            defines = release_defines()
            if compiler.name.lower() == "cl.exe":
                args = ["/EHsc", "/std:c++17", "/MT", *("/D" + d for d in defines), source,
                        "bcrypt.lib", "shell32.lib", "/link", "/OUT:" + str(exe)]
            else:
                args = ["-std=c++17", "-static", *("-D" + d for d in defines), source,
                        "-lbcrypt", "-lshell32", "-o", exe]
            subprocess.run([compiler, *args], cwd=self.dir, check=True)

        def check(code):
            self.assertEqual(subprocess.run([exe], cwd=self.dir, timeout=20).returncode, code)

        compile_verifier()
        check(0)
        for name in ("GinkgoApp.exe", "release.manifest", "release.sig", dll.name, "data/_history_native.pyd"):
            path = self.dir / name
            before = path.read_bytes()
            path.write_bytes(before + b"x")
            check(1)
            path.write_bytes(before)
        wrong = self.root.sign((self.dir / "release.manifest").read_bytes())
        (self.dir / "release.sig").write_bytes(wrong)
        check(1)
        self.payload(release_version(), dll.name)
        with patch("core.release_trust.authorized_key", return_value=public(self.release)), \
                patch.object(release_public, "ROOT_HEX", public(Ed25519PrivateKey.generate()).hex()):
            compile_verifier()
        check(1)
