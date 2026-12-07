r"""Entri menu utama Windows 11 (core/explorer_menu_win11.py + native/explorer_cmd).

Tanpa Windows: registry, PowerShell, dan sistem berkas diganti tiruan. Yang TIDAK dijalankan di sini: pemuatan
DLL oleh Explorer, Add-AppxPackage sungguhan, dan menu yang tampil. Tes juga menjaga agar DLL (C++) dan Python
tetap sinkron (CLSID, kunci registry, flag CLI, nama nilai).
"""
import os
import re
import struct
import xml.etree.ElementTree as ET
import zlib

import pytest

from core import explorer_menu as em
from core import explorer_menu_win11 as w11
from test_explorer_menu import FakeWinreg

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CPP = os.path.join(_ROOT, "native", "explorer_cmd", "GinkgoExplorerCmd.cpp")
_EXE = r"C:\Apps\Ginkgo\GinkgoApp.exe"
STAMP = f"{_EXE}|{w11.PACKAGE_REVISION}"


def _cpp() -> str:
    with open(_CPP, encoding="utf-8") as fh:
        return fh.read()


class Win11Winreg(FakeWinreg):
    HKEY_LOCAL_MACHINE = "HKLM"


@pytest.fixture
def env(monkeypatch, tmp_path):
    reg = Win11Winreg()
    calls = []
    monkeypatch.setattr(w11, "winreg", reg)
    monkeypatch.setattr(w11, "_IS_BUILD", True)
    monkeypatch.setattr(w11.startup, "_command", lambda: f'"{_EXE}"')
    monkeypatch.setattr(w11, "_windows_build", lambda: 22631)
    real_isfile = os.path.isfile
    monkeypatch.setattr(w11.os.path, "isfile",
                        lambda p: str(p).lower().endswith("ginkgoexplorercmd.dll") or real_isfile(p))
    monkeypatch.setattr(w11, "_package_dir", lambda: str(tmp_path / "pkg"))
    monkeypatch.setattr(w11, "_run_powershell", lambda script: (calls.append(script) or (0, "")))
    reg.CreateKey("HKLM", w11._DEV_KEY)
    reg.SetValueEx(_Key(w11._DEV_KEY), "AllowDevelopmentWithoutDevLicense", 0, 4, 1)
    return reg, calls


class _Key:
    def __init__(self, path):
        self.path = path


# ----------------------------------------------------------------------
# sinkron dengan DLL

def test_clsid_matches_the_cpp_source():
    m = re.search(r"CLSID_GinkgoCopyLink\s*=\s*\{(0x[0-9A-Fa-f]+),\s*(0x[0-9A-Fa-f]+),\s*(0x[0-9A-Fa-f]+),\s*\{([^}]*)\}\}", _cpp())
    assert m, "CLSID_GinkgoCopyLink not found"
    d1, d2, d3 = (int(m.group(i), 16) for i in (1, 2, 3))
    tail = [int(x, 16) for x in m.group(4).split(",")]
    guid = f"{d1:08X}-{d2:04X}-{d3:04X}-{tail[0]:02X}{tail[1]:02X}-" + "".join(f"{b:02X}" for b in tail[2:])
    assert guid == w11.VERB_CLSID.upper()


def test_cpp_uses_the_same_registry_key_flag_and_value_names():
    cpp = _cpp()
    assert w11._REG_KEY.replace("\\", "\\\\") in cpp
    assert em.CLI_FLAG in cpp
    for name in ("Command", "Icon"):
        assert f'L"{name}"' in cpp


# ----------------------------------------------------------------------
# manifest + logo

def test_manifest_is_valid_xml_with_the_three_item_types_and_one_com_class():
    root = ET.fromstring(w11.render_manifest("GinkgoApp.exe"))
    text = w11.render_manifest("GinkgoApp.exe")
    assert 'Executable="GinkgoApp.exe"' in text and 'Path="GinkgoExplorerCmd.dll"' in text
    assert text.count(w11.VERB_CLSID) == 4                         # 1 com:Class + 3 Verb
    types = re.findall(r'ItemType Type="([^"]+)"', text)
    assert sorted(types) == sorted(["Directory\\Background", "Directory", "*"])
    assert root.tag.endswith("Package")
    assert "AllowExternalContent" in text and "runFullTrust" in text


def test_logo_pngs_are_valid_and_square():
    for size in (44, 50, 150):
        data = w11._solid_png(size)
        assert data.startswith(b"\x89PNG\r\n\x1a\n")
        pos, chunks = 8, {}
        while pos < len(data):
            length, tag = struct.unpack(">I4s", data[pos:pos + 8])
            body = data[pos + 8:pos + 8 + length]
            crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
            assert crc == zlib.crc32(tag + body) & 0xFFFFFFFF
            chunks[tag] = body
            pos += 12 + length
        assert struct.unpack(">II", chunks[b"IHDR"][:8]) == (size, size)
        assert len(zlib.decompress(chunks[b"IDAT"])) == size * (1 + 3 * size)


# ----------------------------------------------------------------------
# register / unregister / repair

def test_unsupported_outside_a_windows_11_build(monkeypatch):
    assert w11.supported() is False and w11.register() == (False, "")      # Linux: tidak ada winreg
    monkeypatch.setattr(w11, "_IS_BUILD", False)
    assert w11.supported() is False                                          # mode dev: tidak ada exe


def test_without_developer_mode_it_only_returns_the_hint(env):
    reg, calls = env
    reg.keys[w11._DEV_KEY.lower()]["AllowDevelopmentWithoutDevLicense"] = 0
    assert w11.register() == (False, w11.DEV_MODE_NOTE)
    assert calls == [] and not any("ginkgoapp" in k for k in reg.keys)


def test_register_writes_values_manifest_and_runs_add_appx_package(env, tmp_path):
    reg, calls = env
    ok, note = w11.register()
    assert ok and note == w11.RESTART_NOTE
    key = reg.keys[w11._REG_KEY.lower()]
    assert key["Command"] == f'"{_EXE}"' and key["Icon"] == _EXE + ",0"
    assert key["Registered"] == STAMP and key["Attempted"] == STAMP
    assert os.path.isfile(tmp_path / "pkg" / "AppxManifest.xml")
    assert os.path.isfile(tmp_path / "pkg" / "Assets" / "Square150x150Logo.png")
    script = calls[0]
    assert "Remove-AppxPackage" in script and "Add-AppxPackage -Register" in script
    assert "-ExternalLocation 'C:\\Apps\\Ginkgo'" in script.replace("/", "\\")


def test_signed_msix_path_needs_no_developer_mode_and_no_loose_manifest(env, monkeypatch, tmp_path):
    reg, calls = env
    reg.keys[w11._DEV_KEY.lower()]["AllowDevelopmentWithoutDevLicense"] = 0
    msix = r"C:\Apps\Ginkgo\GinkgoExplorerMenu.msix"
    monkeypatch.setattr(w11, "_msix_path", lambda: msix)
    ok, note = w11.register()
    assert ok and note == w11.RESTART_NOTE and len(calls) == 1
    assert f"Add-AppxPackage -Path '{msix}' -ExternalLocation 'C:\\Apps\\Ginkgo'" in calls[0]
    assert "Remove-AppxPackage" in calls[0] and "-Register" not in calls[0]
    assert not (tmp_path / "pkg").exists()                              # manifest lepas tidak ditulis
    assert reg.keys[w11._REG_KEY.lower()]["Registered"] == STAMP


def test_signed_msix_rejected_without_developer_mode_returns_the_trust_note(env, monkeypatch):
    reg, calls = env
    reg.keys[w11._DEV_KEY.lower()]["AllowDevelopmentWithoutDevLicense"] = 0
    monkeypatch.setattr(w11, "_msix_path", lambda: r"C:\Apps\Ginkgo\GinkgoExplorerMenu.msix")
    monkeypatch.setattr(w11, "_run_powershell", lambda script: (calls.append(script) or (1, "0x800B010A root not trusted")))
    ok, note = w11.register()
    assert not ok and note.startswith(w11.TRUST_NOTE) and "0x800B010A" in note
    assert len(calls) == 1 and "Registered" not in reg.keys[w11._REG_KEY.lower()]


def test_signed_msix_failure_falls_back_to_the_loose_manifest_in_developer_mode(env, monkeypatch):
    reg, calls = env
    monkeypatch.setattr(w11, "_msix_path", lambda: r"C:\Apps\Ginkgo\GinkgoExplorerMenu.msix")
    results = iter([(1, "untrusted"), (0, "")])
    monkeypatch.setattr(w11, "_run_powershell", lambda script: (calls.append(script) or next(results)))
    ok, _ = w11.register()
    assert ok and len(calls) == 2
    assert "-Path" in calls[0] and "-Register" in calls[1]


def test_no_msix_and_no_developer_mode_gives_the_hint_that_mentions_both_options(env):
    reg, calls = env
    reg.keys[w11._DEV_KEY.lower()]["AllowDevelopmentWithoutDevLicense"] = 0
    ok, note = w11.register()
    assert not ok and note == w11.DEV_MODE_NOTE and "administrator" in note and "Developer Mode" in note and calls == []


def test_manifest_publisher_is_the_constant_the_build_script_signs_with(tmp_path):
    manifest = w11.write_package_files(str(tmp_path / "stage"), "GinkgoApp.exe")
    root = ET.parse(manifest).getroot()
    identity = next(el for el in root.iter() if el.tag.endswith("Identity"))
    assert identity.get("Publisher") == w11.PUBLISHER == "CN=GinkgoApp"
    assert identity.get("Name") == w11.PACKAGE_NAME
    assert (tmp_path / "stage" / "Assets" / "StoreLogo.png").is_file()


def test_powershell_quoting_survives_an_apostrophe_in_the_path():
    assert w11._ps_quote("C:\\Users\\O'Neil\\x") == "'C:\\Users\\O''Neil\\x'"


def test_register_failure_reports_the_tail_and_does_not_mark_success(env, monkeypatch):
    reg, _ = env
    monkeypatch.setattr(w11, "_run_powershell", lambda script: (1, "line1\nDeployment failed with HRESULT: 0x80073CFF"))
    ok, note = w11.register()
    assert not ok and "0x80073CFF" in note
    assert "Registered" not in reg.keys[w11._REG_KEY.lower()]


def test_unregister_removes_package_values_and_files(env, tmp_path):
    reg, calls = env
    w11.register()
    calls.clear()
    w11.unregister()
    assert calls and "Remove-AppxPackage" in calls[0]
    assert w11._REG_KEY.lower() not in reg.keys and not (tmp_path / "pkg").exists()


def test_unregister_is_a_silent_no_op_when_never_registered(env):
    _, calls = env
    w11.unregister()
    assert calls == []


def test_repair_reregisters_once_after_the_app_moved(env, monkeypatch):
    reg, calls = env
    w11.register()
    assert w11.repair() is False                                             # lokasi sama
    moved = r"D:\Baru\GinkgoApp.exe"
    monkeypatch.setattr(w11.startup, "_command", lambda: f'"{moved}"')
    assert w11.repair() is True and reg.keys[w11._REG_KEY.lower()]["Registered"] == f"{moved}|{w11.PACKAGE_REVISION}"
    n = len(calls)
    assert w11.repair() is False and len(calls) == n                         # sudah sesuai


def test_repair_reregisters_when_the_package_revision_changes(env, monkeypatch):
    reg, calls = env
    w11.register()
    assert w11.repair() is False
    monkeypatch.setattr(w11, "PACKAGE_REVISION", w11.PACKAGE_REVISION + 1)
    assert w11.repair() is True
    assert reg.keys[w11._REG_KEY.lower()]["Registered"] == f"{_EXE}|{w11.PACKAGE_REVISION}"


def test_repair_does_not_retry_every_start_after_a_failure(env, monkeypatch):
    reg, calls = env
    w11.register()
    moved = r"D:\Baru\GinkgoApp.exe"
    monkeypatch.setattr(w11.startup, "_command", lambda: f'"{moved}"')
    monkeypatch.setattr(w11, "_run_powershell", lambda script: (calls.append(script) or (1, "boom")))
    assert w11.repair() is False
    n = len(calls)
    assert w11.repair() is False and len(calls) == n                         # Attempted == lokasi sekarang


# ----------------------------------------------------------------------
# integrasi dengan explorer_menu.set_enabled / repair

class _ModernStub:
    def __init__(self, note="", boom=False):
        self.note, self.boom, self.log = note, boom, []

    def register(self):
        self.log.append("register")
        if self.boom:
            raise RuntimeError("kaboom")
        return True, self.note

    def unregister(self):
        self.log.append("unregister")

    def repair(self):
        self.log.append("repair")
        return False


@pytest.fixture
def classic(monkeypatch):
    fake = FakeWinreg()
    monkeypatch.setattr(em, "winreg", fake)
    monkeypatch.setattr(em.startup, "_command", lambda: f'"{_EXE}"')
    return fake


def test_set_enabled_returns_the_modern_note_and_keeps_the_classic_entries(classic, monkeypatch):
    stub = _ModernStub(note="restart explorer")
    monkeypatch.setattr(em, "_modern", lambda: stub)
    assert em.set_enabled(True) == "restart explorer"
    assert em.is_enabled() and stub.log == ["register"]
    assert em.set_enabled(False) == "" and not em.is_enabled() and stub.log == ["register", "unregister"]


def test_a_failing_modern_part_never_breaks_the_classic_entries(classic, monkeypatch):
    monkeypatch.setattr(em, "_modern", lambda: _ModernStub(boom=True))
    note = em.set_enabled(True)
    assert em.is_enabled() and "kaboom" in note


def test_repair_also_asks_the_modern_module(classic, monkeypatch):
    stub = _ModernStub()
    monkeypatch.setattr(em, "_modern", lambda: stub)
    assert em.repair() is False and stub.log == ["repair"]                   # klasik belum pernah dinyalakan
