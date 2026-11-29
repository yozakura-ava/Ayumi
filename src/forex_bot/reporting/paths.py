"""Private report roots (card b3a20b79, 2026-11-29).

P/L and evaluation reports live OUTSIDE the repo at
``~/.local/state/ayumi-reports`` style paths (see :data:`DEFAULT_ROOT`)
ruling 2026-11-29: P/L must stay private). The root is env-configurable:

    AYUMI_REPORTS_DIR=~/private/ayumi-reports

Original repo-relative prefixes are preserved under the private root, so
``reports/walk_forward`` maps to ``<root>/reports/walk_forward`` and
``docs/reports`` to ``<root>/docs/reports``.
"""

from __future__ import annotations

import os
from pathlib import Path

#: env var that overrides the private reports root.
ENV_VAR = "AYUMI_REPORTS_DIR"

#: default private root (outside any repo).
#: default private root (outside any repo); resolved relative to the
#: current user's home so it works for any account.
DEFAULT_ROOT = str(Path.home() / "private" / "ayumi-reports")

#: prefixes that moved out of the repo (card b3a20b79 §3.1).
PRIVATE_PREFIXES = (
    "reports",
    "docs/forex",
    "docs/_archive/forex",
    "docs/reports",
    "data/reports",
)


def reports_root() -> Path:
    """Private reports root, honoring ``AYUMI_REPORTS_DIR``."""
    return Path(os.environ.get(ENV_VAR) or DEFAULT_ROOT)


def reports_path(*parts: str) -> Path:
    """Join ``parts`` under the private reports root (original
    repo-relative layout preserved, e.g. ``reports_path("reports",
    "walk_forward")``)."""
    return reports_root().joinpath(*parts)
