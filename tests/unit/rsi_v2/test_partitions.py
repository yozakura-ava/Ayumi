"""Partition derivation + registry tests (B2-1, design §4; RSI2-14).

Covers: deterministic H1/H2 boundary (midpoint floor, boundary→H2 tie),
family-pool discovery units with per-cell records from the header manifest,
registry hash-immutability (mutation attempt FAILS — spec §8), evaluation
disjointness refusal naming the overlapping span, and the Q3 evaluation
source-class policy (approximate cells never serve).
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import partitions as P  # noqa: E402


def _row(i: int, cell: str, family: str, window: str, entry: str, exit_: str,
         outcome_r: float = 0.0) -> dict:
    return {
        "schema": "tft_trade_v1", "trade_id": f"{cell}/t{i:06d}", "cell_id": cell,
        "family": family, "label": "baseline", "symbol": "XAUUSD",
        "timeframe": "M15", "window": window,
        "entry_ts": entry, "exit_ts": exit_,
        "entry_bar_idx": i, "exit_bar_idx": i + 4, "bars_held": 4,
        "side": 1, "exit_reason": "tp", "outcome_r": outcome_r,
        "outcome_r_gross": outcome_r, "mfe_r": 1.0, "mae_r": -0.5,
        "cost_modeled": True,
        "features": {}, "provenance": {},
    }


def _header(cells: dict[str, dict]) -> dict:
    return {
        "schema": "ayumi-tft-header-v1", "tft_schema": "tft_trade_v1",
        "coverage": {"c": {}}, "provenance_notes": {}, "cells": cells,
    }


# ---------------------------------------------------------------------------
# boundary determinism
# ---------------------------------------------------------------------------
def test_boundary_midpoint_floors_to_seconds():
    b, iso = P.discovery_boundary("2024-09-06T08:00:00+00:00",
                                  "2024-09-06T09:00:30+00:00")
    assert iso == "2024-09-06T08:30:15+00:00"
    b2, iso2 = P.discovery_boundary("2024-09-06T08:00:00+00:00",
                                    "2024-09-06T08:00:01+00:00")
    assert iso2 == "2024-09-06T08:00:00+00:00"  # 0.5s floors DOWN (deterministic)


def test_boundary_tie_goes_to_h2():
    b, _ = P.discovery_boundary("2024-09-06T08:00:00+00:00",
                                "2024-09-06T09:00:00+00:00")
    assert P.assign_half("2024-09-06T08:30:00+00:00", b) == "H2"  # boundary trade
    assert P.assign_half("2024-09-06T08:29:59+00:00", b) == "H1"
    assert P.assign_half("2024-09-06T08:30:01+00:00", b) == "H2"


def test_inverted_span_refused():
    with pytest.raises(P.PartitionError, match="inverted"):
        P.discovery_boundary("2024-09-06T09:00:00+00:00",
                             "2024-09-06T08:00:00+00:00")


# ---------------------------------------------------------------------------
# discovery units (family-pool grouping, per-cell records from header)
# ---------------------------------------------------------------------------
def test_discovery_units_family_pool_groups_cells_and_reads_header():
    rows = [_row(i, "dc-rsi@IS", "dc-rsi", "IS",
                 f"2024-09-06T0{i}:00:00+00:00", f"2024-09-06T0{i}:30:00+00:00")
            for i in range(4)]
    rows += [_row(10 + i, "dc-rsi@OOS", "dc-rsi", "OOS",
                  f"2024-09-07T0{i}:00:00+00:00", f"2024-09-07T0{i}:30:00+00:00")
             for i in range(3)]
    header = _header({
        "dc-rsi@IS": {"trades_sha256": "sha-is", "gate_source": "cycle-005 precedent"},
        "dc-rsi@OOS": {"trades_sha256": "sha-oos", "gate_source": "cycle-005 precedent"},
    })
    units = P.discovery_units(rows, header, cohort_mode="family-pool")
    assert len(units) == 1
    u = units[0]
    assert u["cohort"] == "dc-rsi" and u["n"] == 7
    # cohort span is the conservative union across its cells
    assert u["span"] == ["2024-09-06T00:00:00+00:00", "2024-09-07T02:30:00+00:00"]
    cells = {c["cell"]: c for c in u["cells"]}
    assert set(cells) == {"dc-rsi@IS", "dc-rsi@OOS"}
    assert cells["dc-rsi@IS"]["trades_sha256"] == "sha-is"
    assert cells["dc-rsi@IS"]["gate_source"].startswith("cycle-005")
    assert cells["dc-rsi@IS"]["window"] == "IS"


def test_discovery_units_cell_absent_from_header_is_loud():
    rows = [_row(0, "zz@IS", "zz", "IS", "2024-09-06T08:00:00+00:00",
                 "2024-09-06T08:30:00+00:00")]
    with pytest.raises(P.PartitionError, match="cells manifest"):
        P.discovery_units(rows, _header({}))


def test_discovery_modes_cell_and_symbol():
    mk = lambda i, cell, fam: _row(i, cell, fam, "IS",
                                   f"2024-09-06T0{i}:00:00+00:00",
                                   f"2024-09-06T0{i}:30:00+00:00")
    rows = [mk(1, "dc-rsi@IS", "dc-rsi"), mk(2, "dc-rsi@OOS", "dc-rsi")]
    header = _header({c: {"trades_sha256": "s", "gate_source": "g"}
                      for c in ("dc-rsi@IS", "dc-rsi@OOS")})
    assert [u["cohort"] for u in P.discovery_units(rows, header, "cell")] == \
        ["dc-rsi@IS", "dc-rsi@OOS"]
    assert [u["cohort"] for u in P.discovery_units(rows, header, "symbol")] == ["XAUUSD"]
    with pytest.raises(P.PartitionError, match="cohort_mode"):
        P.discovery_units(rows, header, "nonsense")


# ---------------------------------------------------------------------------
# registry: append-only + hash immutability + disjointness
# ---------------------------------------------------------------------------
def _registry_with_one_record(tmp_path: Path) -> tuple[Path, dict]:
    rows = [_row(i, "dc-rsi@IS", "dc-rsi", "IS",
                 f"2024-09-06T0{i}:00:00+00:00", f"2024-09-06T0{i}:30:00+00:00")
            for i in range(2)]
    header = _header({"dc-rsi@IS": {"trades_sha256": "sha", "gate_source": "g"}})
    unit = P.discovery_units(rows, header)[0]
    reg = P.empty_registry()
    P.record_discovery(reg, unit, "batch-1")
    return tmp_path / "partition_registry.json", reg


def test_registry_roundtrip_and_verify(tmp_path):
    path, reg = _registry_with_one_record(tmp_path)
    P.save_registry(reg, path)
    loaded = P.load_registry(path)
    assert loaded["schema"] == P.REGISTRY_SCHEMA
    assert len(loaded["records"]) == 1
    P.verify_registry(loaded)  # no raise


def test_registry_mutation_attempt_fails_loudly(tmp_path):
    """spec §8: partition immutability — a mutation attempt FAILS."""
    path, reg = _registry_with_one_record(tmp_path)
    P.save_registry(reg, path)
    loaded = P.load_registry(path)
    loaded["records"][0]["n"] += 1  # silent tampering (in memory)
    with pytest.raises(P.PartitionError, match="FAILED its content hash"):
        P.verify_registry(loaded)
    # persisting the tampered payload then loading must ALSO fail loudly
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(loaded))
    with pytest.raises(P.PartitionError, match="FAILED its content hash"):
        P.load_registry(tampered)  # verification runs on load too


def test_record_discovery_is_append_only_idempotent():
    rows = [_row(i, "dc-rsi@IS", "dc-rsi", "IS",
                 f"2024-09-06T0{i}:00:00+00:00", f"2024-09-06T0{i}:30:00+00:00")
            for i in range(2)]
    header = _header({"dc-rsi@IS": {"trades_sha256": "sha", "gate_source": "g"}})
    unit = P.discovery_units(rows, header)[0]
    reg = P.empty_registry()
    P.record_discovery(reg, unit, "batch-1")
    P.record_discovery(reg, unit, "batch-1")  # identical re-record: no-op
    assert len(reg["records"]) == 1


def test_evaluation_conflicts_detect_overlap_and_name_the_span(tmp_path):
    path, reg = _registry_with_one_record(tmp_path)
    P.save_registry(reg, path)
    loaded = P.load_registry(path)
    # recorded span = [2024-09-06T00:00, 2024-09-06T01:30] (2 rows)
    hits = P.evaluation_conflicts(loaded, ("2024-09-06T00:10:00+00:00",
                                           "2024-09-06T00:20:00+00:00"))
    assert hits
    assert any(h["cohort"] == "dc-rsi" and h["cell"] == "dc-rsi@IS" for h in hits)
    # disjoint AFTER the span -> clean
    assert P.evaluation_conflicts(loaded, ("2024-09-08T00:00:00+00:00",
                                           "2024-09-09T00:00:00+00:00")) == []
    # inclusive edges: a window touching the span end IS a conflict (conservative)
    assert P.evaluation_conflicts(loaded, ("2024-09-06T01:30:00+00:00",
                                           "2024-09-06T02:00:00+00:00"))
    with pytest.raises(P.PartitionError, match="inverted"):
        P.evaluation_conflicts(loaded, ("2024-09-09T00:00:00+00:00",
                                        "2024-09-08T00:00:00+00:00"))


def test_evaluation_source_q3_policy():
    P.check_evaluation_source("b0-exactly-replayable")
    P.check_evaluation_source("live-emitted")
    with pytest.raises(P.PartitionError, match="approximate"):
        P.check_evaluation_source("b0-approximate")
    with pytest.raises(P.PartitionError, match="admissible"):
        P.check_evaluation_source("gut-feeling")


def test_registry_wrong_schema_refuses(tmp_path):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"schema": "something-else", "records": []}))
    with pytest.raises(P.PartitionError, match="foreign registry"):
        P.load_registry(path)
