"""Lot-size evidence for symbolIds 1/2/4 — card a4e4d30c.

STATIC evidence only: this module encodes what the RECORDED catalog
fixtures prove, never a live wire query. Recorded evidence class
(card c85bf4e6, merged 2af8fca2; fixtures in
``tests/unit/adapters/test_symbol_catalog_resolution.py`` and the
bqes2/c85bf4e6 artifacts):

  - symbolId 1 -> EURUSD, lotSize OMITTED by the demo server (0)
  - symbolId 2 -> GBPUSD, lotSize OMITTED by the demo server (0)
  - symbolId 4 -> USDJPY, lotSize OMITTED by the demo server (0)

The NAME is proven for each id; the lotSize is NOT — the recorded
SymbolByIdRes shape proves name-only (lotSize=0). A live
ProtoOASymbolByIdReq wire capture that proves the lotSize is
OWNER-GATED (card AC1 live-wire branch / AC3 live-journal check);
this module fails closed around that gap: unproven means UNKNOWN
volume (never a guessed /100_000 scale — the legacy divisor is gone
for catalog-known ids since card d6f9384d / 882bb953).

The startup validator below is the card's fail-closed assertion:
any engine/config claim that CONTRADICTS the recorded catalog
(e.g. symbol_id_map naming id 4 something other than USDJPY, or a
proven contract size claimed for an id the catalog leaves unproven
without an owner-provided override) is a hard startup failure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


class LotSizeEvidenceError(RuntimeError):
    """Fail-closed: engine/config contradicts the recorded catalog."""


@dataclass(frozen=True)
class RecordedSymbolLot:
    """One recorded catalog row for a card-known symbolId."""

    symbol_id: int
    name: str
    #: 0 = the recorded payload does NOT prove a lotSize (demo shape).
    recorded_lot_size: int
    source: str


#: Recorded-catalog facts for symbolIds 1/2/4 (see module docstring).
#: ``recorded_lot_size=0`` is load-bearing: it means UNPROVEN, not
#: "contract size zero" and never "assume 100_000".
RECORDED_CATALOG_1_2_4: dict[int, RecordedSymbolLot] = {
    1: RecordedSymbolLot(
        1, "EURUSD", 0, "recorded fixture test_symbol_catalog_resolution.py"
    ),
    2: RecordedSymbolLot(
        2, "GBPUSD", 0, "recorded fixture test_symbol_catalog_resolution.py"
    ),
    4: RecordedSymbolLot(
        4, "USDJPY", 0, "recorded fixture test_symbol_catalog_resolution.py"
    ),
}

#: Card-known ids (deploy-critical roster: EURUSD/GBPUSD/USDJPY).
CARD_SYMBOL_IDS: tuple[int, ...] = (1, 2, 4)


def validate_lot_interpretation(
    engine_contract_sizes: Mapping[int, int | None],
    *,
    symbol_id_map: Mapping[int, tuple[str, int]] | None = None,
    catalog: Mapping[int, RecordedSymbolLot] | None = None,
) -> dict[int, str]:
    """Cross-check the engine's lot interpretation against the recorded
    catalog; raise on contradiction, return a per-id status report.

    ``engine_contract_sizes``: symbolId -> contract size the engine
    would divide raw wire volume by (None = unproven/UNKNOWN). This is
    the exact quantity ``account_state`` derives from the catalog /
    ``symbol_id_map`` lookup chain (card d6f9384d semantics).

    Fail-closed rules (LotSizeEvidenceError):
      1. A config ``symbol_id_map`` entry for a card-known id whose
         NAME contradicts the recorded catalog (e.g. ``4:XAUUSD:...``).
      2. The engine claims a PROVEN contract size for a card-known id
         whose recorded lot is unproven (0) AND no config override
         provides that size — a proven number from nowhere is a guess.
      3. The engine's proven contract size differs from the config
         override for the same id.
    """
    catalog = RECORDED_CATALOG_1_2_4 if catalog is None else catalog
    report: dict[int, str] = {}
    for sid in CARD_SYMBOL_IDS:
        rec = catalog.get(sid)
        if rec is None:
            raise LotSizeEvidenceError(
                f"lot-size evidence: card-known symbolId={sid} missing "
                "from recorded catalog table"
            )
        engine_size = engine_contract_sizes.get(sid)
        override = (symbol_id_map or {}).get(sid)
        if override is not None:
            if str(override[0]).strip().upper() != rec.name:
                raise LotSizeEvidenceError(
                    f"lot-size evidence: symbol_id_map names symbolId={sid} "
                    f"{override[0]!r} but the recorded catalog proves "
                    f"{rec.name!r} — refusing to start on mismatch"
                )
            if engine_size is not None and int(engine_size) != int(override[1]):
                raise LotSizeEvidenceError(
                    f"lot-size evidence: engine contract size {engine_size} "
                    f"!= config override {override[1]} for symbolId={sid}"
                )
            report[sid] = (
                f"PROVEN via config override name={rec.name} "
                f"lotSize={override[1]}"
            )
            continue
        if rec.recorded_lot_size > 0:
            if engine_size is not None and int(engine_size) != rec.recorded_lot_size:
                raise LotSizeEvidenceError(
                    f"lot-size evidence: engine contract size {engine_size} "
                    f"!= recorded catalog lotSize {rec.recorded_lot_size} "
                    f"for symbolId={sid}"
                )
            report[sid] = f"PROVEN name={rec.name} lotSize={rec.recorded_lot_size}"
        else:
            if engine_size is not None:
                raise LotSizeEvidenceError(
                    f"lot-size evidence: engine claims PROVEN contract size "
                    f"{engine_size} for symbolId={sid} but the recorded "
                    "catalog payload proves NO lotSize (demo shape) and no "
                    "config override supplies one — refusing to start on an "
                    "unfalsifiable scale"
                )
            report[sid] = (
                f"UNPROVEN name={rec.name} lotSize=omitted — volume UNKNOWN, "
                "no legacy scale applied"
            )
    return report
