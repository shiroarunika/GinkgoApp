"""Regresi bug `local_ip` + pemeriksaan struktural seluruh kode sumber.

Bug aslinya: LANMessenger punya DUA definisi `local_ip` (property lalu method biasa). Python diam-diam memakai
yang terakhir, jadi `self.net.local_ip` mengembalikan objek method dan link UNC jadi
`\\\\<bound method LANMessenger.local_ip ...>\\Document\\...`. Tes di sini mencegah kelas bug itu muncul lagi."""
import ast
import os
import types
from types import SimpleNamespace

import pytest

from networking.facade import LANMessenger

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


def _py_files():
    for dirpath, dirnames, filenames in os.walk(SRC):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            if name.endswith(".py"):
                yield os.path.join(dirpath, name)


def _parse(path):
    with open(path, encoding="utf-8-sig") as handle:
        return ast.parse(handle.read(), filename=path)


# ---------------------------------------------------------------- property local_ip
def _bare_messenger(local_ip):
    """LANMessenger tanpa menjalankan __init__ (yang membuka jaringan/registry): hanya ctx yang dibutuhkan."""
    obj = LANMessenger.__new__(LANMessenger)
    obj.ctx = SimpleNamespace(local_ip=local_ip)
    return obj


def test_local_ip_is_a_property_not_a_method():
    assert isinstance(LANMessenger.__dict__["local_ip"], property)


def test_local_ip_returns_a_string_not_a_bound_method():
    value = _bare_messenger("192.168.1.5").local_ip
    assert isinstance(value, str) and value == "192.168.1.5"
    assert "bound method" not in str(value)


@pytest.mark.parametrize("ip", ["", None, "0.0.0.0", "127.0.0.1", "127.8.8.8"])
def test_local_ip_is_empty_when_network_is_unusable(ip):
    assert _bare_messenger(ip).local_ip == ""


# ---------------------------------------------------------------- UNC
def test_unc_link_built_from_messenger_local_ip(monkeypatch):
    from utils import unc_paths
    monkeypatch.setattr(unc_paths, "_shares", [(unc_paths._norm("D:\\Document"), "Document")])
    monkeypatch.setattr(unc_paths.time, "monotonic", lambda: unc_paths._shares_time)    # cache dianggap segar
    link = unc_paths.to_unc("D:\\Document\\VsCode\\Refactor project", _bare_messenger("192.168.1.5").local_ip)
    assert link == "`\\\\192.168.1.5\\Document\\VsCode\\Refactor project`"
    assert "bound method" not in link


def test_unc_is_not_built_when_there_is_no_usable_ip(monkeypatch):
    from utils import unc_paths
    monkeypatch.setattr(unc_paths, "_shares", [(unc_paths._norm("D:\\Document"), "Document")])
    monkeypatch.setattr(unc_paths.time, "monotonic", lambda: unc_paths._shares_time)
    assert unc_paths.to_unc("D:\\Document\\x", _bare_messenger("0.0.0.0").local_ip) is None


@pytest.mark.xfail(strict=True, reason="Hardening yang disarankan: to_unc hanya memeriksa `not local_ip`, sehingga "
                                       "nilai apa pun yang truthy (termasuk bound method seperti pada bug asli) "
                                       "diterima dan diformat ke f-string. Dengan `isinstance(local_ip, str)` bug "
                                       "sejenis gagal dengan jelas (None) alih-alih menghasilkan link sampah. "
                                       "Setelah ditambahkan, hapus penanda xfail ini.")
def test_to_unc_refuses_a_non_string_ip(monkeypatch):
    from utils import unc_paths
    monkeypatch.setattr(unc_paths, "_shares", [(unc_paths._norm("D:\\Document"), "Document")])
    monkeypatch.setattr(unc_paths.time, "monotonic", lambda: unc_paths._shares_time)
    bound_method = types.MethodType(lambda self: "192.168.1.5", object())      # persis jenis nilai pada bug asli
    assert unc_paths.to_unc("D:\\Document\\x", bound_method) is None


# ---------------------------------------------------------------- lint struktural
_ACCESSOR_DECORATORS = {"setter", "getter", "deleter", "register", "overload"}


def _is_accessor(node):
    for deco in node.decorator_list:
        target = deco.func if isinstance(deco, ast.Call) else deco
        if isinstance(target, ast.Attribute) and target.attr in _ACCESSOR_DECORATORS:
            return True
        if isinstance(target, ast.Name) and target.id in _ACCESSOR_DECORATORS:
            return True
    return False


def _duplicates_in(body):
    seen, dups = {}, []
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in seen and not _is_accessor(node):
                dups.append((node.name, seen[node.name], node.lineno))
            seen[node.name] = node.lineno
    return dups


def test_no_duplicate_definitions_in_any_class_or_module():
    """Definisi ganda dalam satu class/modul saling menimpa tanpa pesan galat (penyebab bug local_ip)."""
    problems = []
    for path in _py_files():
        tree = _parse(path)
        scopes = [(os.path.relpath(path, SRC), tree.body)]
        scopes += [(f"{os.path.relpath(path, SRC)}::{n.name}", n.body)
                   for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
        for scope, body in scopes:
            for name, first, second in _duplicates_in(body):
                problems.append(f"{scope}: '{name}' didefinisikan di baris {first} dan {second}")
    assert problems == [], "\n".join(problems)


def test_local_ip_is_never_called_like_a_function():
    """`local_ip` adalah property: `net.local_ip()` akan gagal (str tidak bisa dipanggil)."""
    offenders = []
    for path in _py_files():
        for node in ast.walk(_parse(path)):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "local_ip"):
                offenders.append(f"{os.path.relpath(path, SRC)}:{node.lineno}")
    assert offenders == []


def _toplevel_imports(tree):
    """Impor yang dijalankan saat modul dimuat (bukan di dalam fungsi: impor malas memang cara memutus siklus)."""
    found = []

    def visit(nodes):
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                found.append(node)
            for field in ("body", "orelse", "finalbody", "handlers"):
                child = getattr(node, field, None)
                if isinstance(child, list):
                    visit(child)
    visit(tree.body)
    return found


def test_networking_modules_do_not_import_each_other_in_a_cycle():
    """Siklus impor antar modul jaringan membuat urutan impor menentukan apakah aplikasi bisa start."""
    net_dir = os.path.join(SRC, "networking")
    modules = {n[:-3] for n in os.listdir(net_dir) if n.endswith(".py") and n != "__init__.py"}
    graph = {}
    for module in modules:
        deps = set()
        for node in _toplevel_imports(_parse(os.path.join(net_dir, module + ".py"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                if node.module:
                    deps.add(node.module.split(".")[0])
                else:
                    deps.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").startswith("networking."):
                deps.add(node.module.split(".")[1])
        graph[module] = deps & modules - {module}

    def find_cycle(node, path):
        if node in path:
            return path[path.index(node):] + [node]
        for nxt in sorted(graph[node]):
            cycle = find_cycle(nxt, path + [node])
            if cycle:
                return cycle
        return None

    for module in sorted(graph):
        cycle = find_cycle(module, [])
        assert cycle is None, "siklus impor: " + " -> ".join(cycle)


def test_cipher_stays_a_leaf_module():
    """cipher.py adalah dasar kripto: ia tidak boleh bergantung pada modul jaringan lain."""
    net_dir = os.path.join(SRC, "networking")
    for node in _toplevel_imports(_parse(os.path.join(net_dir, "cipher.py"))):
        assert not (isinstance(node, ast.ImportFrom) and node.level >= 1), ast.dump(node)


def test_ui_pages_do_not_import_each_other_in_a_cycle():
    """Halaman di src/ui/pages/ tidak boleh memiliki siklus impor top-level (helper bersama ada di settings_widgets.py)."""
    pages_dir = os.path.join(SRC, "ui", "pages")
    modules = {n[:-3] for n in os.listdir(pages_dir) if n.endswith(".py") and n != "__init__.py"}
    graph = {}
    for module in modules:
        deps = set()
        for node in _toplevel_imports(_parse(os.path.join(pages_dir, module + ".py"))):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level == 1:
                    if mod:
                        deps.add(mod.split(".")[0])
                    else:
                        deps.update(alias.name for alias in node.names)
                elif node.level == 0 and mod.startswith("ui.pages."):
                    deps.add(mod.split(".")[2])
        graph[module] = deps & modules - {module}

    def find_cycle(node, path):
        if node in path:
            return path[path.index(node):] + [node]
        for nxt in sorted(graph[node]):
            cycle = find_cycle(nxt, path + [node])
            if cycle:
                return cycle
        return None

    for module in sorted(graph):
        cycle = find_cycle(module, [])
        assert cycle is None, "siklus impor ui.pages: " + " -> ".join(cycle)
