"""Count active lines of Python, C and C++ code in the project.

Ignores empty lines, comments, and Python triple-quoted blocks.
"""

from __future__ import annotations

import io
import os
import re
import tokenize
from pathlib import Path

LANGUAGES = {
    ".py": "Python",
    ".c": "C",
    ".h": "C/C++ headers",
    **{ext: "C++" for ext in (".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx")},
}

# Match literals first so comment markers inside strings remain code.
NATIVE_TOKENS = re.compile(
    r'R"(?P<delimiter>[^\s()\\]{0,16})\(.*?\)(?P=delimiter)"'
    r'|"(?:\\.|[^"\\\n])*"'
    r"|(?<!\w)'(?:\\.|[^'\\\n])*'"
    r'|(?P<comment>//[^\n]*|/\*.*?(?:\*/|\Z))',
    re.DOTALL,
)

EXCLUDE_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "dist_nuitka",
    "node_modules",
}

IGNORED_TOKENS = {
    tokenize.ENCODING,
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.COMMENT,
    tokenize.ENDMARKER,
}


def count_active_lines(file_path: Path) -> tuple[int, int]:
    """Return (active_lines, total_lines) for a source file."""
    text = file_path.read_text(encoding="utf-8-sig", errors="replace")
    total_lines = len(text.splitlines())
    if file_path.suffix.lower() != ".py":
        code = NATIVE_TOKENS.sub(
            lambda m: "\n" * m[0].count("\n") if m["comment"] else m[0], text
        )
        return sum(bool(line.strip()) for line in code.splitlines()), total_lines

    active_line_numbers: set[int] = set()

    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        for tok_type, tok_str, (start_line, _), (end_line, _), _ in tokens:
            if tok_type in IGNORED_TOKENS:
                continue
            if tok_type == tokenize.STRING and tok_str.lstrip("fFrRuUbB").startswith(('"""', "'''")):
                continue
            for line_no in range(start_line, end_line + 1):
                active_line_numbers.add(line_no)
    except tokenize.TokenError:
        # Fallback if a file has unclosed brackets/strings
        in_triple: str | None = None
        for idx, raw_line in enumerate(text.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if in_triple:
                if in_triple in stripped:
                    in_triple = None
                continue
            if stripped.startswith(('"""', "'''")):
                quote = stripped[:3]
                if stripped.count(quote) == 1:
                    in_triple = quote
                continue
            active_line_numbers.add(idx)

    return len(active_line_numbers), total_lines


def main() -> None:
    root = Path(__file__).resolve().parent
    self_path = Path(__file__).resolve()

    by_folder: dict[str, list[tuple[int, int]]] = {}
    by_language: dict[str, list[tuple[int, int]]] = {}

    for directory, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in EXCLUDE_DIRS]
        for name in files:
            path = Path(directory) / name
            language = LANGUAGES.get(path.suffix.lower())
            if not language or path == self_path:
                continue
            counts = count_active_lines(path)
            rel = path.relative_to(root)
            folder = rel.parts[0] if len(rel.parts) > 1 else "(root)"
            by_folder.setdefault(folder, []).append(counts)
            by_language.setdefault(language, []).append(counts)

    print(f"Project root: {root}\n")
    for title, groups in (("Folder", by_folder), ("Language", by_language)):
        print(f"{title:<18} {'Files':>6} {'Active LOC':>12} {'Total Lines':>12}")
        print("-" * 52)
        for label, entries in sorted(groups.items()):
            active = sum(a for a, _ in entries)
            total = sum(t for _, t in entries)
            print(f"{label:<18} {len(entries):>6} {active:>12,} {total:>12,}")
        print()

    all_counts = [item for entries in by_language.values() for item in entries]
    grand_files = len(all_counts)
    grand_active = sum(a for a, _ in all_counts)
    grand_total = sum(t for _, t in all_counts)
    print("-" * 52)
    print(f"{'TOTAL':<18} {grand_files:>6} {grand_active:>12,} {grand_total:>12,}")


if __name__ == "__main__":
    main()
