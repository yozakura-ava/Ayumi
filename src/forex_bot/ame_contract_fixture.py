"""AME shared hopper contract fixture — one canonical shape, both sides.

Card 4a5adf0f (m3): the hopper (strategy pipeline) and AME must agree on
the qualifier envelope: field names, symbol normalization, wave-id slug
rule, and the slot mapping. This module is the single source BOTH sides'
tests import, pinning the contract so a drift fails a test instead of
producing the 544550a7 class of bug (envelope symbol silently not
propagating — three envelopes ran byte-identical XAUUSD data).

Hopper side   : contract_hopper_entry() satisfies the hopper envelope rules
                (mirrored verbatim in hopper_side_validate() — at main
                5063638 the hopper tree is UNTRACKED, so a clean checkout
                cannot import hopper.runner; the mirror pins the contract
                until the tree lands tracked).
AME side      : ame_slots.parse_slots_config accepts contract_manifest_doc(),
                and slot_config_from_hopper_entry() maps the envelope to a
                validated slot config (symbol upper-cased, never dropped).
"""

from __future__ import annotations

import re

import ame_slots as aslots

#: Shared schema tag (ame.slots/1) — same constant the slots parser enforces.
CONTRACT_SCHEMA = aslots.SLOTS_SCHEMA

#: Hopper wave-id slug rule (hopper.runner.validate_entry: [A-Za-z0-9_-]+).
WAVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def contract_hopper_entry() -> dict:
    """Canonical hopper envelope (validate_entry-compatible)."""
    return {
        "wave_id": "ame-contract-fixture",
        "grid": {"inline": {"entry": "bar-close", "risk": 0.25}},
        "data_dir": "data",
        "symbol": "EURUSD",
        "timeframe": 5,
        "strategy": "contract-fixture-qualifier",
    }


#: Mirrored from hopper.runner.REQUIRED_FIELDS at main 5063638 (untracked
#: tree — see module docstring). Keep in sync when hopper lands tracked.
HOPPER_REQUIRED_FIELDS = ("wave_id", "grid", "data_dir")


def hopper_side_validate(entry: dict) -> str | None:
    """Mirror of hopper.runner.validate_entry (hopper-side contract check).

    Returns an error string for an invalid envelope, None when valid — the
    same signature and rules as the hopper runner's intake gate.
    """
    for req in HOPPER_REQUIRED_FIELDS:
        if not entry.get(req):
            return f"missing required field: {req}"
    grid = entry["grid"]
    if not isinstance(grid, dict) or not ("path" in grid or "inline" in grid):
        return 'grid must be {"path": ...} or {"inline": ...}'
    wave_id = entry["wave_id"]
    if not all(c.isalnum() or c in "-_" for c in wave_id):
        return "wave_id must be a slug ([A-Za-z0-9_-])"
    return None


def contract_manifest_doc() -> dict:
    """Canonical watched manifest (ame.slots/1) derived from the envelope."""
    entry = contract_hopper_entry()
    return {
        "schema": CONTRACT_SCHEMA,
        "comment": "contract fixture manifest (card 4a5adf0f) — hopper-aligned",
        "slots": [
            {
                "slot_id": "eurusd-m5-contract-fixture",
                "symbol": entry["symbol"],
                "timeframe": entry["timeframe"],
                "strategy": entry["strategy"],
                "enabled": True,
                "warmup_bars": 2,
                "hopper_wave_id": entry["wave_id"],
                "params": dict(entry["grid"]["inline"]),
            }
        ],
    }


def slot_config_from_hopper_entry(entry: dict) -> "aslots.SlotConfig":
    """Map one hopper envelope to a validated AME slot config.

    Symbol propagation is EXPLICIT and normalized (upper-case): an envelope
    whose symbol is missing/empty fails LOUD here instead of silently
    borrowing another envelope's symbol (the 544550a7 defect class).
    """
    symbol = entry.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip():
        raise aslots.SlotConfigError(
            f"hopper envelope {entry.get('wave_id')!r} carries no symbol — "
            "refusing to map (symbol propagation is mandatory, 544550a7 lesson)"
        )
    doc = {
        "schema": CONTRACT_SCHEMA,
        "slots": [
            {
                "slot_id": f"{symbol.strip().upper().lower()}-"
                           f"{entry.get('timeframe', 5)}-"
                           f"{entry.get('wave_id', 'unwaved')}",
                "symbol": symbol,
                "timeframe": entry.get("timeframe", 5),
                "strategy": entry.get("strategy", "unqualified"),
                "enabled": bool(entry.get("enabled", True)),
                "warmup_bars": 0,
                "hopper_wave_id": entry.get("wave_id"),
                "params": dict(entry.get("grid", {}).get("inline", {})),
            }
        ],
    }
    return aslots.parse_slots_config(doc)[0]
