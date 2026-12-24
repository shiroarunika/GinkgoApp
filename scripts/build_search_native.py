"""Build Ginkgo's Windows C++17 search native extension (_search_native)."""
from _native_build import build_cpp_extension

SMOKE = (
    "import _search_native as m\n"
    "assert m.match_text('Hello World', 'world', False)\n"
    "assert not m.match_text('Hello World', 'wrld', False)\n"
    "assert m.match_text('Hello World', 'wrld', True)\n"
    "assert m.match_text('Meeting jadwal besok', 'jadwl bsk', True) is False\n"
    "assert m.match_text('Meeting jadwal besok', 'jadwl besok', True)\n"
    "idxs = m.search_texts(['alpha', 'beta report', 'gamma', 'repot final'], 'report', True)\n"
    "assert idxs == [3, 1], f'bad idxs: {idxs}'\n"
    "print('Smoke OK: _search_native exact + fuzzy + newest-first verified')\n"
)


def main():
    build_cpp_extension("src/data/_search_native.cpp", smoke_code=SMOKE)


if __name__ == "__main__":
    main()
