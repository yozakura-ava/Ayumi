"""Null-calibration tests (B2-2, design §6; RSI2-14 + spec §9 property tests).

Seeded, deterministic property tests:
* planted NULLS are rejected at the expected rate (family-wise pass rate
  roughly alpha — honest correction, not a rubber stamp);
* a planted EFFECT survives the whole-batch max-T correction;
* quarantine lists calibration failures with the reason (reask input);
* p_exact matches a hand-computable enumeration;
* determinism: same seed -> identical p-values (NFR-1);
* production floor: run() refuses n_perm < 1000; run_fixture() refuses the
  reverse (the CLI pins >= 10000).
"""

import sys
from math import comb
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import calibration as CAL  # noqa: E402
from rsi_v2 import mining as M  # noqa: E402
from rsi_v2.features import PROVENANCE_KEYS  # noqa: E402


def _rows(n: int, family: str, day_offset: int, outcomes: list[float] | None = None,
          state_fn=None) -> list[dict]:
    rows = []
    for i in range(n):
        state = state_fn(i) if state_fn else ("neutral" if i % 2 else "oversold")
        r = outcomes[i] if outcomes else (0.2 if i % 2 else -0.1)
        rows.append({
            "schema": "tft_trade_v1", "trade_id": f"{family}/t{i:05d}",
            "cell_id": f"{family}@IS", "family": family, "label": "baseline",
            "symbol": "XAUUSD", "timeframe": "M15", "window": "IS",
            "entry_ts": f"2024-09-{6 + day_offset:02d}T{(8 + i % 3):02d}:15:00+00:00",
            "exit_ts": f"2024-09-{6 + day_offset:02d}T{(8 + i % 3):02d}:45:00+00:00",
            "entry_bar_idx": i, "exit_bar_idx": i + 4, "bars_held": 4,
            "side": 1, "exit_reason": "tp", "outcome_r": r,
            "outcome_r_gross": r, "mfe_r": 1.0, "mae_r": -0.5,
            "cost_modeled": True,
            "features": {
                "session": "london", "day_of_week": "Mon",
                "entry_hour_utc": 8 + i % 3, "atr14": 1.0,
                "atr14_tercile": "T2", "atr_vs_sma20": 1.05,
                "atr_regime": "expanding", "spread_percentile": None,
                "htf_state": "up", "htf_alignment": "aligned",
                "vwap255_side": "premium", "vwap255_dist_atr": 0.4,
                "rsi14": 55.0, "rsi14_state": state, "adx14": 24.0,
                "adx14_direction": "up", "streak_length": 1,
            },
            "provenance": {g: "primary" for g in PROVENANCE_KEYS}
            | {"spread_percentile": "blocked:none"},
        })
    return rows


def _header(cells: list[str]) -> dict:
    return {
        "schema": "ayumi-tft-header-v1", "tft_schema": "tft_trade_v1",
        "coverage": {c: {} for c in cells}, "provenance_notes": {},
        "cells": {c: {"trades_sha256": "s", "gate_source": "g"} for c in cells},
        "excluded_features": {c: ["spread_percentile"] for c in cells},
    }


def _mine(rows: list[dict], *, min_cohort: int = 100, min_split: int = 30) -> tuple[dict, dict]:
    header = _header(sorted({r["cell_id"] for r in rows}))
    out = M.aggregate(rows, header,
                      M.MiningConfig(split_axes=("rsi_state",),
                                     cohort_min_trades=min_cohort,
                                     split_min_trades=min_split))
    cohort_rows: dict[str, list[dict]] = {}
    for r in rows:
        cohort_rows.setdefault(r["family"], []).append(r)
    return out, cohort_rows


# ---------------------------------------------------------------------------
# property: planted nulls rejected at ~alpha (seeded, deterministic)
# ---------------------------------------------------------------------------
def test_planted_noise_rejected_at_expected_rate():
    """Two pure-noise cohorts: family-wise PASS rate must stay near alpha
    (generous bound under the small fixture draw count — the correction is
    honest, not a rubber stamp)."""
    import random
    rng = random.Random(20261124)
    pass_count = total = 0
    for trial in range(6):
        rows = (_rows(120, "f-a", 0, [rng.gauss(0, 1) for _ in range(120)],
                      state_fn=lambda i: "neutral" if i % 2 else "oversold")
                + _rows(120, "f-b", 1, [rng.gauss(0, 1) for _ in range(120)],
                        state_fn=lambda i: "neutral" if i % 2 else "oversold"))
        mined, cohort_rows = _mine(rows)
        assert mined["splits"]
        cal = CAL.run_fixture(mined["splits"], cohort_rows, seed=1000 + trial,
                              n_perm=300)
        for rec in cal["results"].values():
            total += 1
            pass_count += rec["calibration"] == "PASS"
    rate = pass_count / total
    assert rate <= 0.30, (
        f"null splits passed calibration at {rate:.2f} — the family-wise "
        "correction is not doing its job (expected roughly alpha=0.05, "
        "tolerance for the small fixture draw count)")


def test_planted_effect_survives_whole_batch_correction():
    """A strong planted loser (60 oversold rows ALL at -1.0 vs a +0.2-ish
    complement) must PASS the family-wise gate even with other noise splits
    in the family."""
    rows = _rows(120, "dc-rsi", 0,
                 [-1.0 if i % 2 == 0 else 0.2 for i in range(120)],
                 state_fn=lambda i: "oversold" if i % 2 == 0 else "neutral")
    mined, cohort_rows = _mine(rows)
    cal = CAL.run_fixture(mined["splits"], cohort_rows, seed=7, n_perm=500)
    oversold = {k: v for k, v in cal["results"].items()
                if k[1] == "rsi_state" and k[2] == "oversold"}
    assert oversold, "planted split must be enumerated"
    for key, rec in oversold.items():
        assert rec["calibration"] == "PASS", (key, rec)
        assert rec["p_familywise"] < 0.05


def test_calibration_failure_is_quarantined_listed():
    """A noise batch with NO aligned structure must fail the gate somewhere:
    failing splits land in quarantined[] with the reason — never silently
    dropped (AC6 red-side input)."""
    import random
    rng = random.Random(20261124)
    rows = _rows(120, "f-a", 0, [round(rng.gauss(0, 0.3), 6) for _ in range(120)],
                 state_fn=lambda i: "neutral" if i % 2 else "oversold")
    mined, cohort_rows = _mine(rows)
    cal = CAL.run_fixture(mined["splits"], cohort_rows, seed=11, n_perm=400)
    if cal["quarantined"]:
        q = cal["quarantined"][0]
        assert "familywise p=" in q["reason"]
        assert q["cohort"] == "f-a"
    assert cal["quarantined"], "noise batch must quarantine its splits"


# ---------------------------------------------------------------------------
# exact mode
# ---------------------------------------------------------------------------
def test_p_exact_hand_computable_and_threshold():
    """Tiny cohort (n=12, split k=6): C(12,6)=924 <= 100000 -> p_exact is an
    exact enumeration share; a split occupying the extreme half gets a small
    exact p. Larger cohorts report None (never approximated)."""
    outcomes = [(-3.0 if i < 6 else 3.0) for i in range(12)]
    rows = _rows(12, "tiny", 0, outcomes,
                 state_fn=lambda i: "oversold" if i < 6 else "neutral")
    mined, cohort_rows = _mine(rows, min_cohort=1, min_split=1)
    oversold_splits = [s for s in mined["splits"] if s["value"] == "oversold"]
    assert oversold_splits
    cal = CAL.run_fixture(mined["splits"], cohort_rows, seed=3, n_perm=200,
                          exact_max_space=100_000)
    rec = cal["results"][("tiny", "rsi_state", "oversold", oversold_splits[0]["direction"])]
    assert rec["p_exact"] is not None
    # extreme-ish assignment: the split itself + its complement (same |T|);
    # compare against the ROUNDED bound (round(2/924, 6) = 0.002165)
    assert 0.0 <= rec["p_exact"] <= round(2 / comb(12, 6), 6) + 1e-12
    # threshold behavior: same group, exact_max_space=1 -> None
    cal2 = CAL.run_fixture(mined["splits"], cohort_rows, seed=3, n_perm=200,
                           exact_max_space=1)
    assert cal2["results"][("tiny", "rsi_state", "oversold", oversold_splits[0]["direction"])]["p_exact"] is None


def test_realistic_cohort_exact_is_none():
    rows = _rows(120, "dc-rsi", 0)
    mined, cohort_rows = _mine(rows)
    cal = CAL.run_fixture(mined["splits"], cohort_rows, seed=5, n_perm=100)
    for rec in cal["results"].values():
        assert rec["p_exact"] is None  # C(120, 60) >> 100000


# ---------------------------------------------------------------------------
# determinism + floors
# ---------------------------------------------------------------------------
def test_same_seed_identical_p_values():
    import random
    rng = random.Random(2026)
    outcomes = [round(rng.gauss(0.03, 1.0), 6) for _ in range(120)]
    rows = _rows(120, "dc-rsi", 0, outcomes)
    mined, cohort_rows = _mine(rows)
    a = CAL.run_fixture(mined["splits"], cohort_rows, seed=42, n_perm=150)
    b = CAL.run_fixture(mined["splits"], cohort_rows, seed=42, n_perm=150)
    assert a["results"] == b["results"]
    c = CAL.run_fixture(mined["splits"], cohort_rows, seed=43, n_perm=150)
    # continuous outcomes: T_obs is NOT the degenerate maximum, so the draw
    # streams (seed-dependent) must yield at least one differing p
    assert a["results"] != c["results"], (
        "different seeds produced identical p-values on a non-degenerate batch")


def test_batch_id_stable_and_sensitive():
    b1 = CAL.batch_id(tft_header_sha256="aa", config={"a": 1}, seed=1,
                      code_commit="c1")
    b2 = CAL.batch_id(tft_header_sha256="aa", config={"a": 1}, seed=1,
                      code_commit="c1")
    assert b1 == b2 and len(b1) == 16
    assert CAL.batch_id(tft_header_sha256="bb", config={"a": 1}, seed=1,
                        code_commit="c1") != b1


def test_production_floor_and_fixture_gate():
    rows = _rows(120, "dc-rsi", 0)
    mined, cohort_rows = _mine(rows)
    with pytest.raises(CAL.CalibrationError, match="floor of 1000"):
        CAL.run(mined["splits"], cohort_rows, seed=1, n_perm=500)
    with pytest.raises(CAL.CalibrationError, match="run_fixture"):
        CAL.run_fixture(mined["splits"], cohort_rows, seed=1, n_perm=5000)
