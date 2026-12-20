r"""Advanced UNC link detection algorithm (utils/unc_detect.py).

Tanpa jaringan: akses berkas diganti FakeFS (direktori di memori) yang menghitung panggilannya, jadi yang diuji adalah
aturan algoritmanya: urutan kandidat terpanjang-dulu, hanya satu panggilan jaringan, kebijakan host, kutip, batas
waktu, dan integrasi dengan hook paste. Bagian Windows (FindFirstFileExW) TIDAK dijalankan di sini.
"""
import re
import time
import types

import pytest

from utils import unc_detect as ud


class FakeFS:
    """dirs: {"\\\\srv\\share\\dir\\": ["Foto", "Foto Pernikahan", ...]}; head dicocokkan tanpa beda huruf besar/kecil."""

    def __init__(self, dirs, listable=True, delay=0.0):
        self.dirs = {k.lower(): v for k, v in dirs.items()}
        self.listable = listable
        self.delay = delay
        self.list_calls = []
        self.exists_calls = []

    def list_prefix(self, head, word):
        self.list_calls.append((head, word))
        time.sleep(self.delay)
        if not self.listable:
            return None
        return [n for n in self.dirs.get(head.lower(), []) if n.lower().startswith(word.lower())]

    def exists(self, path):
        self.exists_calls.append(path)
        time.sleep(self.delay)
        head, _, name = path.rpartition("\\")
        return name.lower() in [n.lower() for n in self.dirs.get(head.lower() + "\\", [])]


SHARE = "\\\\192.168.1.5\\Data\\"
FS = {SHARE + "Projects\\": ["Foto", "Foto Pernikahan", "Laporan 2024 final", "Foto (1)", "a b c d e f g h i j k"],
      SHARE: ["Projects", "Folder Satu"],
      "\\\\pc-admin\\Share Name\\": ["Dokumen Penting"]}


@pytest.fixture(autouse=True)
def _clean():
    ud.reset_state()
    yield
    ud.reset_state()


def run(text, fs=None, **kw):
    return ud.resolve_paste(text, fs=fs or FakeFS(FS), **kw)


# ----------------------------------------------------------------------
# gerbang + host

def test_gate_is_instant_and_only_for_backslash_prefixes():
    fs = FakeFS(FS)
    for text in ("hello", "E:\\x y", "", None, "/mnt/x", "`\\\\a\\b`", "see \\\\srv\\a"):
        assert ud.looks_like_candidate(text) is False or text is None
        assert ud.resolve_paste(text, fs=fs) is None
    assert fs.list_calls == [] and fs.exists_calls == []
    assert ud.looks_like_candidate("  \t\\\\srv\\a") and ud.looks_like_candidate('"\\\\srv\\a"')


@pytest.mark.parametrize("host,expected", [
    ("192.168.1.5", True), ("10.0.0.2", True), ("172.16.5.5", True), ("127.0.0.1", True), ("169.254.1.1", True),
    ("8.8.8.8", False), ("93.184.216.34", False), ("PC-ADMIN", True), ("server_01", True),
    ("server.corp.local", False), ("example.com", False), ("134744072", False), ("0x7f000001", False),
    ("::1", False), ("fe80::1", False), ("1.2.3", False), ("", False), ("a b", False), ("pc%1", False),
])
def test_host_policy(host, expected):
    assert ud.host_allowed(host) is expected


def test_peer_hosts_are_allowed_even_if_public():
    assert ud.host_allowed("93.184.216.34") is False
    assert ud.host_allowed("93.184.216.34", extra_hosts={"93.184.216.34"}) is True


def test_disallowed_host_is_left_alone_without_touching_the_network():
    fs = FakeFS(FS)
    assert run("\\\\8.8.8.8\\Data\\Projects\\Foto", fs=fs) is None
    assert run('"\\\\example.com\\share\\a b"', fs=fs) is None
    assert fs.list_calls == [] and fs.exists_calls == []


# ----------------------------------------------------------------------
# aturan inti

def test_whole_pasted_path_with_spaces_is_wrapped():
    assert run(SHARE + "Projects\\Foto Pernikahan") == "`" + SHARE + "Projects\\Foto Pernikahan`"


def test_longest_match_wins_over_a_shorter_folder_with_the_same_first_word():
    out = run(SHARE + "Projects\\Foto Pernikahan")
    assert out.endswith("Foto Pernikahan`") and not out.endswith("Foto`")


def test_text_after_the_path_stays_outside_the_backticks():
    assert run(SHARE + "Projects\\Foto Pernikahan tolong cek ya") == "`" + SHARE + "Projects\\Foto Pernikahan` tolong cek ya"


def test_shorter_folder_is_used_when_the_longer_name_does_not_exist():
    assert run(SHARE + "Projects\\Foto Liburan kemarin") == "`" + SHARE + "Projects\\Foto` Liburan kemarin"


def test_trailing_punctuation_is_peeled_off_but_exact_names_win():
    assert run(SHARE + "Projects\\Foto Pernikahan.") == "`" + SHARE + "Projects\\Foto Pernikahan`."
    assert run(SHARE + "Projects\\Laporan 2024 final,") == "`" + SHARE + "Projects\\Laporan 2024 final`,"
    assert run(SHARE + "Projects\\Foto (1)") == "`" + SHARE + "Projects\\Foto (1)`"      # ")" milik nama: dicoba utuh dulu


def test_spaces_in_the_middle_segments_are_kept_as_is():
    assert run("\\\\pc-admin\\Share Name\\Dokumen Penting") == "`\\\\pc-admin\\Share Name\\Dokumen Penting`"


def test_case_insensitive_match_keeps_the_pasted_spelling():
    assert run(SHARE + "projects\\foto pernikahan") == "`" + SHARE + "projects\\foto pernikahan`"


def test_only_the_first_line_is_processed_and_leading_blanks_are_kept():
    assert run("  " + SHARE + "Projects\\Foto\nbaris dua \\\\x\\y") == "  `" + SHARE + "Projects\\Foto`\nbaris dua \\\\x\\y"
    assert run(SHARE + "Projects\\Foto\r\nlagi") == "`" + SHARE + "Projects\\Foto`\r\nlagi"


def test_name_with_eleven_words_is_not_detected_but_a_shorter_prefix_may_be():
    fs = FakeFS(FS)
    out = run(SHARE + "Projects\\a b c d e f g h i j k", fs=fs)
    assert out is None                                   # 11 kata > MAX_WORDS, dan "a".."a b ... j" tidak ada


def test_not_found_returns_none():
    assert run(SHARE + "Projects\\Tidak Ada Sama Sekali") is None
    assert run(SHARE + "Hilang\\Foto") is None


def test_share_root_parent_uses_exists_for_each_candidate_longest_first():
    fs = FakeFS({"\\\\pc-admin\\": ["Share Name"]})
    assert run("\\\\pc-admin\\Share Name tolong", fs=fs) == "`\\\\pc-admin\\Share Name` tolong"
    assert fs.list_calls == []
    assert fs.exists_calls == ["\\\\pc-admin\\Share Name tolong", "\\\\pc-admin\\Share Name"]


def test_unlistable_parent_falls_back_to_exists_longest_first():
    fs = FakeFS(FS, listable=False)
    assert run(SHARE + "Projects\\Foto Pernikahan ya", fs=fs) == "`" + SHARE + "Projects\\Foto Pernikahan` ya"
    assert fs.exists_calls[0].endswith("Foto Pernikahan ya") and len(fs.list_calls) == 1


def test_exactly_one_network_call_regardless_of_word_count():
    fs = FakeFS(FS)
    run(SHARE + "Projects\\Foto Pernikahan satu dua tiga empat lima enam tujuh", fs=fs)
    assert len(fs.list_calls) == 1 and fs.exists_calls == []
    assert fs.list_calls[0] == (SHARE + "Projects\\", "Foto")


def test_wildcard_characters_never_reach_the_lookup_pattern():
    fs = FakeFS(FS)
    run(SHARE + "Projects\\Foto*?x", fs=fs)
    assert fs.list_calls and fs.list_calls[0][1] == "Foto"
    assert run(SHARE + "Projects\\*", fs=fs) is None


def test_no_backslash_after_the_host_is_left_alone():
    assert run("\\\\pc-admin tolong") is None and run("\\\\pc-admin") is None


# ----------------------------------------------------------------------
# kutip: batas pasti, tanpa jaringan

def test_quoted_path_is_exact_and_needs_no_network():
    fs = FakeFS({})
    assert run('"\\\\192.168.1.5\\Data\\a b\\c d" lihat ini', fs=fs) == "`\\\\192.168.1.5\\Data\\a b\\c d` lihat ini"
    assert fs.list_calls == [] and fs.exists_calls == []


def test_quote_rule_requires_the_quote_directly_before_double_backslash():
    fs = FakeFS(FS)
    assert run('"C:\\Users\\a b"', fs=fs) is None
    assert run('x "\\\\192.168.1.5\\Data\\a"', fs=fs) is None
    assert run('"\\\\192.168.1.5\\Data\\a b', fs=fs) is None            # kutip penutup tidak ada
    assert run('"\\\\192.168.1.5"', fs=fs) is None                      # tak ada share
    assert run('"\\\\192.168.1.5\\Da|ta\\x"', fs=fs) is None            # karakter mustahil


# ----------------------------------------------------------------------
# pembungkus

def test_backtick_in_path_and_overlong_paths_are_left_alone():
    assert run('"\\\\192.168.1.5\\Data\\a`b"') is None
    long_path = '"\\\\192.168.1.5\\Data\\' + "x" * 320 + '"'
    assert run(long_path) is None


# ----------------------------------------------------------------------
# batas waktu + host mati

def test_slow_lookup_times_out_and_marks_the_host_dead():
    fs = FakeFS(FS, delay=0.5)
    t0 = time.monotonic()
    assert run(SHARE + "Projects\\Foto", fs=fs, timeout=0.05) is None
    assert time.monotonic() - t0 < 0.3
    calls = len(fs.list_calls)
    t1 = time.monotonic()
    assert run(SHARE + "Projects\\Foto", fs=fs, timeout=0.05) is None
    assert time.monotonic() - t1 < 0.01 and len(fs.list_calls) == calls     # dilewati langsung, tanpa thread baru
    time.sleep(0.6)                                                          # biarkan thread macet selesai


def test_dead_host_entry_expires(monkeypatch):
    ud._dead["192.168.1.5"] = time.monotonic() - 1
    assert run(SHARE + "Projects\\Foto") == "`" + SHARE + "Projects\\Foto`"


def test_concurrency_is_capped(monkeypatch):
    monkeypatch.setattr(ud, "MAX_ACTIVE", 0)
    fs = FakeFS(FS)
    assert run(SHARE + "Projects\\Foto", fs=fs) is None and fs.list_calls == []


def test_a_crashing_filesystem_means_paste_as_is():
    class Boom(FakeFS):
        def list_prefix(self, head, word):
            raise OSError("boom")
    assert run(SHARE + "Projects\\Foto", fs=Boom(FS)) is None


def test_without_a_filesystem_layer_it_does_nothing(monkeypatch):
    monkeypatch.setattr(ud, "default_fs", lambda: None)
    assert ud.resolve_paste(SHARE + "Projects\\Foto") is None


def test_results_always_satisfy_the_real_link_pattern():
    import ast
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "src", "ui", "chat", "helpers.py"), encoding="utf-8") as fh:
        node = next(n for n in ast.parse(fh.read()).body if isinstance(n, ast.Assign)
                    and any(getattr(t, "id", "") == "_LINK_PATTERN" for t in n.targets))
    pattern = eval(compile(ast.Expression(node.value), "helpers.py", "eval"), {"re": re})
    out = run(SHARE + "Projects\\Foto Pernikahan tolong cek ya")
    first = pattern.search(out)
    assert first.group(0).strip("`") == SHARE + "Projects\\Foto Pernikahan"


# ----------------------------------------------------------------------
# integrasi dengan hook paste

def _composer_stub(peers=None):
    from ui.chat.mixins.composer import ComposerMixin
    peer_map = peers or {}
    net = types.SimpleNamespace(get_peers=lambda: peer_map, local_ip="192.168.1.5")
    stub = types.SimpleNamespace(net=net)
    stub._peer_ips = lambda: ComposerMixin._peer_ips(stub)
    return ComposerMixin, stub


def test_composer_uses_the_detector_only_when_the_switch_is_on(monkeypatch):
    pytest.importorskip("PySide6")
    from config import reader
    mixin, stub = _composer_stub()
    seen = []
    monkeypatch.setattr(ud, "resolve_paste", lambda text, extra_hosts=(): seen.append((text, set(extra_hosts))) or "OUT")
    monkeypatch.setattr(reader, "unc_advanced_detection", False)
    assert mixin._convert_paste_to_unc(stub, "\\\\srv\\a b") is None and seen == []
    monkeypatch.setattr(reader, "unc_advanced_detection", True)
    assert mixin._convert_paste_to_unc(stub, "\\\\srv\\a b") == "OUT"
    assert mixin._convert_paste_to_unc(stub, "hello world") is None            # bukan kandidat: tidak memanggil detektor
    assert len(seen) == 1


def test_composer_passes_peer_ips_and_survives_a_broken_peer_list(monkeypatch):
    pytest.importorskip("PySide6")
    from config import reader
    mixin, stub = _composer_stub(peers={
        "1": {"ip": "93.184.216.34", "key_state": "trusted"},
        "2": {"ip": "", "key_state": "trusted"},
        "3": "bad",
        "4": {"ip": "10.0.0.99", "key_state": None},   # unverified peer ditolak
    })
    assert stub._peer_ips() == {"93.184.216.34"}
    stub.net.get_peers = lambda: (_ for _ in ()).throw(RuntimeError("net down"))
    assert stub._peer_ips() == set()
    monkeypatch.setattr(reader, "unc_advanced_detection", False)               # jalur lama tidak terganggu
    assert mixin._convert_paste_to_unc(stub, "hello") is None
