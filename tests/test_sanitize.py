"""Pembersihan data dari jaringan (networking/sanitize.py). Semua fungsi di sini murni, jadi cepat."""
import struct

import pytest

from networking import sanitize as s


# ---------------------------------------------------------------- safe_filename
@pytest.mark.parametrize("raw, expected", [
    ("report.pdf", "report.pdf"),
    ("../../etc/passwd", "passwd"),
    ("..\\..\\Windows\\system32\\evil.dll", "evil.dll"),
    ("C:\\Users\\x\\a.txt", "a.txt"),
    ("a/b/c.txt", "c.txt"),
    ("na<me>.txt", "na_me_.txt"),
    ('a"b|c?d*e.txt', "a_b_c_d_e.txt"),
    ("file.txt:hidden_stream", "file.txt_hidden_stream"),      # NTFS alternate data stream
    ("trailing.dots...", "trailing.dots"),
    ("trailing space.txt  ", "trailing space.txt"),
    ("tab\there.txt", "tab_here.txt"),
])
def test_safe_filename_removes_dangerous_parts(raw, expected):
    assert s.safe_filename(raw) == expected


@pytest.mark.parametrize("raw", [None, 123, b"bytes.txt", [], {}, "", "   ", ".", "..", "...", "/", "\\", "../"])
def test_safe_filename_falls_back_to_default(raw):
    assert s.safe_filename(raw) == "unknown_file"
    assert s.safe_filename(raw, default="x.bin") == "x.bin"


@pytest.mark.parametrize("raw", ["CON", "con.txt", "Aux", "prn.pdf", "COM1", "lpt9.txt", "COM5.log"])
def test_safe_filename_neutralises_windows_device_names(raw):
    out = s.safe_filename(raw)
    assert out == f"_{raw}"


@pytest.mark.xfail(strict=True, reason="BUG (severitas rendah): safe_filename memakai os.path.splitext yang hanya "
                                      "melepas ekstensi TERAKHIR, jadi stem 'NUL.tar' tidak dikenali sebagai nama "
                                      "perangkat. Setahu saya Windows menganggap nama perangkat berlaku untuk semua "
                                      "yang diawali 'NUL.' (dokumentasi Microsoft menyebut 'NUL.tar.gz' secara "
                                      "eksplisit). Dampak: file diterima hilang diam-diam atau gagal ditulis, bukan "
                                      "keluar dari folder. Perbaikan: bandingkan bagian sebelum titik PERTAMA. "
                                      "Setelah diperbaiki, hapus penanda xfail ini.")
@pytest.mark.parametrize("raw", ["NUL.tar.gz", "con.backup.txt", "COM1.a.b.c"])
def test_safe_filename_device_name_with_multiple_extensions(raw):
    assert s.safe_filename(raw) == f"_{raw}"


@pytest.mark.parametrize("raw", ["console.txt", "com10.txt", "lpt0.txt", "nullable", "communication.doc"])
def test_safe_filename_keeps_lookalike_names(raw):
    assert s.safe_filename(raw) == raw


def test_safe_filename_strips_bidi_and_zero_width_characters():
    # U+202E membalik tampilan: 'foto\u202egpj.exe' tampil sebagai 'fotoexe.jpg'
    out = s.safe_filename("foto\u202egpj.exe")
    assert "\u202e" not in out
    assert out == "fotogpj.exe"
    assert s.safe_filename("a\u200bb\u200fc\ufeff.txt") == "abc.txt"


def test_safe_filename_limits_length_but_keeps_extension():
    out = s.safe_filename("a" * 500 + ".pdf")
    assert len(out) <= s.MAX_FILENAME_LEN
    assert out.endswith(".pdf")
    # ekstensi yang absurd panjang dipotong juga
    out = s.safe_filename("x." + "e" * 300)
    assert len(out) <= s.MAX_FILENAME_LEN


def test_safe_filename_never_contains_separators_or_controls():
    nasty = ["a/b\\c", "\x00evil", "x\ny", "..//..\\\\x", "a:b:c", "\u202e\u2066x\u2069"]
    for raw in nasty:
        out = s.safe_filename(raw)
        assert "/" not in out and "\\" not in out and ":" not in out
        assert not any(ord(c) < 32 for c in out)


@pytest.mark.xfail(reason="Hardening yang disarankan, bukan bug yang terbukti: nama seperti 'con .txt' (spasi sebelum "
                          "titik) lolos dari daftar nama perangkat karena stem-nya 'con ' dengan spasi. Apakah "
                          "Windows memperlakukannya sebagai perangkat belum bisa diverifikasi dari sandbox Linux; "
                          "uji di Windows lalu hapus penanda xfail ini.", strict=False)
def test_safe_filename_device_name_with_space_before_extension():
    assert s.safe_filename("con .txt").lower() != "con .txt"


# ---------------------------------------------------------------- clean_*
def test_clean_str():
    assert s.clean_str("abcdef", 3) == "abc"
    assert s.clean_str("ab", 10) == "ab"
    for bad in (None, 5, b"x", ["a"]):
        assert s.clean_str(bad, 10) == ""


def test_clean_text():
    assert s.clean_text("hi") == "hi"
    assert s.clean_text("x" * (s.MAX_TEXT_LEN + 10)) == "x" * s.MAX_TEXT_LEN
    assert s.clean_text("") == ""                    # string kosong sah, beda dari None
    for bad in (None, 1, b"x", ["a"]):
        assert s.clean_text(bad) is None


@pytest.mark.parametrize("value, ok", [
    ("GROUP-abc123", True), ("GROUP-A", True), ("GROUP-" + "a" * 32, True),
    ("GROUP-" + "a" * 33, False), ("GROUP-", False), ("group-abc", False),
    ("BCAST-abc", False), ("BROADCAST-ALL", False), ("GROUP-ab cd", False),
    ("GROUP-ab\n", False), ("GROUP-ab-cd", False), ("xGROUP-ab", False),
    (None, False), (123, False), ("", False),
])
def test_clean_group_id(value, ok):
    assert s.clean_group_id(value) == (value if ok else "")


def test_clean_group_id_rejects_trailing_newline_trick():
    # fullmatch dengan '$' akan meloloskan "GROUP-ab\n"; di sini tidak boleh.
    assert s.clean_group_id("GROUP-ab\n") == ""


def test_clean_id_list_accepts_and_dedupes_preserving_order():
    assert s.clean_id_list(["b", "a", "b", "c", "a"], 10) == ["b", "a", "c"]
    assert s.clean_id_list(("x", "y"), 10) == ["x", "y"]


@pytest.mark.parametrize("value", [
    None, "abc", {"a": 1}, 5, [], [""], [1], ["ok", None], ["ok", 5], ["x" * (s.MAX_ID_LEN + 1)],
    ["a", "b", "c"],            # lebih panjang dari max_items=2
])
def test_clean_id_list_rejects_bad_input(value):
    assert s.clean_id_list(value, 2) is None


def test_clean_id_list_boundaries():
    assert s.clean_id_list(["x" * s.MAX_ID_LEN], 1) == ["x" * s.MAX_ID_LEN]
    assert s.clean_id_list(["a", "b"], 2) == ["a", "b"]


# ---------------------------------------------------------------- reply_to
def test_sanitize_reply_to_truncates_and_keeps_fixed_keys():
    raw = {"msg_id": "m" * 500, "sender_id": "s" * 500, "sender_name": "n" * 500,
           "preview": "p" * 500, "evil_extra": "<script>"}
    out = s.sanitize_reply_to(raw)
    assert set(out) == {"msg_id", "sender_id", "sender_name", "preview"}
    assert len(out["msg_id"]) == s.MAX_ID_LEN
    assert len(out["sender_id"]) == s.MAX_ID_LEN
    assert len(out["sender_name"]) == s.MAX_NAME_LEN
    assert len(out["preview"]) == s.MAX_PREVIEW_LEN


@pytest.mark.parametrize("raw", [None, "x", 5, [], {}, {"sender_id": "only-sender"}, {"msg_id": 5, "preview": None}])
def test_sanitize_reply_to_rejects_empty_or_wrong_type(raw):
    assert s.sanitize_reply_to(raw) is None


def test_sanitize_reply_to_needs_msg_id_or_preview():
    assert s.sanitize_reply_to({"preview": "hello"}) is not None
    assert s.sanitize_reply_to({"msg_id": "m1"}) is not None


def test_attach_reply_fields():
    payload = s.attach_reply_fields({"type": "message"}, "m1", {"msg_id": "m0", "preview": "hi"})
    assert payload["msg_id"] == "m1"
    assert payload["reply_to"]["msg_id"] == "m0"
    plain = s.attach_reply_fields({"type": "message"}, None, None)
    assert plain == {"type": "message"}


# ---------------------------------------------------------------- pemeriksaan isi file
def _wav(data_len=3200, **over):
    """WAV PCM 16-bit mono 16 kHz kanonis (header 44 byte) + data."""
    f = dict(fmt_len=16, audio_fmt=1, channels=1, rate=16000, byte_rate=32000, align=2, bits=16)
    f.update(over)
    head = (b"RIFF" + struct.pack("<I", 36 + data_len) + b"WAVE" + b"fmt " +
            struct.pack("<IHHIIHH", f["fmt_len"], f["audio_fmt"], f["channels"], f["rate"],
                        f["byte_rate"], f["align"], f["bits"]) + b"data" + struct.pack("<I", data_len))
    return head + b"\x00" * data_len


def test_voicenote_valid_wav(tmp_path):
    p = tmp_path / "v.wav"
    p.write_bytes(_wav(32000))                    # 1 detik
    assert s.voicenote_duration_ms(str(p)) == 1000
    assert s.looks_like_voicenote(str(p))


@pytest.mark.parametrize("over", [
    {"rate": 44100}, {"channels": 2}, {"bits": 8}, {"audio_fmt": 3}, {"fmt_len": 18},
    {"byte_rate": 1}, {"align": 4},
])
def test_voicenote_rejects_wrong_format(tmp_path, over):
    p = tmp_path / "v.wav"
    p.write_bytes(_wav(3200, **over))
    assert s.voicenote_duration_ms(str(p)) == -1


def test_voicenote_rejects_size_mismatch_and_oddities(tmp_path):
    p = tmp_path / "v.wav"
    p.write_bytes(_wav(3200) + b"extra")           # data setelah chunk data
    assert s.voicenote_duration_ms(str(p)) == -1
    p.write_bytes(_wav(3200)[:-2])                  # terpotong
    assert s.voicenote_duration_ms(str(p)) == -1
    p.write_bytes(_wav(0))                          # tanpa data
    assert s.voicenote_duration_ms(str(p)) == -1
    p.write_bytes(_wav(3201))                       # jumlah byte ganjil
    assert s.voicenote_duration_ms(str(p)) == -1
    p.write_bytes(b"RIFF" + b"\x00" * 10)           # lebih pendek dari header
    assert s.voicenote_duration_ms(str(p)) == -1
    p.write_bytes(b"MZ" + b"\x00" * 100)            # bukan WAV sama sekali
    assert s.voicenote_duration_ms(str(p)) == -1


def test_voicenote_missing_file_and_size_cap(tmp_path):
    assert s.voicenote_duration_ms(str(tmp_path / "nope.wav")) == -1
    p = tmp_path / "big.wav"
    p.write_bytes(_wav(s.VOICE_MAX_BYTES - s.VOICE_HEADER_BYTES))      # persis 5 menit: boleh
    assert s.voicenote_duration_ms(str(p)) == s.VOICE_MAX_SECONDS * 1000
    p.write_bytes(_wav(s.VOICE_MAX_BYTES - s.VOICE_HEADER_BYTES + 2))  # lebih sedikit saja: ditolak
    assert s.voicenote_duration_ms(str(p)) == -1


@pytest.mark.parametrize("head, ok", [
    (b"\xff\xd8\xff\xe0" + b"\x00" * 20, True),                       # JPEG
    (b"\x89PNG\r\n\x1a\n" + b"\x00" * 20, True),                      # PNG
    (b"RIFF\x00\x00\x00\x00WEBPVP8 ", True),                          # WEBP
    (b"RIFF\x00\x00\x00\x00WAVEfmt ", False),                         # WAV bukan gambar
    (b"MZ\x90\x00" + b"\x00" * 20, False),                            # exe berpura-pura .jpg
    (b"<svg xmlns='http://www.w3.org/2000/svg'>", False),             # SVG tidak diterima
    (b"GIF89a" + b"\x00" * 20, False),                                # GIF tidak termasuk daftar
    (b"", False),
])
def test_looks_like_image_checks_content_not_name(tmp_path, head, ok):
    p = tmp_path / "foto.jpg"
    p.write_bytes(head)
    assert s.looks_like_image(str(p)) is ok


def test_looks_like_image_missing_file(tmp_path):
    assert s.looks_like_image(str(tmp_path / "nope.png")) is False


# ---------------------------------------------------------------- daftar izin auto-accept
@pytest.mark.parametrize("ext", [".exe", ".lnk", ".url", ".scf", ".library-ms", ".hta", ".bat", ".cmd",
                                 ".ps1", ".vbs", ".js", ".msi", ".dll", ".scr", ".docm", ".xlsm", ".pptm",
                                 ".svg", ".html", ".htm", ".jar", ".iso", ".reg"])
def test_auto_accept_never_includes_executable_or_active_types(ext):
    assert ext not in s.AUTO_ACCEPT_EXTENSIONS


def test_auto_accept_entries_are_lowercase_with_dot():
    assert all(e.startswith(".") and e == e.lower() for e in s.AUTO_ACCEPT_EXTENSIONS)
