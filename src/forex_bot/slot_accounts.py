"""Slot-alias account resolution (card b3a20b79, 2026-11-29).

Tracked configs carry slot alias tokens (``ACCT_SLOT_A`` …) instead of
real cTrader account numbers (owner ruling 2026-11-29: no account number
may live in tracked files). The real number for each slot lives ONLY in a
gitignored local config, ``config/engines/<slot>/account.local.yaml``
(0600), written per machine:

    account_id: "00000000"  # placeholder; real id never in tracked files
    slot: ACCT_SLOT_A

``resolve_account`` maps a slot token to the local real id; non-slot ids
pass through unchanged so legacy numeric configs keep working.
"""

from __future__ import annotations

import re
from pathlib import Path

_SLOT_TOKEN_RE = re.compile(r"^ACCT_SLOT_([A-Za-z0-9_-]+)$")


def slot_dir(repo_root: Path, token: str) -> Path:
    """``ACCT_SLOT_A`` -> ``<repo_root>/config/engines/slot-a``."""
    m = _SLOT_TOKEN_RE.fullmatch(token)
    if not m:
        raise ValueError(f"not a slot alias token: {token!r}")
    return repo_root / "config" / "engines" / f"slot-{m.group(1).lower()}"


def resolve_account(repo_root: Path, token: str) -> str:
    """Resolve a slot alias token to the real account id from the
    gitignored local config. Non-slot values pass through unchanged.

    Raises ``FileNotFoundError`` if the local config is missing — the
    caller fails closed rather than dialling with a placeholder token.
    """
    if not _SLOT_TOKEN_RE.fullmatch(token):
        return token
    local = slot_dir(repo_root, token) / "account.local.yaml"
    if not local.is_file():
        raise FileNotFoundError(
            f"slot alias {token!r} has no local account config: {local} "
            "(create it from the 0600 replacement map; never commit it)"
        )
    text = local.read_text(encoding="utf-8")
    m = re.search(r"^account_id:\s*\"?([A-Za-z0-9_-]+)\"?\s*$", text, re.M)
    if not m:
        raise ValueError(f"local account config {local} has no account_id")
    return m.group(1)
