r"""Menu klik kanan Explorer (core/explorer_menu.py): hasil link, pola _LINK_PATTERN, dan entri registry.

Tidak butuh Windows maupun PySide6:
  * `_LINK_PATTERN` diambil dari ui/chat/helpers.py lewat `ast` (mengimpor modul itu menarik Qt), jadi tes ini
    memakai pola ASLI aplikasi, bukan salinan yang bisa melenceng.
  * `winreg` diganti registry palsu di memori (yang menolak menghapus kunci yang masih punya anak, seperti Windows).
Bagian yang memanggil API Windows (clipboard, WNetGetConnection, MessageBox) TIDAK dijalankan di sini.
"""
import ast
import os
import re

import pytest

from core import explorer_menu as em
from utils import unc_paths

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_link_pattern():
    path = os.path.join(_ROOT, "src", "ui", "chat", "helpers.py")
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_LINK_PATTERN" for t in node.targets):
            return eval(compile(ast.Expression(node.value), path, "eval"), {"re": re})
    raise AssertionError("_LINK_PATTERN not found in ui/chat/helpers.py")


LINK_PATTERN = _load_link_pattern()


def _recognised(text: str) -> str:
    """Yang dilihat linkify_text dalam sebuah pesan: bagian pertama yang cocok, tanpa backtick/spasi di tepi."""
    match = LINK_PATTERN.search(f"lihat {text} ya")
    assert match, f"not recognised: {text!r}"
    return match.group(0).strip("` ")


# ----------------------------------------------------------------------
# LINK

def test_local_path_is_copied_exactly_as_is_even_with_spaces_or_inside_a_share():
    for path in (r"D:\Kerja\proyek", r"C:\Users\Shiro\nama folder\sub folder", r"E:\Data Share\x", "E:\\"):
        text, warnings = em.build_link(path)
        assert text == path and not warnings


def test_local_result_still_triggers_the_chat_paste_conversion():
    # hook paste (composer._convert_paste_to_unc) hanya jalan bila teks diawali "X:\"; backtick akan mematikannya
    text, _ = em.build_link(r"E:\Data Share\nama folder")
    assert unc_paths.looks_like_drive_path(text)
    unc_paths.set_shares_for_test([(r"E:\Data Share", "Data")])
    assert unc_paths.to_unc(text, "192.168.1.5") == r"`\\192.168.1.5\Data\nama folder`"


def test_unc_input_is_kept_and_wrapped():
    path = r"\\server\share\nama folder"
    text, _ = em.build_link(path)
    assert text == f"`{path}`"
    assert _recognised(text) == path


def test_drive_root_quote_quirk_is_repaired():
    # Windows memberi E:" untuk "E:\" di baris perintah
    assert em.build_link('E:"')[0] == "E:\\"
    assert em.build_link(r"E:\ ")[0] == "E:\\"


def test_unquoted_path_split_into_several_args_is_rejoined():
    seen = []
    assert em.run_cli(["C:\\nama", "folder\\sub"], clipboard=seen.append) == 0
    assert seen == [r"C:\nama folder\sub"]


def test_location_without_a_path_is_rejected():
    with pytest.raises(ValueError):
        em.build_link("::{20D04FE0-3AEA-1069-A2D8-08002B30309D}")


def test_very_long_path_without_spaces_is_unwrapped_but_still_recognised():
    path = "\\\\server\\share\\" + "\\".join(["x" * 40] * 9)           # > 300 karakter, tanpa spasi
    text, warnings = em.build_link(path)
    assert text == path and not warnings
    assert _recognised(text) == path


def test_backtick_in_unc_path_warns_and_is_not_wrapped():
    text, warnings = em.build_link("\\\\server\\share\\a`b c")
    assert text == "\\\\server\\share\\a`b c" and len(warnings) == 1


def test_very_long_path_with_spaces_warns():
    path = "\\\\server\\share\\" + "\\".join(["nama folder"] * 40)
    text, warnings = em.build_link(path)
    assert text.startswith("`") and len(warnings) == 1


def test_wrapped_links_survive_trailing_punctuation_and_line_end():
    link = r"`\\192.168.1.5\Data\nama folder\sub`"
    for message in (f"{link}.", f"({link})", f"cek {link}, ya", link):
        match = LINK_PATTERN.search(message)
        assert match and match.group(0).strip("` ") == r"\\192.168.1.5\Data\nama folder\sub"


# ----------------------------------------------------------------------
# CLI

def test_run_cli_copies_the_built_link():
    seen = []
    assert em.run_cli([r"E:\Data Share\a b"], clipboard=seen.append) == 0
    assert seen == [r"E:\Data Share\a b"]


def test_run_cli_reports_clipboard_failure(monkeypatch):
    shown = []
    monkeypatch.setattr(em, "_message_box", lambda text, error=False: shown.append((text, error)))

    def boom(_text):
        raise OSError("clipboard busy")

    assert em.run_cli([r"C:\x"], clipboard=boom) == 1
    assert shown and shown[0][1] is True and "clipboard busy" in shown[0][0]


def test_main_py_uses_the_same_cli_flag_before_qt_and_crashlog():
    with open(os.path.join(_ROOT, "src", "main.py"), encoding="utf-8") as fh:
        source = fh.read()
    hook = source.index(f'sys.argv[1] == "{em.CLI_FLAG}"')
    assert hook < source.index("from PySide6")
    assert hook < source.index("crashlog.install()")


# ----------------------------------------------------------------------
# REGISTRY (palsu di memori)

class _FakeKey:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    REG_SZ = 1

    def __init__(self):
        self.keys = {}

    def CreateKey(self, root, path):
        self.keys.setdefault(path.lower(), {})
        return _FakeKey(path)

    def OpenKey(self, root, path, *args):
        if path.lower() not in self.keys:
            raise FileNotFoundError(path)
        return _FakeKey(path)

    def SetValueEx(self, key, name, _reserved, _type, value):
        self.keys[key.path.lower()][name] = value

    def QueryValueEx(self, key, name):
        values = self.keys[key.path.lower()]
        if name not in values:
            raise FileNotFoundError(name)
        return values[name], self.REG_SZ

    def DeleteKey(self, root, path):
        low = path.lower()
        if low not in self.keys:
            raise FileNotFoundError(path)
        if any(other.startswith(low + "\\") for other in self.keys):
            raise OSError("The key has subkeys")        # Windows menolak, jadi urutan hapus harus anak dulu
        del self.keys[low]


@pytest.fixture
def reg(monkeypatch):
    fake = FakeWinreg()
    monkeypatch.setattr(em, "winreg", fake)
    monkeypatch.setattr(em.startup, "_command", lambda: r'"C:\Apps\Ginkgo\GinkgoApp.exe"')
    monkeypatch.setattr(em, "_IS_BUILD", True)
    return fake


def _command_of(reg, branch):
    return reg.keys[(em._key_path(branch) + "\\command").lower()][""]


def test_enable_writes_all_entries_with_the_right_placeholders(reg):
    assert not em.is_enabled()
    em.set_enabled(True)
    assert em.is_enabled()
    exe = r'"C:\Apps\Ginkgo\GinkgoApp.exe"'
    assert _command_of(reg, r"Directory\shell") == f'{exe} --copy-explorer-link "%1"'
    assert _command_of(reg, r"Directory\Background\shell") == f'{exe} --copy-explorer-link "%V"'
    assert _command_of(reg, r"Drive\shell") == f'{exe} --copy-explorer-link "%1"'
    assert _command_of(reg, r"*\shell") == f'{exe} --copy-explorer-link "%1"'
    folder = reg.keys[em._key_path(r"Directory\shell").lower()]
    assert folder[""] == "Copy folder link" and folder["MultiSelectModel"] == "Single"
    assert folder["Icon"] == r"C:\Apps\Ginkgo\GinkgoApp.exe,0"
    assert reg.keys[em._key_path(r"*\shell").lower()][""] == "Copy file link"
    assert "MultiSelectModel" not in reg.keys[em._key_path(r"Directory\Background\shell").lower()]


def test_disable_removes_everything_and_is_repeatable(reg):
    em.set_enabled(True)
    em.set_enabled(False)
    assert not em.is_enabled() and not any("ginkgocopylink" in key for key in reg.keys)
    em.set_enabled(False)          # tidak ada yang dihapus: tidak boleh error


def test_entry_pointing_elsewhere_counts_as_off_and_enabling_rewrites_it(reg, monkeypatch):
    em.set_enabled(True)
    monkeypatch.setattr(em.startup, "_command", lambda: r'"D:\Baru\GinkgoApp.exe"')
    assert not em.is_enabled()
    em.set_enabled(True)
    assert em.is_enabled() and "D:\\Baru" in _command_of(reg, r"Drive\shell")


def test_repair_only_touches_the_registry_when_the_user_had_enabled_it(reg, monkeypatch):
    assert em.repair() is False and not reg.keys                     # belum pernah dinyalakan
    em.set_enabled(True)
    assert em.repair() is False                                       # sudah benar
    monkeypatch.setattr(em.startup, "_command", lambda: r'"D:\Baru\GinkgoApp.exe"')
    assert em.repair() is True and em.is_enabled()                    # aplikasi dipindah
    del reg.keys[(em._key_path(r"*\shell") + "\\command").lower()]
    assert em.repair() is True and em.is_enabled()                    # satu entri hilang


def test_dev_mode_has_no_icon_value(reg, monkeypatch):
    monkeypatch.setattr(em, "_IS_BUILD", False)
    em.set_enabled(True)
    assert "Icon" not in reg.keys[em._key_path(r"Directory\shell").lower()]


def test_not_windows_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(em, "winreg", None)
    assert em.supported() is False and em.is_enabled() is False and em.repair() is False
    with pytest.raises(OSError):
        em.set_enabled(True)
