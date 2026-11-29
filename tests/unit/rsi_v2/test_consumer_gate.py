"""Consumer-compatibility exit gate (card 604bc6e7 AC5, RSI2-4).

BOTH downstream consumers — the mining job (B2) and the filter lab (B3) —
read a tft_trade_v1 sample through ``rsi_v2.contract`` and must fail loudly
on contract change. Red-side proofs mutate the sample and assert the loud
failure. These fixtures are the shape B2/B3 will import; they live in the
B1 test surface so the gate is enforced from day one.
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import tft  # noqa: E402
from rsi_v2.features import PROVENANCE_KEYS  # noqa: E402

from tests.unit.rsi_v2.test_tft import _hand_built_run, _synth_row  # noqa: E402  (shared builders)

TFT_DIR_NAME = "tft"


@pytest.fixture(scope="module")
def synth_tft(tmp_path_factory) -> Path:
    """A verified 40-row two-cohort tft_trade_v1 sample (hand-built run)."""
    root = tmp_path_factory.mktemp("consumer_gate")
    rows_a = [_synth_row(i, "kz-adx@IS") for i in range(40)]
    rows_b = [_synth_row(i, "dc-rsi@OOS",
                         gap_groups=("rsi_state",) if i % 10 < 4 else ())
              for i in range(40)]
    _run = _hand_built_run(root / "run_a", "kz-adx@IS", rows_a)
    _hand_built_run(root / "run_b", "dc-rsi@OOS", rows_b)
    # two cohorts across two runs -> two tables; the gate reads both through
    # the same contract
    tft.build_tft(run_dir=root / "run_a", out_dir=root / "tft_a", repo_root=REPO,
                  b0_manifest_path=None)
    tft.build_tft(run_dir=root / "run_b", out_dir=root / "tft_b", repo_root=REPO,
                  b0_manifest_path=None)
    return root


# ---------------------------------------------------------------------------
# CONSUMER 1 — mining job fixture (B2 shape)
# ---------------------------------------------------------------------------
def mine_losers_survivors_profile(tft_dir: Path) -> dict:
    """The mining job's read pattern: per cohort, split outcome_r by a
    feature group, EXCLUDING groups the header excludes (<80% coverage) and
    respecting the minimum cohort floor."""
    header = C.open_tft(tft_dir)
    rows = list(C.iter_rows(tft_dir))
    by_cell: dict[str, list[dict]] = {}
    for r in rows:
        by_cell.setdefault(r["cell_id"], []).append(r)
    profile: dict[str, dict] = {}
    for cohort, cohort_rows in by_cell.items():
        excluded = set(C.excluded_features(header, cohort))  # MANDATORY consult
        coverage = C.cohort_coverage(header, cohort)
        splits: dict[str, dict] = {}
        mineable = [g for g in sorted(PROVENANCE_KEYS) if g not in excluded]
        for group in mineable:
            buckets: dict[str, list[float]] = {}
            for r in cohort_rows:
                value = r["features"][_primary_value_field(group)]
                buckets.setdefault(str(value), []).append(r["outcome_r"])
            splits[group] = {
                value: {"n": len(rs), "mean_outcome_r": sum(rs) / len(rs)}
                for value, rs in sorted(buckets.items())}
        profile[cohort] = {"n_trades": len(cohort_rows), "coverage": coverage,
                           "excluded": sorted(excluded), "splits": splits}
    return profile


def _primary_value_field(group: str) -> str:
    # every provenance group has a companion value field in the row features
    mapping = {
        "session": "session", "day_of_week": "day_of_week",
        "entry_hour": "entry_hour_utc", "atr_tercile": "atr14_tercile",
        "atr_vs_sma20": "atr_regime", "spread_percentile": "spread_percentile",
        "htf_alignment": "htf_alignment", "vwap255": "vwap255_side",
        "rsi_state": "rsi14_state", "adx": "adx14_direction",
        "streak": "streak_length",
    }
    return mapping[group]


def test_mining_fixture_reads_sample_and_respects_exclusions(synth_tft):
    root = synth_tft
    profile = mine_losers_survivors_profile(root / "tft_b")
    dc = profile["dc-rsi@OOS"]
    assert dc["n_trades"] == 40
    assert dc["excluded"] == ["rsi_state", "spread_percentile"]  # 60% + 0% coverage
    assert "rsi_state" not in dc["splits"]  # excluded group NOT split on
    assert "htf_alignment" in dc["splits"]
    # splits partition the cohort
    total = sum(v["n"] for v in dc["splits"]["htf_alignment"].values())
    assert total == 40
    # the full-coverage cohort excludes nothing but spread (blocked everywhere)
    pa = mine_losers_survivors_profile(root / "tft_a")
    assert pa["kz-adx@IS"]["excluded"] == ["spread_percentile"]


# ---------------------------------------------------------------------------
# CONSUMER 2 — filter lab fixture (B3 shape)
# ---------------------------------------------------------------------------
def apply_remove_only_filters(tft_dir: Path, filters: list) -> tuple[list[dict], dict]:
    """The filter lab's read pattern: compose remove-only predicates over the
    TFT (depth <= 3), every intermediate logged; filters only REMOVE rows."""
    assert len(filters) <= 3, "composition depth <= 3 (RSI2-7)"
    rows = list(C.iter_rows(tft_dir))
    log = []
    current = rows
    for f in filters:
        kept = [r for r in current if f(r)]
        log.append({"filter": getattr(f, "__name__", str(f)),
                    "before": len(current), "removed": len(current) - len(kept)})
        current = kept
    # remove-only invariant: the final set is a SUBSET of the original
    kept_ids = {r["trade_id"] for r in current}
    original_ids = {r["trade_id"] for r in rows}
    assert kept_ids <= original_ids, "a filter ADDED rows — remove-only violated"
    return current, {"steps": log}


def test_filter_lab_fixture_reads_sample_and_is_remove_only(synth_tft):
    root = synth_tft

    def drop_overbought(row):
        return row["features"]["rsi14_state"] != "overbought"

    def drop_against_htf(row):
        return row["features"]["htf_alignment"] != "against"

    def drop_max_streak(row):
        return row["features"]["streak_length"] < 4

    kept, log = apply_remove_only_filters(root / "tft_a",
                                          [drop_overbought, drop_against_htf,
                                           drop_max_streak])
    assert len(log["steps"]) == 3
    assert all(s["removed"] >= 0 for s in log["steps"])
    assert sum(s["removed"] for s in log["steps"]) == 40 - len(kept)


# ---------------------------------------------------------------------------
# RED SIDE — deliberate schema mutations must fail BOTH consumers loudly
# ---------------------------------------------------------------------------
def test_row_schema_mutation_fails_both_consumers(synth_tft):
    root = synth_tft
    for tft_name in ("tft_a", "tft_b"):
        rows_path = root / tft_name / C.TFT_ROWS_NAME
        original = rows_path.read_text()
        try:
            mutated = original.replace('"schema": "tft_trade_v1"',
                                       '"schema": "tft_trade_v2"', 1)
            rows_path.write_text(mutated)
            with pytest.raises(C.TftContractError, match="schema"):
                mine_losers_survivors_profile(root / tft_name)
            with pytest.raises(C.TftContractError, match="schema"):
                apply_remove_only_filters(root / tft_name, [lambda r: True])
        finally:
            rows_path.write_text(original)


def test_header_version_mutation_fails_open(synth_tft):
    root = synth_tft
    header_path = root / "tft_a" / C.TFT_HEADER_NAME
    original = header_path.read_text()
    try:
        header = json.loads(original)
        header["tft_schema"] = "tft_trade_v9"
        header_path.write_text(json.dumps(header))
        with pytest.raises(C.TftContractError, match="contract change"):
            C.open_tft(root / "tft_a")
    finally:
        header_path.write_text(original)


def test_dropped_required_field_fails_loudly(synth_tft):
    root = synth_tft
    rows_path = root / "tft_a" / C.TFT_ROWS_NAME
    original = rows_path.read_text()
    try:
        lines = original.splitlines()
        row = json.loads(lines[0])
        del row["outcome_r"]  # a consumer load-bearing field disappears
        lines[0] = json.dumps(row, sort_keys=True)
        rows_path.write_text("\n".join(lines) + "\n")
        with pytest.raises(C.TftContractError, match="outcome_r"):
            mine_losers_survivors_profile(root / "tft_a")
    finally:
        rows_path.write_text(original)


def test_bad_provenance_grammar_fails_loudly(synth_tft):
    root = synth_tft
    rows_path = root / "tft_a" / C.TFT_ROWS_NAME
    original = rows_path.read_text()
    try:
        lines = original.splitlines()
        row = json.loads(lines[0])
        row["provenance"]["rsi_state"] = "probably-fine"  # grammar violation
        lines[0] = json.dumps(row, sort_keys=True)
        rows_path.write_text("\n".join(lines) + "\n")
        with pytest.raises(C.TftContractError, match="grammar"):
            mine_losers_survivors_profile(root / "tft_a")
    finally:
        rows_path.write_text(original)


def test_blocked_feature_carrying_value_fails_loudly(synth_tft):
    root = synth_tft
    rows_path = root / "tft_a" / C.TFT_ROWS_NAME
    original = rows_path.read_text()
    try:
        lines = original.splitlines()
        row = json.loads(lines[0])
        row["provenance"]["spread_percentile"] = "blocked"
        row["features"]["spread_percentile"] = 0.42  # a VALUE on a blocked feature
        lines[0] = json.dumps(row, sort_keys=True)
        rows_path.write_text("\n".join(lines) + "\n")
        with pytest.raises(C.TftContractError, match="never proxy"):
            mine_losers_survivors_profile(root / "tft_a")
    finally:
        rows_path.write_text(original)


def test_missing_coverage_report_fails_open(synth_tft):
    root = synth_tft
    header_path = root / "tft_a" / C.TFT_HEADER_NAME
    original = header_path.read_text()
    try:
        header = json.loads(original)
        del header["coverage"]
        header_path.write_text(json.dumps(header))
        with pytest.raises(C.TftContractError, match="coverage"):
            C.open_tft(root / "tft_a")
    finally:
        header_path.write_text(original)
