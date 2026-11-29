#!/usr/bin/env python3
"""hopper_lint — enforce brief schema + boolean kill-date grammar at write time.

Usage:
    python scripts/hopper_lint.py <brief.md> [<brief2.md> ...]
Exit codes: 0 = all briefs pass; 2 = at least one brief fails.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "forex_bot"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from forex_bot.hopper.brief_schema import BriefLintError, lint_brief  # noqa: E402


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: hopper_lint.py <brief.md> ...", file=sys.stderr)
        return 2
    failures = 0
    for arg in argv:
        path = Path(arg)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"FAIL {path}: {exc}")
            failures += 1
            continue
        try:
            brief = lint_brief(text, name=path.name)
        except BriefLintError as exc:
            print(f"FAIL {path}: {exc}")
            failures += 1
        else:
            print(f"PASS {path} (G{brief.source_generator[1:] if brief.source_generator.startswith('G') else brief.source_generator}, score={brief.initial_score})")
    return 2 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
