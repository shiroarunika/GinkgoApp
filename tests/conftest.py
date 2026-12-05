"""Konfigurasi bersama untuk semua tes.

PENTING: GINKGO_DATA_DIR harus di-set SEBELUM modul proyek diimpor, supaya tes tidak menyentuh
data asli (%APPDATA%\\GinkgoApp: peers.json, kunci identitas, riwayat chat). Karena itu blok ini
berada paling atas dan conftest.py selalu dimuat lebih dulu daripada file tes.
"""
import atexit
import os
import shutil
import sys
import tempfile

_DATA_DIR = tempfile.mkdtemp(prefix="ginkgo-tests-")
os.environ["GINKGO_DATA_DIR"] = _DATA_DIR
atexit.register(shutil.rmtree, _DATA_DIR, ignore_errors=True)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _path in (os.path.join(_ROOT, "src"), os.path.dirname(os.path.abspath(__file__))):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import pytest  # noqa: E402

from helpers import FakeRegistry, Party  # noqa: E402


@pytest.fixture
def make_party():
    """Pabrik identitas palsu: make_party("A-id") -> Party (kunci Ed25519 + X25519 sendiri)."""
    return Party


@pytest.fixture
def fake_registry():
    return FakeRegistry()


@pytest.fixture
def pair():
    """Dua pihak, A (10.0.0.1) dan B (10.0.0.2), saling mengenal. Return (a, b, channel_a, channel_b)."""
    from networking.cipher import SecureChannel
    a, b = Party("A-id"), Party("B-id")
    reg_a, reg_b = FakeRegistry(), FakeRegistry()
    reg_a.add(b, "10.0.0.2")
    reg_b.add(a, "10.0.0.1")
    return a, b, SecureChannel(a.id, reg_a), SecureChannel(b.id, reg_b)
