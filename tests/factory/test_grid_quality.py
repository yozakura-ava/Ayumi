"""Grid quality hardening — wave 2 (card 7be928ff).

Covers the four wave-1 defects at their generation points:

* axis-effectiveness: fully no-op axes REJECTED at definition time
  (wave 1: ``srmr`` no-op in 3/3 cells, ``srng`` in 2/3), partial no-ops
  warned — semantics reused from the hygiene tool;
* distinct-config enforcement: identical param vectors deduped BEFORE
  candidate emission; grid math reports the distinct-config count;
* engine-artifact guard: the fan-out runner flags/quarantines rows with
  absurd |mean_sharpe| (wave 1: 11 rows, max +403.76) at artifact level,
  upstream of hygiene;
* wave-2 runner config preset matches the code constants, and the
  regenerated manifest is byte-identical across runs.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "factory"
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))

import run_fanout  # noqa: E402

from forex_bot.factory.axis_effectiveness import (  # noqa: E402
    axis_effectiveness_report,
    load_trials_rows,
)
from forex_bot.factory.hygiene_triage import ENGINE_ARTIFACT_ABS_SR  # noqa: E402
from forex_bot.factory.templates.catalog import (  # noqa: E402
    ADMISSION_MIN_BARS,
    CANDIDATE_COUNT_BAND,
    FAMILY_GRIDS,
    TRIAL_BUDGET_CEILING,
    WF_WINDOWS,
    CandidateSpec,
    build_candidate_catalog,
    dedupe_candidates,
)

# ---------------------------------------------------------------------------
# Grid v2 shape (no-op axes dropped, card 7be928ff AC1)
# ---------------------------------------------------------------------------


def test_v3_grid_counts_band_and_trials() -> None:
    catalog = build_candidate_catalog()
    count = catalog["grid_math"]["candidate_count"]
    lo, hi = CANDIDATE_COUNT_BAND
    assert lo <= count <= hi, f"{count} candidates outside mandated band {lo}-{hi}"
    assert count == 56  # 31 v1-family (card 7be928ff) + 25 v2-family (card 741308db)
    assert catalog["grid_math"]["total_trials"] == count * WF_WINDOWS
    assert catalog["grid_math"]["total_trials"] == 280
    assert catalog["grid_math"]["total_trials"] <= TRIAL_BUDGET_CEILING
    assert catalog["version"] == "template_grid_v3"


def test_noop_axes_absent_from_grid() -> None:
    catalog = build_candidate_catalog()
    for row in catalog["candidates"]:
        assert "session_range_min_pips" not in row["params"], row["candidate_id"]
        assert "min_session_range_pips" not in row["params"], row["candidate_id"]
    assert tuple(FAMILY_GRIDS["srmr_plus_grid_v1"].axes) == ("entry_near_extreme_pips",)
    assert tuple(FAMILY_GRIDS["killzone_momentum_grid_v1"].axes) == (
        "breakout_lookback_bars",
    )


def test_frozen_axis_defaults_in_templates() -> None:
    srmr = FAMILY_GRIDS["srmr_plus_grid_v1"].template_factory()
    strategy = srmr.build_strategy(srmr.default_params(), "XAUUSD")
    assert strategy.config.session_range_min_pips == 10.0  # production default
    kz = FAMILY_GRIDS["killzone_momentum_grid_v1"].template_factory()
    kz_strategy = kz.build_strategy(kz.default_params(), "XAUUSD")
    assert kz_strategy.config.min_session_range_pips == 8.0  # production default


def test_per_family_per_tf_counts() -> None:
    catalog = build_candidate_catalog()
    counts: dict[tuple[str, str], int] = {}
    for row in catalog["candidates"]:
        key = (row["family"], row["timeframe"])
        counts[key] = counts.get(key, 0) + 1
    single_axis = {"H1": 2, "M15": 3, "M5": 2}
    double_axis = {"H1": 4, "M15": 9, "M5": 4}
    v2_family = {"H1": 2, "M15": 3}  # card 741308db: H1 + M15 only, no M5 rows
    expected = {
        "srmr_plus_grid_v1": single_axis,
        "killzone_momentum_grid_v1": single_axis,
        "donchian_breakout_grid_v1": double_axis,
        "killzone_trend_grid_v2": v2_family,
        "rsi_momentum_grid_v2": v2_family,
        "mfi_confirmation_grid_v2": v2_family,
        "bollinger_meanrev_grid_v2": v2_family,
        "bollinger_squeeze_grid_v2": v2_family,
    }
    for family, per_tf in expected.items():
        for tf, n in per_tf.items():
            assert counts[(family, tf)] == n, (family, tf)


# ---------------------------------------------------------------------------
# Distinct-config enforcement (card 7be928ff AC1)
# ---------------------------------------------------------------------------


def test_every_emitted_config_unique() -> None:
    catalog = build_candidate_catalog()
    keys = [
        (r["family"], r["timeframe"], tuple(sorted(r["params"].items())))
        for r in catalog["candidates"]
    ]
    assert len(keys) == len(set(keys))
    math = catalog["grid_math"]
    assert math["distinct_config_count"] == math["candidate_count"]
    assert math["duplicate_configs_dropped"] == 0
    assert math["unique_configs_enforced"] is True
    ids = [r["candidate_id"] for r in catalog["candidates"]]
    assert len(ids) == len(set(ids))


def _spec(cid: str, params: dict) -> CandidateSpec:
    return CandidateSpec(
        candidate_id=cid,
        family="fam",
        family_slug="fam",
        timeframe="M15",
        params=params,
        geometry={},
        anchor_strategy="anchor",
        admission_min_bars=20_000,
        admission_gated=False,
        admission_source_card="card",
    )


def test_dedupe_drops_duplicate_param_vectors() -> None:
    cands = [
        _spec("fam-m15-a", {"x": 1, "y": 2}),
        _spec("fam-m15-b", {"y": 2, "x": 1}),  # same vector, different order/id
        _spec("fam-m15-c", {"x": 2, "y": 2}),
    ]
    emitted, dropped = dedupe_candidates(cands)
    assert dropped == 1
    assert [c.candidate_id for c in emitted] == ["fam-m15-a", "fam-m15-c"]


# ---------------------------------------------------------------------------
# Axis effectiveness at definition time (card 7be928ff AC1)
# ---------------------------------------------------------------------------


def _trial(family: str, tf: str, params: dict, sharpe: float, n_sig: int = 17,
           pf: float = 1.1, wr: float = 0.55, wp: int = 3) -> dict:
    return {
        "candidate_id": f"{family}-{tf}-{sorted(params.items())}",
        "family": family,
        "timeframe": tf,
        "params": params,
        "aggregated": {
            "mean_sharpe": sharpe,
            "mean_pf": pf,
            "mean_win_rate": wr,
            "windows_passed": wp,
            "total_windows": 5,
        },
        "n_signals": n_sig,
        "status": "completed",
    }


def test_fully_noop_axis_rejected_effective_axis_passes() -> None:
    trials = [
        # dead_axis: identical metric vector for EVERY value (wave-1 srmr/srng class)
        _trial("fam", "M15", {"dead_axis": 1, "live_axis": 10}, 0.5, 11),
        _trial("fam", "M15", {"dead_axis": 2, "live_axis": 10}, 0.5, 11),
        _trial("fam", "M15", {"dead_axis": 3, "live_axis": 10}, 0.5, 11),
        # live_axis: alters the metric vector
        _trial("fam", "M15", {"dead_axis": 1, "live_axis": 20}, 0.9, 23),
        _trial("fam", "M15", {"dead_axis": 2, "live_axis": 20}, 0.9, 23),
        _trial("fam", "M15", {"dead_axis": 3, "live_axis": 20}, 0.9, 23),
    ]
    report = axis_effectiveness_report(trials, {"fam": ("dead_axis", "live_axis")})
    assert [(f["family"], f["axis"]) for f in report["rejected"]] == [
        ("fam", "dead_axis")
    ]
    assert ("fam", "live_axis") in [(f["family"], f["axis"]) for f in report["effective"]]
    assert report["warnings"] == []


def test_partial_noop_axis_warns_not_rejects() -> None:
    trials = [
        # M15: ax never alters the vector ...
        _trial("f2", "M15", {"ax": 1}, 0.5),
        _trial("f2", "M15", {"ax": 2}, 0.5),
        _trial("f2", "M15", {"ax": 3}, 0.5),
        # ... but H1 it does (wave-1 srng shape)
        _trial("f2", "H1", {"ax": 1}, 0.5),
        _trial("f2", "H1", {"ax": 2}, 0.8),
    ]
    report = axis_effectiveness_report(trials, {"f2": ("ax",)})
    assert report["rejected"] == []
    assert len(report["warnings"]) == 1
    assert report["warnings"][0]["axis"] == "ax"
    assert report["warnings"][0]["disposition"] == "warning"


def test_family_without_evidence_is_unevaluated_never_rejected() -> None:
    report = axis_effectiveness_report([], {"fresh_family": ("axis",)})
    assert report["rejected"] == []
    assert len(report["unevaluated"]) == 1
    assert report["unevaluated"][0]["disposition"] == "unevaluated"


def test_pinned_cell_does_not_mask_full_noop() -> None:
    """Rin round-1 F2 regression: variation is measured PER CELL.

    An axis pinned (single-valued) in one cell must not inherit variation
    evidence from its other cells — an axis no-op in every cell where it
    actually varies is REJECTED, not downgraded to a warning.
    """
    trials = [
        # M15: ax varies but never alters the metric vector (no-op)
        _trial("f3", "M15", {"ax": 1}, 0.5),
        _trial("f3", "M15", {"ax": 2}, 0.5),
        _trial("f3", "M15", {"ax": 3}, 0.5),
        # H1: ax pinned (single value — no variation to test)
        _trial("f3", "H1", {"ax": 1}, 0.7),
    ]
    report = axis_effectiveness_report(trials, {"f3": ("ax",)})
    assert [(f["family"], f["axis"]) for f in report["rejected"]] == [("f3", "ax")]
    assert report["warnings"] == []


def test_load_trials_rows_missing_file_is_empty(tmp_path) -> None:
    assert load_trials_rows(tmp_path / "absent.jsonl") == []
    assert load_trials_rows(tmp_path / "absent.json") == []


# ---------------------------------------------------------------------------
# Emitter CLI: rejection writes NO grid (Rin round-1 F1 regression)
# ---------------------------------------------------------------------------


def _noop_ene_trials_lines() -> list[str]:
    """Trial rows where the surviving ``ene`` axis never alters the vector."""
    def fmt(v: float) -> str:
        return ("%g" % v).replace(".", "p")

    lines = []
    for tf, vals in (("H1", (5.0, 12.0)), ("M15", (5.0, 8.0, 12.0)), ("M5", (5.0, 12.0))):
        for v in vals:
            lines.append(json.dumps({
                "candidate_id": f"srmr-plus-{tf.lower()}-ene{fmt(v)}",
                "family": "srmr_plus_grid_v1",
                "timeframe": tf,
                "params": {"ene": v},  # abbreviated key — exercises the alias map
                "aggregated": {"mean_sharpe": 0.4, "mean_pf": 1.0, "mean_win_rate": 0.5,
                               "windows_passed": 3, "total_windows": 5},
                "n_signals": 9,
                "status": "completed",
            }))
    return lines


def test_emitter_rejection_exits_2_and_writes_no_grid(tmp_path) -> None:
    """CLI-level: a REJECTED grid exits 2 and never reaches disk."""
    import os
    import subprocess
    import sys

    trials = tmp_path / "trials.jsonl"
    trials.write_text("\n".join(_noop_ene_trials_lines()) + "\n")
    out = tmp_path / "grid.json"
    env = {**os.environ, "PYTHONPATH": "src:src/forex_bot"}
    proc = subprocess.run(  # noqa: S603 — fixed argv, no user input
        [sys.executable, str(SCRIPTS / "emit_template_grid.py"),
         "--out", str(out), "--trials", str(trials)],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 2, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "REJECTED" in proc.stdout
    assert "entry_near_extreme_pips" in proc.stdout
    assert "grid NOT written" in proc.stdout
    assert not out.exists(), "rejected grid must not be written"


def test_emitter_acceptance_writes_grid(tmp_path) -> None:
    """CLI-level: an effective-axes evidence set passes and writes the grid."""
    import os
    import subprocess
    import sys

    def fmt(v: float) -> str:
        return ("%g" % v).replace(".", "p")

    lines = []
    for tf, vals in (("H1", (5.0, 12.0)), ("M15", (5.0, 8.0, 12.0)), ("M5", (5.0, 12.0))):
        for i, v in enumerate(vals):
            lines.append(json.dumps({
                "candidate_id": f"srmr-plus-{tf.lower()}-ene{fmt(v)}",
                "family": "srmr_plus_grid_v1",
                "timeframe": tf,
                "params": {"ene": v},
                "aggregated": {"mean_sharpe": 0.4 + 0.1 * i, "mean_pf": 1.0,
                               "mean_win_rate": 0.5, "windows_passed": 3,
                               "total_windows": 5},
                "n_signals": 9 + i,
                "status": "completed",
            }))
    trials = tmp_path / "trials.jsonl"
    trials.write_text("\n".join(lines) + "\n")
    out = tmp_path / "grid.json"
    env = {**os.environ, "PYTHONPATH": "src:src/forex_bot"}
    proc = subprocess.run(  # noqa: S603 — fixed argv, no user input
        [sys.executable, str(SCRIPTS / "emit_template_grid.py"),
         "--out", str(out), "--trials", str(trials)],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "axis-effectiveness: PASS" in proc.stdout
    assert out.exists()
    assert json.loads(out.read_text())["version"] == "template_grid_v3"


# ---------------------------------------------------------------------------
# Engine-artifact guard in the runner (card 7be928ff AC2)
# ---------------------------------------------------------------------------


def test_guard_bound_is_the_single_hygiene_constant() -> None:
    assert ENGINE_ARTIFACT_ABS_SR == 100.0
    assert run_fanout.ENGINE_ARTIFACT_ABS_SR == ENGINE_ARTIFACT_ABS_SR


def test_engine_artifact_guard_flags_and_bounds() -> None:
    assert run_fanout.engine_artifact_suspect(403.756654) is True
    assert run_fanout.engine_artifact_suspect(-403.0) is True
    assert run_fanout.engine_artifact_suspect(100.0) is True  # at-bound counts
    assert run_fanout.engine_artifact_suspect(99.999) is False
    assert run_fanout.engine_artifact_suspect(None) is False
    block = run_fanout.engine_artifact_block(403.756654)
    assert block["suspect"] is True
    assert block["action"] == "flagged_quarantined_for_hygiene"
    assert block["bound_abs_mean_sharpe"] == 100.0


def test_row_mapping_carries_suspect_flag() -> None:
    base = {
        "candidate_id": "c1",
        "family": "f",
        "timeframe": "M15",
        "status": "completed",
        "walk_forward": {"go_nogo": True,
                         "aggregated": {"mean_sharpe": 403.756654}},
    }
    assert run_fanout._row_from_artifact(base)["engine_artifact_suspect"] is True
    ok = {**base, "walk_forward": {"aggregated": {"mean_sharpe": 1.2}}}
    assert run_fanout._row_from_artifact(ok)["engine_artifact_suspect"] is False


def test_trial_row_carries_engine_artifact_block() -> None:
    art = {
        "schema": "fanout_candidate_v1",
        "sprint": "sprint-x",
        "candidate_id": "c1",
        "family": "f",
        "timeframe": "M15",
        "params": {"a": 1},
        "status": "completed",
        "git_tip": "tip",
        "run_config_md5": "md5",
        "walk_forward": {
            "go_nogo": True,
            "aggregated": {"mean_sharpe": 403.756654},
            "windows": [{"idx": 0, "trades": 10}],
        },
        "confidence_scores": {"n_signals_scored": 42},
    }
    row = run_fanout._trial_row_from_artifact(art)
    assert row["engine_artifact"]["suspect"] is True
    assert row["engine_artifact"]["action"] == "flagged_quarantined_for_hygiene"
    assert row["engine_artifact"]["observed_mean_sharpe"] == 403.756654


# ---------------------------------------------------------------------------
# Wave-2 runner config preset (card 7be928ff AC3)
# ---------------------------------------------------------------------------


def test_wave2_config_matches_code_constants() -> None:
    cfg = json.loads((REPO / "data" / "factory" / "wave2_config.json").read_text())
    assert cfg["version"] == "wave2_runner_config_v1"
    assert cfg["grid"]["version"] == "template_grid_v3"
    catalog = build_candidate_catalog()
    assert cfg["grid"]["candidate_count"] == catalog["grid_math"]["candidate_count"]
    assert cfg["grid"]["walk_forward_windows"] == WF_WINDOWS
    assert cfg["data"]["admission_min_bars"] == {k: int(v) for k, v in ADMISSION_MIN_BARS.items()}
    assert cfg["oos"]["freeze_first"] is True
    assert cfg["oos"]["holdout_frac"] == 0.2
    assert cfg["trials"]["trades_per_year_passthrough"] is True
    guard = cfg["trials"]["engine_artifact_guard"]
    assert guard["bound_abs_mean_sharpe"] == ENGINE_ARTIFACT_ABS_SR
    assert guard["action"] == "flagged_quarantined_for_hygiene"


# ---------------------------------------------------------------------------
# Byte-identical regeneration (card 7be928ff AC4)
# ---------------------------------------------------------------------------


def test_regenerated_manifest_byte_identical_twice() -> None:
    renders = [
        json.dumps(build_candidate_catalog(), indent=2, sort_keys=False) + "\n"
        for _ in range(2)
    ]
    assert renders[0] == renders[1]


def test_committed_manifest_matches_generator_output() -> None:
    committed = (REPO / "data" / "factory" / "template_grid_v3.json").read_text()
    fresh = json.dumps(build_candidate_catalog(), indent=2, sort_keys=False) + "\n"
    assert committed == fresh
