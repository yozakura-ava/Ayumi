#!/usr/bin/env python3
"""Select unit tests for a CI pull_request run (card 7eb15d62-9b73-4095-9bda-596a90ff7eb6).

Given the files changed between a base ref and HEAD, produce the pytest
target list for the lint-test job:

  selected = changed test files
           + test files that import a changed src module
           + the always-run core set (tests/unit/ctrader_broker,
             tests/unit/adapters/ctrader)

Fallback to the FULL suite when:
  * the change touches the workflow, requirements files, or conftest.py, or
  * the mapping is empty (no changed test files and no importing tests found).

Usage:
    python scripts/ci/select_tests.py --base <sha> [--head HEAD] [--repo .] \
        [--output FILE] [--quiet]

Default output is a human-readable log (selection mode, count, file list).
With --output FILE, the file receives either the single line ``FULL`` or one
repo-relative test path per line, suitable for shell consumption in CI.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Iterable

# Always-run core set: where recent live bugs surfaced (card spec).
CORE_SET = [
    "tests/unit/ctrader_broker",
    "tests/unit/adapters/ctrader",
]

# Any changed path matching one of these forces the full suite: the test
# environment itself changed, so a subset cannot be trusted.
FULL_FALLBACK_PATTERNS = [
    re.compile(r"^\.github/"),
    re.compile(r"^requirements.*\.txt$"),
    re.compile(r"(^|/)conftest\.py$"),
]

_IMPORT_PLAIN = re.compile(r"^\s*import\s+([\w.]+)", re.MULTILINE)
_IMPORT_FROM = re.compile(
    r"^\s*from\s+([\w.]+)\s+import\s+([\w.,\s()]+)$", re.MULTILINE
)


def changed_files(repo: Path, base: str, head: str) -> list[str]:
    """Repo-relative changed paths between base and head (merge-base diff)."""
    import subprocess

    result = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", f"{base}...{head}"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def module_candidates(path: str) -> set[str]:
    """Dotted import names that could refer to a changed source file.

    ``src/forex_bot/common/logging_config.py`` yields ``forex_bot.common.logging_config``,
    ``common.logging_config`` (conftest puts both ``src`` and ``src/forex_bot``
    on sys.path). ``__init__.py`` yields the package's dotted names only.
    """
    p = Path(path)
    if p.suffix != ".py":
        return set()
    parts = list(p.with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if not parts:
        return set()
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return set()
    return {".".join(parts[i:]) for i in range(len(parts))}


def imported_names(test_text: str) -> set[str]:
    """Every dotted module/item name pulled in by from/import statements.

    ``from forex_bot.storage import duckdb_reader`` contributes both
    ``forex_bot.storage`` and ``forex_bot.storage.duckdb_reader`` (importing
    the item imports the submodule).
    """
    names: set[str] = set()
    for match in _IMPORT_PLAIN.finditer(test_text):
        names.add(match.group(1))
    for match in _IMPORT_FROM.finditer(test_text):
        module = match.group(1)
        names.add(module)
        for item in match.group(2).replace("(", " ").replace(")", " ").split(","):
            item = item.strip().split(" as ")[0].strip()
            if item and re.fullmatch(r"\w+", item):
                names.add(f"{module}.{item}")
    return names


def _candidate_matches(candidate: str, imported: str) -> bool:
    return imported == candidate or imported.startswith(candidate + ".")


def test_imports_candidate(test_path: Path, candidates: set[str]) -> bool:
    try:
        text = test_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    imported = imported_names(text)
    return any(
        _candidate_matches(c, name) for c in candidates for name in imported
    )


def select_tests(
    paths: Iterable[str],
    repo: Path | None = None,
) -> tuple[str, list[str]]:
    """Return (mode, targets). mode is "full" or "selected".

    ``paths`` are repo-relative changed files. ``repo`` is only needed to scan
    test-file contents; when it is None, importing tests cannot be detected
    (used by tests to exercise pure path logic with a repo supplied anyway).
    """
    paths = list(paths)
    for pattern in FULL_FALLBACK_PATTERNS:
        for p in paths:
            if pattern.search(p):
                return "full", []

    repo = repo or Path(".")
    candidates: set[str] = set()
    selected: set[str] = set()
    for p in paths:
        if p.startswith("tests/") and p.endswith(".py"):
            selected.add(p)
        else:
            candidates |= module_candidates(p)

    if candidates:
        all_tests = sorted((repo / "tests" / "unit").rglob("test_*.py"))
        for test_path in all_tests:
            rel = test_path.relative_to(repo).as_posix()
            if rel in selected:
                continue
            if test_imports_candidate(test_path, candidates):
                selected.add(rel)

    for core in CORE_SET:
        core_dir = repo / core
        if core_dir.is_dir():
            for test_path in sorted(core_dir.rglob("test_*.py")):
                selected.add(test_path.relative_to(repo).as_posix())

    if not selected:
        return "full", []
    return "selected", sorted(selected)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Base ref/sha for the diff")
    parser.add_argument("--head", default="HEAD", help="Head ref/sha (default HEAD)")
    parser.add_argument("--repo", default=".", help="Repository root (default cwd)")
    parser.add_argument("--output", default=None, help="Write machine list to FILE")
    parser.add_argument("--quiet", action="store_true", help="Suppress the log listing")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    paths = changed_files(repo, args.base, args.head)
    mode, targets = select_tests(paths, repo)

    if mode == "full":
        reason = "workflow/requirements/conftest change" if (
            any(p.search(x) for p in FULL_FALLBACK_PATTERNS for x in paths)
        ) else "empty mapping"
        if not args.quiet:
            print(f"SELECTION MODE: full (reason: {reason})")
        lines = ["FULL"]
    else:
        if not args.quiet:
            print(f"SELECTION MODE: selected ({len(targets)} test files)")
            for t in targets:
                print(f"  {t}")
        lines = targets

    if args.output:
        Path(args.output).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
