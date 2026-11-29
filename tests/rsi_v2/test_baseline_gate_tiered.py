#!/usr/bin/env python3
"""Tiered baseline-gate compare (card 13068b42 AC1/AC4, owner A+D
2026-11-27). Pins the validated checklist assertions:

  * legacy_exact_compare_unchanged  — no declarations → 0-tolerance
    contract, byte-for-byte the v1 behavior (IS cells, cycle-003 source);
  * is_cells_stay_bit_exact         — tiered:false declarations never
    open a tolerance on IS;
  * hash_clean_tier                 — equal trade-set hash: ULP-tolerant
    floats, exact counts, any larger drift REDs;
  * declared_growth_tier            — real corpus-freeze shape (the
    observed 11-26 dc-rsi@OOS delta) GREENs only inside every declared
    band: trade growth, append-only prefix proof, metric bands, declared
    window; each breached band REDs by name;
  * fail_closed_declarations        — malformed declarations raise, never
    silently widen a band;
  * runner_rows_carry_tier          — ledger verdict rows carry the tier,
    checks, and trade-set evidence (auditability).

Fixture numbers are the REAL observed deltas from
runs/cycle-20261126-0641 (dc-rsi@OOS +1 trade / +8 bars / 4th-decimal
drift; sq-vol@OOS 1-ULP float flips) — the gate is tested against the
exact shapes it must absorb. Pure functions only: no replay, no market
source, no ledger side effects beyond the explicit runner-row test's
tmp_path ledger.
"""

from __future__ import annotations

import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import anchor_regression as AR  # noqa: E402
from rsi_v2 import cycle_runner as CR  # noqa: E402

NOW = datetime(2025, 6, 1, 9, 0, 0, tzinfo=timezone.utc)

#: declared bands (grounded: observed freeze delta +8 bars / +1 trade /
#: 1-ULP flips / expR drift 2.5e-4 per appended trade; band = 2x the
#: observed growth, 4x the observed metric drift — re-declared at each
#: corpus freeze).
DECLS = {
    "tiered": True,
    "window": {"max_window_growth_bars": 16},
    "growth": {"max_new_trades": 2},
    "metric_tolerance": {"max_ulps": 4},
    "growth_metric_bands": {"expectancy_r_abs": 1e-3,
                            "profit_factor_abs": 1e-3},
}

#: the REAL recorded dc-rsi@OOS baseline (cycle-003 review) and its REAL
#: replayed shape at the 11-26 freeze (+1 trade, +8 bars).
DC_REC = {"n_trades": 1269, "expectancy_r": -0.44572498029944824,
          "profit_factor": 0.40002651816494317, "bars_used": 13568}
DC_REP = {"n_trades": 1270, "expectancy_r": -0.44547244094488186,
          "profit_factor": 0.3999734853506563, "bars_used": 13576}

#: the REAL sq-vol@OOS ULP flips (1e-16, last binary digit).
SQ_REC = {"n_trades": 223, "expectancy_r": -0.39854260089686094,
          "profit_factor": 0.443661971830986, "bars_used": 13568}
SQ_REP = {"n_trades": 223, "expectancy_r": -0.3985426008968609,
          "profit_factor": 0.4436619718309861, "bars_used": 13568}


def _rows(n: int, mutate_idx: int | None = None) -> list[dict]:
    """Deterministic per-trade rows (the prefix-hash fixture substrate)."""
    rows = [{"trade_id": f"t{i:05d}",
             "entry_ts": f"2026-04-01T{i % 24:02d}:{(i % 4) * 15:02d}:00+00:00",
             "outcome_r": -0.4 + (i % 7) * 0.01,
             "side": "long", "symbol": "BTCUSD"}
            for i in range(n)]
    if mutate_idx is not None:
        rows[mutate_idx] = dict(rows[mutate_idx], outcome_r=9.5)
    return rows


def _tiered_recorded(rec: dict, *, rows_n: int, decls: dict | None = DECLS,
                     prefix_rows: list[dict] | None = None,
                     sha: str = "rec-sha") -> dict:
    base = {k: rec[k] for k in AR.GATE_METRICS}
    base.update({
        "trades_sha256": sha,
        "prefix_trades_sha256": AR.prefix_trades_sha256(
            prefix_rows if prefix_rows is not None else _rows(rows_n),
            rows_n),
        "declarations": decls,
    })
    return base


def _tiered_replayed(rep: dict, *, rows: list[dict], prefix_k: int,
                     sha: str = "rep-sha") -> dict:
    out = {k: rep[k] for k in AR.GATE_METRICS}
    out.update({
        "trades_sha256": sha,
        "prefix_trades_sha256": AR.prefix_trades_sha256(rows, prefix_k),
    })
    return out


# ---------------------------------------------------------------------------
# legacy exact compare unchanged (IS cells + cycle-003 source)
# ---------------------------------------------------------------------------
def test_legacy_exact_compare_unchanged():
    rec = {"n_trades": 5, "expectancy_r": -0.5, "profit_factor": 0.4,
           "bars_used": 100}
    green = AR.compare_cell("fam@IS", rec, dict(rec))
    assert green["match_all"] is True and green["verdict"] == "green"
    assert green["deltas"] == {} and "tier" not in green
    # smallest representable float divergence still REDs without
    # declarations — the 0-tolerance contract is untouched
    flip = dict(rec, expectancy_r=math.nextafter(rec["expectancy_r"],
                                                 math.inf))
    red = AR.compare_cell("fam@IS", rec, flip)
    assert red["match_all"] is False and red["verdict"] == "red"
    assert set(red["deltas"]) == {"expectancy_r"}


def test_is_cells_stay_bit_exact_despite_tiered_neighbors():
    """tiered:false declarations (an IS row in a v2 manifest) never open
    a tolerance: a 1-ULP flip REDs even with hashes present."""
    is_decls = {"tiered": False, "window": {"max_window_growth_bars": 0},
                "growth": {"max_new_trades": 0},
                "metric_tolerance": {"max_ulps": 4},
                "growth_metric_bands": {"expectancy_r_abs": 1e-3,
                                        "profit_factor_abs": 1e-3}}
    rec = _tiered_recorded({"n_trades": 3476, "expectancy_r": -0.25,
                            "profit_factor": 0.6, "bars_used": 36350},
                           rows_n=3476, decls=is_decls)
    rep = dict(rec, expectancy_r=math.nextafter(-0.25, math.inf))
    verdict = AR.compare_cell("dc-rsi@IS", rec, rep)
    assert verdict["match_all"] is False and "tier" not in verdict
    assert set(verdict["deltas"]) == {"expectancy_r"}


# ---------------------------------------------------------------------------
# hash-clean tier
# ---------------------------------------------------------------------------
def test_hash_clean_ulp_tolerance_green():
    """Equal trade-set hash + the REAL sq-vol 1-ULP flips → green."""
    rec = _tiered_recorded(SQ_REC, rows_n=223, sha="same-sha")
    rep = dict({k: SQ_REP[k] for k in AR.GATE_METRICS},
               trades_sha256="same-sha",
               prefix_trades_sha256=rec["prefix_trades_sha256"])
    v = AR.compare_cell("sq-vol@OOS", rec, rep)
    assert v["tier"] == "hash-clean"
    assert v["match_all"] is True and v["verdict"] == "green"


def test_hash_clean_beyond_ulp_reds():
    rec = _tiered_recorded(SQ_REC, rows_n=223, sha="same-sha")
    # 5 ULPs on expectancy_r (declared max 4)
    drifted = rec["expectancy_r"]
    for _ in range(5):
        drifted = math.nextafter(drifted, math.inf)
    rep = dict({k: SQ_REC[k] for k in AR.GATE_METRICS},
               expectancy_r=drifted, trades_sha256="same-sha",
               prefix_trades_sha256=rec["prefix_trades_sha256"])
    v = AR.compare_cell("sq-vol@OOS", rec, rep)
    assert v["tier"] == "hash-clean" and v["match_all"] is False
    assert set(v["deltas"]) == {"expectancy_r"}


def test_hash_clean_count_and_prefix_are_exact():
    """Hash equality pins the trade set: a count drift REDs even though
    it sits inside the declared growth band (the band is the declared-
    growth tier's axis, not the hash-clean tier's)."""
    rec = _tiered_recorded(SQ_REC, rows_n=223, sha="same-sha")
    rep = dict({k: SQ_REC[k] for k in AR.GATE_METRICS}, n_trades=224,
               trades_sha256="same-sha",
               prefix_trades_sha256=rec["prefix_trades_sha256"])
    v = AR.compare_cell("sq-vol@OOS", rec, rep)
    assert v["tier"] == "hash-clean" and v["match_all"] is False
    assert set(v["deltas"]) == {"n_trades"}


# ---------------------------------------------------------------------------
# declared-growth tier (the REAL corpus-freeze shape)
# ---------------------------------------------------------------------------
def test_declared_growth_green_on_real_freeze_shape():
    """The REAL 11-26 dc-rsi@OOS delta (+1 trade appended, +8 bars,
    4th-decimal metric drift) GREENs inside every declared band."""
    clean, appended = _rows(1269), _rows(1270)
    rec = _tiered_recorded(DC_REC, rows_n=1269, prefix_rows=clean)
    rep = _tiered_replayed(DC_REP, rows=appended, prefix_k=1269)
    v = AR.compare_cell("dc-rsi@OOS", rec, rep)
    assert v["tier"] == "declared-growth"
    assert v["checks"] == {"trade_growth_band": True,
                           "trade_set_prefix": True,
                           "expectancy_r": True, "profit_factor": True,
                           "bars_within_declared_window": True}
    assert v["match_all"] is True and v["verdict"] == "green"
    assert v["deltas"] == {}


def test_declared_growth_trade_beyond_band_reds():
    clean, grown = _rows(1269), _rows(1272)
    rec = _tiered_recorded(DC_REC, rows_n=1269, prefix_rows=clean)
    rep = _tiered_replayed(dict(DC_REP, n_trades=1272),
                           rows=grown, prefix_k=1269)
    v = AR.compare_cell("dc-rsi@OOS", rec, rep)
    assert v["match_all"] is False
    assert "trade_growth_band" in v["deltas"]
    assert v["deltas"]["trade_growth_band"]["band"] == 2


def test_declared_growth_trade_shrink_reds():
    clean, shrunk = _rows(1269), _rows(1268)
    rec = _tiered_recorded(DC_REC, rows_n=1269, prefix_rows=clean)
    rep = _tiered_replayed(dict(DC_REP, n_trades=1268),
                           rows=shrunk, prefix_k=1269)
    v = AR.compare_cell("dc-rsi@OOS", rec, rep)
    assert v["match_all"] is False
    assert v["checks"]["trade_growth_band"] is False
    assert v["checks"]["trade_set_prefix"] is False  # 1268 < 1269 rows


def test_declared_growth_modified_history_reds_even_in_band():
    """A REWRITTEN historical trade: count unchanged (delta 0, in band),
    metric drift within band — but the append-only prefix proof fails.
    The prefix is decisive; this is the anti-mask property."""
    clean = _rows(1269)
    rewritten = _rows(1270, mutate_idx=500)  # inside the recorded prefix
    rec = _tiered_recorded(DC_REC, rows_n=1269, prefix_rows=clean)
    rep = _tiered_replayed(dict(DC_REP, n_trades=1269,
                                expectancy_r=DC_REC["expectancy_r"] + 1e-4),
                           rows=rewritten, prefix_k=1269)
    v = AR.compare_cell("dc-rsi@OOS", rec, rep)
    assert v["tier"] == "declared-growth"
    assert v["checks"]["trade_growth_band"] is True
    assert v["checks"]["expectancy_r"] is True
    assert v["checks"]["trade_set_prefix"] is False
    assert v["match_all"] is False
    assert set(v["deltas"]) == {"trade_set_prefix"}


def test_declared_growth_bars_beyond_declaration_reds_both_ways():
    clean, appended = _rows(1269), _rows(1270)
    rec = _tiered_recorded(DC_REC, rows_n=1269, prefix_rows=clean)
    # growth beyond the declared window (+32 > 16)
    rep = _tiered_replayed(dict(DC_REP, bars_used=13600),
                           rows=appended, prefix_k=1269)
    v = AR.compare_cell("dc-rsi@OOS", rec, rep)
    assert v["checks"]["bars_within_declared_window"] is False
    assert v["deltas"]["bars_within_declared_window"][
        "max_window_growth_bars"] == 16
    # window shrink is equally unexplained
    rep_shrunk = _tiered_replayed(dict(DC_REP, bars_used=13567),
                                  rows=appended, prefix_k=1269)
    v2 = AR.compare_cell("dc-rsi@OOS", rec, rep_shrunk)
    assert v2["checks"]["bars_within_declared_window"] is False


def test_declared_growth_metric_drift_beyond_band_reds():
    clean, appended = _rows(1269), _rows(1270)
    rec = _tiered_recorded(DC_REC, rows_n=1269, prefix_rows=clean)
    rep = _tiered_replayed(dict(DC_REP,
                                expectancy_r=DC_REC["expectancy_r"] - 5e-3),
                           rows=appended, prefix_k=1269)
    v = AR.compare_cell("dc-rsi@OOS", rec, rep)
    assert v["checks"]["trade_growth_band"] is True
    assert v["checks"]["trade_set_prefix"] is True
    assert v["checks"]["expectancy_r"] is False
    assert v["match_all"] is False
    assert set(v["deltas"]) == {"expectancy_r"}


# ---------------------------------------------------------------------------
# prefix-hash + ULP mechanics
# ---------------------------------------------------------------------------
def test_prefix_hash_growth_invariant_and_sensitivity():
    rows = _rows(50)
    k50 = AR.prefix_trades_sha256(rows, 50)
    # appending row 51 does NOT move the first-50 prefix
    grown = rows + [{"trade_id": "t00050", "entry_ts": "x", "outcome_r": 1.0}]
    assert AR.prefix_trades_sha256(grown, 50) == k50
    # but rewriting row 10 does
    mutated = _rows(51, mutate_idx=10)
    assert AR.prefix_trades_sha256(mutated, 50) != k50
    # and k is part of the definition (different k → different digest)
    assert AR.prefix_trades_sha256(grown, 51) != k50


def test_floats_within_semantics():
    a, b = 0.4, 0.40002651816494317
    assert AR.floats_within(a, a, 0) is True
    one_ulp = math.nextafter(a, math.inf)
    assert AR.floats_within(one_ulp, a, 1) is True
    assert AR.floats_within(one_ulp, a, 0) is False
    # non-float operands fall back to the exact canonical contract
    assert AR.floats_within(5, 5, 4) is True
    assert AR.floats_within(5, 5.0, 4) is False  # int vs float: not equal
    assert AR.floats_within(None, None, 4) is True
    assert AR.floats_within(None, 0.0, 4) is False


def test_malformed_declarations_fail_closed():
    rec = _tiered_recorded(DC_REC, rows_n=1269)
    rep = _tiered_replayed(DC_REP, rows=_rows(1270), prefix_k=1269)
    for bad in (
        {"tiered": True},  # missing every band
        dict(DECLS, growth={"max_new_trades": -1}),  # negative band
        dict(DECLS, metric_tolerance={"max_ulps": "4"}),  # non-int
        dict(DECLS, growth_metric_bands={"expectancy_r_abs": 0,
                                         "profit_factor_abs": 1e-3}),
        dict(DECLS, window={}),  # missing growth bars
    ):
        with pytest.raises(ValueError, match="dc-rsi@OOS"):
            AR.compare_cell("dc-rsi@OOS", dict(rec, declarations=bad), rep)


def test_non_boolean_tiered_value_stays_strict_legacy():
    """A truthy-but-non-boolean ``tiered`` value is not tiered intent:
    the cell lands on the STRICTER 0-tolerance legacy path (fail-closed
    in the tight direction — no raise, no tolerance)."""
    rec = _tiered_recorded(DC_REC, rows_n=1269,
                           decls={"tiered": "yes"})
    rep = _tiered_replayed(DC_REP, rows=_rows(1270), prefix_k=1269)
    v = AR.compare_cell("dc-rsi@OOS", rec, rep)
    assert "tier" not in v and v["match_all"] is False
    assert set(v["deltas"]) == {"n_trades", "expectancy_r",
                                "profit_factor", "bars_used"}


# ---------------------------------------------------------------------------
# full-gate evaluation + runner row wiring
# ---------------------------------------------------------------------------
def _full_cells(*, red_cell: str | None = None) -> dict:
    """All 8 anchor cells: IS exact-green, OOS tiered. Optionally REDs
    one named cell with a beyond-band trade delta."""
    cells = {}
    for fam in ("dc-rsi", "kz-adx", "sq-vol", "lbo"):
        is_rec = {"n_trades": 10, "expectancy_r": -0.25,
                  "profit_factor": 0.6, "bars_used": 36350}
        cells[f"{fam}@IS"] = (is_rec, dict(is_rec))
        clean, appended = _rows(1269), _rows(1270)
        rec = _tiered_recorded(DC_REC, rows_n=1269, prefix_rows=clean)
        rep = _tiered_replayed(DC_REP, rows=appended, prefix_k=1269)
        if red_cell == f"{fam}@OOS":
            rep = dict(rep, n_trades=DC_REC["n_trades"] + 9,
                       prefix_trades_sha256="unmatched")
        cells[f"{fam}@OOS"] = (rec, rep)
    return cells


def test_evaluate_baseline_gate_tiered_green_and_tolerance_note():
    gate = AR.evaluate_baseline_gate(
        _full_cells(), lineage_digest=AR.HOST_RUN_DIGEST,
        lineage_basis="host-side replay; basis carries rin-verify lineage")
    assert gate["schema"] == AR.GATE_SCHEMA
    assert gate["verdict"] == "GREEN"
    assert "tiered" in gate["tolerance"]
    oos = [c for c in gate["cells"] if c.get("tier") == "declared-growth"]
    assert len(oos) == 4
    assert all("tier" not in c for c in gate["cells"]
               if c["cell_id"].endswith("@IS"))
    assert "defect_card_instruction" not in gate


def test_evaluate_baseline_gate_tiered_red_names_cell():
    gate = AR.evaluate_baseline_gate(
        _full_cells(red_cell="kz-adx@OOS"),
        lineage_digest=AR.HOST_RUN_DIGEST,
        lineage_basis="host-side replay; basis carries rin-verify lineage")
    assert gate["verdict"] == "RED"
    red = [c for c in gate["cells"] if c["verdict"] == "red"]
    assert [c["cell_id"] for c in red] == ["kz-adx@OOS"]
    assert gate["defect_card_instruction"] == AR.DEFECT_CARD_INSTRUCTION


def test_runner_verdict_rows_carry_tier_and_trade_set(tmp_path):
    def gate_fn():
        return AR.evaluate_baseline_gate(
            _full_cells(), lineage_digest=AR.HOST_RUN_DIGEST,
            lineage_basis="host-side replay; basis carries rin-verify "
                          "lineage")
    ledger = tmp_path / "cycle-ledger.jsonl"
    report = CR.execute_baseline_gate(
        baseline_gate_fn=gate_fn, cycle_ledger_path=ledger,
        out_dir=tmp_path / "ws", run_id="tiered-n001",
        prior_feed_quality=None, now=NOW)
    assert report["verdict"] == "GREEN"
    rows = CR.read_ledger(ledger)
    verdicts = [r for r in rows if r["kind"] == CR.KIND_GATE]
    assert len(verdicts) == 8
    tiered = [r for r in verdicts if r["tier"] == "declared-growth"]
    assert len(tiered) == 4
    for row in tiered:
        assert row["checks"]["trade_set_prefix"] is True
        assert row["trade_set"]["recorded_prefix_sha256"] == \
            row["trade_set"]["replayed_prefix_sha256"]
    assert CR.cycle_rows(rows) == []  # no ordinal consumed by a gate run
