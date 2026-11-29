"""B3 conversion clauses (m2 of card 0be893a9): C1..C6 boundaries, verdict
classification, HALT classes (partition overlap, floor drift, lock violation),
paired-comparison body shape (design §7, §9, §11 red-side proofs)."""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import conversion as CV  # noqa: E402
from rsi_v2 import eligibility as E  # noqa: E402
from rsi_v2 import partitions as P  # noqa: E402

from tests.unit.rsi_v2.test_eligibility import (  # noqa: E402
    EVAL_WINDOW,
    _eval_row,
    _make_lock,
)
from tests.unit.rsi_v2.test_filterlab import _hypothesis  # noqa: E402

STACK = {"stack_id": "unit-stack-0001", "direction": "loser",
         "predicates": [{"feature": "entry_hour", "op": "==", "value": 2}]}


def _eval_rows(before_a=-0.6, kept=0.5, n_before=30, n_after=30,
               cell="zz@live-A"):
    """Evaluation population: n_before losers at hour 2 (removed by STACK),
    n_after keepers at hour 8 → before mean, after mean = kept."""
    rows, i = [], 0
    for _ in range(n_before):
        rows.append(_eval_row(i, cell, hour=2, outcome=before_a,
                              entry="2025-01-10T02:15:00+00:00"))
        i += 1
    for _ in range(n_after):
        rows.append(_eval_row(i, cell, hour=8, outcome=kept,
                              entry="2025-01-11T08:15:00+00:00"))
        i += 1
    return rows


def _scenario(tmp_path, rows, *, cells=("zz@live-A",)):
    from tests.unit.rsi_v2.test_eligibility import _full_rows

    discovery = [r for r in _full_rows() if r["cell_id"] == "zz@IS"]
    s = _make_lock(tmp_path, rows=discovery + list(rows),
                   hypothesis=_hypothesis(rows_for_eval=EVAL_WINDOW,
                                          cells=cells))
    return s


def _evaluate(s, tmp_path, *, stack=STACK, rr_floor_hash="unit-floor-hash"):
    return CV.evaluate(tft_dir=s["tft_dir"], hypothesis=s["hypothesis"],
                       lock=s["lock"], lock_path=s["lock_path"], stack=stack,
                       registry_path=s["registry_path"],
                       rr_floor_hash=rr_floor_hash)


# ---------------------------------------------------------------------------
# CONVERTED — every clause passes
# ---------------------------------------------------------------------------
def test_converted_attempt_all_clauses_pass(tmp_path):
    rows = _eval_rows(before_a=-0.6, kept=0.5)  # before −0.05 → after +0.5
    s = _scenario(tmp_path, rows)
    attempt = _evaluate(s, tmp_path)
    assert attempt["verdict"] == "CONVERTED"
    assert attempt["failure_reason"] is None
    assert set(attempt["clauses"]) == set(CV.CLAUSE_KEYS)
    assert all(v == "PASS" for v in attempt["clauses"].values())
    paired = attempt["paired_comparison"]
    assert set(paired) == {"cell_set", "before", "after", "delta_r",
                           "after_subset_of_before", "h1_h2_disclosure"}
    assert paired["cell_set"] == ["zz@live-A"]
    assert paired["before"]["n"] == 60 and paired["after"]["n"] == 30
    assert paired["after_subset_of_before"] is True
    assert paired["before"]["mean_r"] == pytest.approx(-0.05, abs=1e-6)
    assert paired["delta_r"] == pytest.approx(0.55, abs=1e-6)


# ---------------------------------------------------------------------------
# clause boundaries (design §11 / spec §9 L144)
# ---------------------------------------------------------------------------
def test_c3_boundary_delta_exactly_point_ten_converts(tmp_path):
    rows = _eval_rows(before_a=-0.15, kept=0.05)  # delta exactly +0.10R
    s = _scenario(tmp_path, rows)
    attempt = _evaluate(s, tmp_path)
    assert attempt["paired_comparison"]["delta_r"] == pytest.approx(0.10, abs=1e-9)
    assert attempt["clauses"]["C3_min_effect_delta_ge_0_10R"] == "PASS"
    assert attempt["verdict"] == "CONVERTED"  # inclusive at exactly +0.10R


def test_c3_below_floor_not_converted(tmp_path):
    rows = _eval_rows(before_a=-0.14, kept=0.05)  # delta exactly +0.09R
    s = _scenario(tmp_path, rows)
    attempt = _evaluate(s, tmp_path)
    assert attempt["clauses"]["C3_min_effect_delta_ge_0_10R"] == "FAIL"
    assert attempt["clauses"]["C2_flip_negative_to_positive"] == "PASS"  # still flips
    assert attempt["verdict"] == "NOT-CONVERTED"
    assert attempt["failure_reason"].startswith("C3 delta")


def test_c2_no_flip_not_converted(tmp_path):
    rows = _eval_rows(before_a=-0.6, kept=-0.02)  # stays negative (§11 example)
    s = _scenario(tmp_path, rows)
    attempt = _evaluate(s, tmp_path)
    assert attempt["clauses"]["C2_flip_negative_to_positive"] == "FAIL"
    assert attempt["clauses"]["C3_min_effect_delta_ge_0_10R"] == "PASS"
    assert attempt["verdict"] == "NOT-CONVERTED"
    assert attempt["failure_reason"].startswith("C2 no flip")


def test_c4_boundary_29_vs_30(tmp_path):
    rows = _eval_rows(n_before=30, n_after=29)  # n_after 29 → below minimum
    s = _scenario(tmp_path, rows)
    attempt = _evaluate(s, tmp_path)
    assert attempt["clauses"]["C4_oos_trades_ge_30"] == "FAIL"
    assert "n_after 29" in attempt["failure_reason"]
    assert attempt["verdict"] == "NOT-CONVERTED"


def test_c4_thin_baseline_not_converted(tmp_path):
    rows = _eval_rows(n_before=14, n_after=15)  # whole before side = 29 < 30
    s = _scenario(tmp_path, rows)
    attempt = _evaluate(s, tmp_path)
    assert attempt["clauses"]["C4_oos_trades_ge_30"] == "FAIL"
    assert attempt["failure_reason"].startswith("C4 thin baseline")
    assert attempt["paired_comparison"]["before"]["n"] == 29
    assert attempt["verdict"] == "NOT-CONVERTED"


def test_c2_boundary_means_at_zero_do_not_convert(tmp_path):
    """C2 is STRICT: before == 0 or after == 0 is NOT a flip."""
    rows = _eval_rows(before_a=-0.5, kept=0.0)
    rows = [r for r in rows]  # before: (30*-0.5 + 30*0)/60 = -0.25; after 0.0
    s = _scenario(tmp_path, rows)
    attempt = _evaluate(s, tmp_path)
    assert attempt["clauses"]["C2_flip_negative_to_positive"] == "FAIL"
    assert attempt["verdict"] == "NOT-CONVERTED"


# ---------------------------------------------------------------------------
# C1 paired same-cell
# ---------------------------------------------------------------------------
def test_c1_unpaired_when_a_cell_is_emptied(tmp_path):
    """A stack that empties one whole cell breaks cell-set equality →
    NOT-CONVERTED (unpaired) — recorded mortality, never dropped."""
    rows = _eval_rows()
    other = []
    i = 0
    for _ in range(15):
        other.append(_eval_row(100 + i, "zz@live-B", hour=3, outcome=-0.2,
                               session="ny",
                               entry="2025-01-12T03:15:00+00:00"))
        i += 1
    for _ in range(15):
        other.append(_eval_row(100 + i, "zz@live-B", hour=8, outcome=0.3,
                               session="ny",
                               entry="2025-01-13T08:15:00+00:00"))
        i += 1
    s = _scenario(tmp_path, rows + other,
                  cells=("zz@live-A", "zz@live-B"))
    stack = {"stack_id": "unit-stack-empty-b", "direction": "loser",
             "predicates": [{"feature": "session", "op": "==", "value": "ny"}]}
    attempt = _evaluate(s, tmp_path, stack=stack)
    assert attempt["clauses"]["C1_paired_same_cell"] == "FAIL"
    assert attempt["failure_reason"].startswith("C1 cell sets differ")
    assert attempt["paired_comparison"]["after"]["n"] == 60  # live-A intact
    assert attempt["verdict"] == "NOT-CONVERTED"


# ---------------------------------------------------------------------------
# HALT classes: C5 floors, C6 lock, §5 partition overlap
# ---------------------------------------------------------------------------
def test_c5_floor_drift_halts(tmp_path):
    rows = _eval_rows()
    s = _scenario(tmp_path, rows)
    with pytest.raises(CV.FloorDriftError, match="R:R floor hash changed"):
        _evaluate(s, tmp_path, rr_floor_hash="drifted-floor-hash")


def test_c6_lock_violation_halts(tmp_path):
    rows = _eval_rows()
    s = _scenario(tmp_path, rows)
    rows_path = s["tft_dir"] / "tft_trade_v1.jsonl"
    lines = [ln for ln in rows_path.read_text(encoding="utf-8").splitlines() if ln]
    lines[-1] = lines[-1].replace('"outcome_r": 0.5,', '"outcome_r": 4.4,', 1)
    rows_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(E.EligibilityLockError):
        _evaluate(s, tmp_path)


def test_partition_overlap_halts_with_named_span(tmp_path):
    """§5 conversion-side gate: a registry span overlapping the locked
    evaluation window → PartitionError naming the span (red-side proof)."""
    rows = _eval_rows()
    s = _scenario(tmp_path, rows)
    reg = json.load(open(s["registry_path"], encoding="utf-8"))
    import hashlib as _h

    intruder = {
        "batch_id": "overlap-batch", "cohort": "zz", "cohort_mode": "family-pool",
        "span": ["2025-01-05T00:00:00+00:00", "2025-01-15T00:00:00+00:00"],
        "boundary_ts": "2025-01-10T00:00:00+00:00", "n": 5,
        "cells": [{"cell": "zz@live-A", "window": "live",
                   "span": ["2025-01-05T00:00:00+00:00",
                            "2025-01-15T00:00:00+00:00"],
                   "n": 5, "n_h1": 3, "n_h2": 2,
                   "boundary_ts": "2025-01-10T00:00:00+00:00",
                   "trades_sha256": "x", "gate_source": "x"}],
    }
    body = {k: intruder[k] for k in ("batch_id", "cohort", "cohort_mode",
                                     "span", "boundary_ts", "n", "cells")}
    intruder["record_sha256"] = _h.sha256(
        json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
    reg["records"].append(intruder)
    with open(s["registry_path"], "w", encoding="utf-8") as fh:
        fh.write(json.dumps(reg, indent=2, sort_keys=True) + "\n")
    with pytest.raises(P.PartitionError, match="overlap-batch"):
        _evaluate(s, tmp_path)


# ---------------------------------------------------------------------------
# halves disclosure (diagnostic only)
# ---------------------------------------------------------------------------
def test_h1_h2_disclosure_present(tmp_path):
    rows = _eval_rows()
    s = _scenario(tmp_path, rows)
    attempt = _evaluate(s, tmp_path)
    disc = attempt["paired_comparison"]["h1_h2_disclosure"]
    assert set(disc) == {"before", "after"}
    for flag in disc.values():
        assert flag in ("stable", "unstable", "insufficient-halves")


# ---------------------------------------------------------------------------
# gross expectancy reported alongside (Q1)
# ---------------------------------------------------------------------------
def test_gross_expectancy_recorded_alongside(tmp_path):
    rows = _eval_rows()
    for r in rows:  # decouple gross from net on a few rows
        if r["outcome_r"] == 0.5:
            r["outcome_r_gross"] = 0.7
    s = _scenario(tmp_path, rows)
    attempt = _evaluate(s, tmp_path)
    paired = attempt["paired_comparison"]
    assert paired["before"]["mean_r_gross"] != paired["before"]["mean_r"]
    assert paired["after"]["mean_r_gross"] != paired["after"]["mean_r"]
