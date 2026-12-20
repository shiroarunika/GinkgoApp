"""Count active lines of Python code in the project.

Ignores empty lines, comments (#), and triple-quoted blocks (\"\"\" / ''' ).
"""

from __future__ import annotations

import io
import tokenize
from pathlib import Path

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
    """Return (active_lines, total_lines) for a Python file."""
    text = file_path.read_text(encoding="utf-8-sig", errors="replace")
    total_lines = len(text.splitlines())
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

    by_folder: dict[str, list[tuple[Path, int, int]]] = {}

    for py_file in sorted(root.rglob("*.py")):
        if py_file.resolve() == self_path:
            continue
        if any(part in EXCLUDE_DIRS for part in py_file.relative_to(root).parts):
            continue

        active, total = count_active_lines(py_file)
        rel = py_file.relative_to(root)
        top_folder = rel.parts[0] if len(rel.parts) > 1 else "(root)"
        by_folder.setdefault(top_folder, []).append((rel, active, total))

    grand_active = 0
    grand_total = 0
    grand_files = 0

    print(f"Project root: {root}\n")
    print(f"{'Folder':<18} {'Files':>6} {'Active LOC':>12} {'Total Lines':>12}")
    print("-" * 52)

    for folder in sorted(by_folder):
        entries = by_folder[folder]
        f_count = len(entries)
        f_active = sum(a for _, a, _ in entries)
        f_total = sum(t for _, _, t in entries)
        grand_files += f_count
        grand_active += f_active
        grand_total += f_total
        print(f"{folder:<18} {f_count:>6} {f_active:>12,} {f_total:>12,}")

    print("-" * 52)
    print(f"{'TOTAL':<18} {grand_files:>6} {grand_active:>12,} {grand_total:>12,}")


if __name__ == "__main__":
    main()
