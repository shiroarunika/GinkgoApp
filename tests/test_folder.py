"""Pemindaian folder (pengirim) dan validasi path relatif dari jaringan (penerima): networking/folder.py."""
import os

import pytest

from networking import folder
from networking.folder import safe_relpath, scan_folder


def _make(root, files):
    for rel, content in files.items():
        path = root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _can_symlink(tmp_path):
    target, link = tmp_path / "_t", tmp_path / "_l"
    target.mkdir()
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    return True


# ---------------------------------------------------------------- scan_folder
def test_scan_lists_files_sorted_with_forward_slash_relpaths(tmp_path):
    _make(tmp_path, {"b.txt": b"22", "a.txt": b"1", "sub/c.txt": b"333", "sub/deep/d.txt": b"4444"})
    scan = scan_folder(str(tmp_path))
    rels = [rel for _abs, rel, _size in scan.files]
    assert rels == ["a.txt", "b.txt", "sub/c.txt", "sub/deep/d.txt"]
    assert scan.total == 1 + 2 + 3 + 4
    assert scan.skipped == 0 and scan.too_many is False
    for abs_path, rel, size in scan.files:
        assert os.path.isabs(abs_path) and os.path.getsize(abs_path) == size


def test_scan_empty_folder(tmp_path):
    scan = scan_folder(str(tmp_path))
    assert scan.files == [] and scan.total == 0 and scan.skipped == 0 and scan.too_many is False


def test_scan_ignores_empty_subfolders_but_does_not_fail(tmp_path):
    (tmp_path / "empty").mkdir()
    _make(tmp_path, {"a.txt": b"x"})
    assert [r for _a, r, _s in scan_folder(str(tmp_path)).files] == ["a.txt"]


def test_scan_stops_at_file_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(folder, "MAX_FOLDER_FILES", 3)
    _make(tmp_path, {f"f{i}.txt": b"x" for i in range(6)})
    scan = scan_folder(str(tmp_path))
    assert scan.too_many is True
    assert len(scan.files) == 3


def test_scan_exactly_at_limit_is_not_too_many(tmp_path, monkeypatch):
    monkeypatch.setattr(folder, "MAX_FOLDER_FILES", 3)
    _make(tmp_path, {f"f{i}.txt": b"x" for i in range(3)})
    scan = scan_folder(str(tmp_path))
    assert scan.too_many is False and len(scan.files) == 3


def test_scan_skips_too_deep_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(folder, "MAX_FOLDER_DEPTH", 2)
    _make(tmp_path, {"top.txt": b"1", "l1/a.txt": b"1", "l1/l2/b.txt": b"1", "l1/l2/l3/c.txt": b"1"})
    scan = scan_folder(str(tmp_path))
    rels = [r for _a, r, _s in scan.files]
    assert "l1/l2/b.txt" in rels and "l1/l2/l3/c.txt" not in rels
    assert scan.skipped >= 1


def test_scan_skips_overlong_relative_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(folder, "MAX_REL_LEN", 20)
    _make(tmp_path, {"short.txt": b"1", "x" * 30 + ".txt": b"1"})
    scan = scan_folder(str(tmp_path))
    assert [r for _a, r, _s in scan.files] == ["short.txt"]
    assert scan.skipped == 1


def test_scan_does_not_follow_symlinked_folder(tmp_path):
    if not _can_symlink(tmp_path):
        pytest.skip("symlink tidak bisa dibuat di lingkungan ini (di Windows perlu mode developer)")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("rahasia")
    root = tmp_path / "root"
    root.mkdir()
    (root / "ok.txt").write_text("ok")
    os.symlink(outside, root / "link", target_is_directory=True)
    scan = scan_folder(str(root))
    assert [r for _a, r, _s in scan.files] == ["ok.txt"]
    assert scan.skipped == 1


def test_scan_skips_symlinked_file(tmp_path):
    if not _can_symlink(tmp_path):
        pytest.skip("symlink tidak bisa dibuat di lingkungan ini")
    target = tmp_path / "target.txt"
    target.write_text("x")
    root = tmp_path / "root"
    root.mkdir()
    (root / "real.txt").write_text("y")
    try:
        os.symlink(target, root / "lnk.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlink file tidak bisa dibuat")
    scan = scan_folder(str(root))
    assert [r for _a, r, _s in scan.files] == ["real.txt"]
    assert scan.skipped == 1


# ---------------------------------------------------------------- safe_relpath
def test_safe_relpath_valid(tmp_path):
    dest = safe_relpath(str(tmp_path), "sub/dir/file.txt")
    assert dest == os.path.join(os.path.abspath(tmp_path), "sub", "dir", "file.txt")


def test_safe_relpath_normalises_backslashes(tmp_path):
    assert safe_relpath(str(tmp_path), "a\\b\\c.txt") == safe_relpath(str(tmp_path), "a/b/c.txt")


@pytest.mark.parametrize("rel", [
    "../escape.txt", "a/../../escape.txt", "a/..", "..", ".", "./a.txt", "a/./b.txt",
    "/etc/passwd", "\\\\server\\share\\x", "a//b.txt", "a/", "", "//",
])
def test_safe_relpath_rejects_traversal_and_malformed(tmp_path, rel):
    with pytest.raises(ValueError):
        safe_relpath(str(tmp_path), rel)


@pytest.mark.parametrize("rel", [None, 5, b"a/b", ["a"], {"a": 1}])
def test_safe_relpath_rejects_non_strings(tmp_path, rel):
    with pytest.raises(ValueError):
        safe_relpath(str(tmp_path), rel)


def test_safe_relpath_rejects_too_long_or_too_deep(tmp_path):
    with pytest.raises(ValueError):
        safe_relpath(str(tmp_path), "a/" * 1000 + "x")                      # > 1024 karakter
    with pytest.raises(ValueError):
        safe_relpath(str(tmp_path), "/".join(["d"] * (folder.MAX_FOLDER_DEPTH + 2)))
    # tepat di batas kedalaman masih boleh
    safe_relpath(str(tmp_path), "/".join(["d"] * (folder.MAX_FOLDER_DEPTH + 1)))


def test_safe_relpath_rejects_destination_over_255_chars(tmp_path):
    long_root = str(tmp_path / ("r" * 200))
    with pytest.raises(ValueError):
        safe_relpath(long_root, "p" * 100 + "/file.txt")


def test_safe_relpath_sanitises_each_component(tmp_path):
    dest = safe_relpath(str(tmp_path), 'CON/na<me>.txt')
    assert dest == os.path.join(os.path.abspath(tmp_path), "_CON", "na_me_.txt")


def test_safe_relpath_windows_drive_prefix_stays_inside_root(tmp_path):
    dest = safe_relpath(str(tmp_path), "C:\\Windows\\evil.dll")
    root = os.path.abspath(tmp_path)
    assert os.path.commonpath([root, dest]) == root
    assert ":" not in os.path.relpath(dest, root)


def test_safe_relpath_never_escapes_for_a_battery_of_inputs(tmp_path):
    root = os.path.abspath(tmp_path)
    attempts = [
        "a/b/c", "..%2f..%2fx", "....//x", "a/..\\..\\x", "%2e%2e/x", "a/\u202e/x",
        "x" * 100, "a\x00b/c", "con/aux/nul", "a/b/../../../x", "...", "a/.../b",
    ]
    for rel in attempts:
        try:
            dest = safe_relpath(root, rel)
        except ValueError:
            continue
        assert os.path.commonpath([root, dest]) == root and dest != root, rel
