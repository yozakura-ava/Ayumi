"""B3 filter-lab core (m1 of card 0be893a9): remove-only composition,
greedy forward selection on the DISCOVERY partition, every-intermediate
emitted, inert detection, selection-span HALT, depth cap, determinism.

Design of record: docs/designs/rsi2-b3/rsi2-b3-implementation-design.md §4,
§5, §8, §11 (red-side proofs: remove-only invariant; selection-side
partition violation halts). All fixtures are synthetic; no live services.
"""

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import filterlab as FL  # noqa: E402
from rsi_v2 import partitions as P  # noqa: E402
from rsi_v2 import tft  # noqa: E402

from tests.unit.rsi_v2.test_tft import _hand_built_run, _synth_row  # noqa: E402

# ---------------------------------------------------------------------------
# fixture builders (shared with the sibling B3 test files)
# ---------------------------------------------------------------------------
HYP_SCHEMA = "ayumi-backlog-hypothesis-v2"


def _hypothesis_payload(*, cycle_id="2026-11-25", family="zz", direction="loser",
                        feature_predicates, span_refs, evaluation,
                        rr_floor_hash="unit-floor-hash"):
    """A payload with exactly the shape backlog_intake freezes at intake."""
    return {
        "schema": HYP_SCHEMA,
        "proposed_by": "unit-test",
        "cycle_id": cycle_id,
        "source_class": "MINED",
        "tuple": {"feature_predicates": feature_predicates,
                  "direction": direction,
                  "population": {"family": family, "cohort_mode": "family-pool"}},
        "consensus_prior": {"why_here": "unit", "why_now": "unit",
                            "citations": ["unit"]},
        "partitions": {
            "discovery": {"span_refs": span_refs},
            "registration": {"frozen_gates": {
                "rr_floor_hash": rr_floor_hash,
                "config_hash": "unit-config-hash",
                "population_lock": "unit-pop-lock"}},
            "evaluation": evaluation},
        "preregistration": {"hypothesis_statement": "unit statement",
                            "test_plan_ref": "unit-plan",
                            "minimum_effect_r": 0.10},
    }


def _registered(payload):
    """A registered-record wrapper as ``load_hypotheses`` would return it
    (hypothesis_id/novelty_id/partition_sha256 the way backlog_intake freezes
    them — same digest bases, over the synthesized payload)."""
    body = json.dumps({"payload": payload}, sort_keys=True).encode("utf-8")
    canonical = sorted(
        ({"feature": p["feature"], "op": p["op"], "value": p["value"]}
         for p in payload["tuple"]["feature_predicates"]),
        key=lambda p: json.dumps(p, sort_keys=True))
    novelty = hashlib.sha256(json.dumps(
        {"feature_predicates": canonical,
         "direction": payload["tuple"]["direction"],
         "population": payload["tuple"]["population"]},
        sort_keys=True).encode("utf-8")).hexdigest()[:16]
    partition = hashlib.sha256(json.dumps(
        payload["partitions"], sort_keys=True).encode("utf-8")).hexdigest()
    return {"schema": HYP_SCHEMA,
            "hypothesis_id": hashlib.sha256(body).hexdigest()[:16],
            "novelty_id": novelty, "partition_sha256": partition,
            "payload": payload, "status": "registered"}


def _lab_row(i, cell, *, hour, tercile, outcome, dow="Mon", session="london"):
    """A tft row with controlled entry_hour / tercile / outcome for the lab."""
    row = _synth_row(i, cell)
    row["features"]["entry_hour_utc"] = hour
    row["features"]["atr14_tercile"] = tercile
    row["features"]["day_of_week"] = dow
    row["features"]["session"] = session
    row["outcome_r"] = outcome
    row["outcome_r_gross"] = outcome
    row["entry_ts"] = f"2024-09-09T0{hour}:15:00+00:00"
    row["exit_ts"] = f"2024-09-09T0{hour}:45:00+00:00"
    row["exit_reason"] = "tp" if outcome > 0 else "sl"
    return row


def _lab_rows():
    """Layered discovery pocket (design-§4 material):

    X: hour 2, T1, outcome −1.0 ×30  (the registered anomaly's losers)
    G: hour 8, T1, outcome +0.9 ×30  (T1-masked treasure)
    H: hour 2, T2, outcome +0.9 ×30  (hour-masked treasure)
    I: hour 8, T2, outcome +0.1 ×30  (meh)

    Greedy step 1 removes one masked pocket (delta +0.275, three-way tie
    broken deterministically); step 2 re-adds the treasure via the
    conjunction — a real depth-2 winner with lineage — then plateaus.
    """
    rows = []
    i = 0
    for _ in range(30):
        rows.append(_lab_row(i, "zz@IS", hour=2, tercile="T1", outcome=-1.0))
        i += 1
    for _ in range(30):
        rows.append(_lab_row(i, "zz@IS", hour=8, tercile="T1", outcome=0.9))
        i += 1
    for _ in range(30):
        rows.append(_lab_row(i, "zz@IS", hour=2, tercile="T2", outcome=0.9))
        i += 1
    for _ in range(30):
        rows.append(_lab_row(i, "zz@IS", hour=8, tercile="T2", outcome=0.1))
        i += 1
    return rows


def _build_tft(tmp_path, rows, *, cell="zz@IS", name="tft"):
    run = _hand_built_run(tmp_path / "run", cell, rows)
    out = tmp_path / name
    header = tft.build_tft(run_dir=run, out_dir=out, repo_root=REPO,
                           b0_manifest_path=run / "b0_coverage_manifest.json")
    return out, header


def _registry(rows, header, tmp_path, *, batch_id="unit-batch"):
    reg = P.empty_registry()
    for unit in P.discovery_units(rows, header, "family-pool"):
        P.record_discovery(reg, unit, batch_id)
    path = tmp_path / "partition_registry.json"
    P.save_registry(reg, path)
    return reg, path


def _hypothesis(rows_for_eval=("2025-01-01T00:00:00+00:00",
                               "2025-02-01T00:00:00+00:00"),
                cells=("zz@live",), **kwargs):
    evaluation = [{"source_class": "live-emitted", "window": list(rows_for_eval),
                   "cells": list(cells)}]
    kwargs.setdefault("feature_predicates",
                      [{"feature": "entry_hour", "op": "==", "value": 2}])
    kwargs.setdefault("span_refs", ["zz"])
    return _registered(_hypothesis_payload(evaluation=evaluation, **kwargs))


def _multi_cell_run(tmp_path, cells_rows: dict[str, list[dict]]):
    """A verified replay run dir carrying ONE cell subdir per entry (the real
    multi-cell shape build_tft merges into a single tft_trade_v1 table)."""
    from rsi_v2 import artifacts as A

    run = tmp_path / "run"
    manifest_cells: dict[str, Any] = {}
    b0_cells: dict[str, Any] = {}
    for cell, rows in cells_rows.items():
        cell_dir = run / "cells" / cell
        payload = {"schema": A.TRADES_SCHEMA, "cell_id": cell, "rows": rows,
                   "row_count": len(rows),
                   "cell": {"strategy_id": cell.split("@")[0],
                            "label": "baseline", "timeframe": "M15",
                            "window": cell.split("@")[1], "bars_used": 200,
                            "window_start": "2024-09-06",
                            "window_end": "2025-02-02",
                            "bars_truncated": False,
                            "source_mode": "csv-fallback"},
                   "signal_count": len(rows), "features_meta": {},
                   "aggregates": {"count": len(rows)}}
        sha = A.write_json_atomic(cell_dir / "trades.json", payload)
        A.write_checksum_sidecar(cell_dir / "trades.json")
        A.write_complete_marker(cell_dir, cell, "trades.json", sha, A.TRADES_SCHEMA)
        manifest_cells[cell] = {"status": "run", "trades_sha256": sha,
                                "row_count": len(rows)}
        b0_cells[cell] = {"classification": "exactly-replayable",
                          "freeze_citation":
                              "unit fixture: synthetic freeze md5=deadbeef"}
    manifest = A.build_run_manifest(
        run_id="hand-run", code_commit="0" * 40, container_digest="host-run",
        container_digest_basis="unit", env_fingerprint={"a": 1},
        source_bar_hashes={}, seeds={"values": {}},
        anchors={"windows": {"IS": ("2024-09-06", "2025-02-02")}},
        schema_versions={"trades": A.TRADES_SCHEMA},
        b0_gate={"planned": sorted(b0_cells), "refused": [], "gate_sources": {}},
        cells=manifest_cells)
    A.write_json_atomic(run / "run_manifest.json", manifest)
    b0 = tmp_path / "b0_coverage_manifest.json"
    b0.write_text(json.dumps({"schema": "ayumi-b0-coverage-manifest-v1",
                              "cells": b0_cells}), encoding="utf-8")
    return run, b0


def _build_tft_multi(tmp_path, cells_rows: dict[str, list[dict]], *, name="tft"):
    """Build ONE merged tft_trade_v1 table from a multi-cell run."""
    run, b0 = _multi_cell_run(tmp_path, cells_rows)
    out = tmp_path / name
    header = tft.build_tft(run_dir=run, out_dir=out, repo_root=REPO,
                           b0_manifest_path=b0)
    return out, header


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    """TFT + registry + rows for the layered pocket fixture."""
    root = tmp_path_factory.mktemp("filterlab")
    rows = _lab_rows()
    tft_dir, header = _build_tft(root, rows)
    reg, reg_path = _registry(rows, header, root)
    return {"root": root, "rows": rows, "tft_dir": tft_dir, "header": header,
            "registry": reg, "registry_path": reg_path}


def _select(lab, tmp_path, hypothesis, *, run_id="unit-run-1"):
    rows = list(C.iter_rows(lab["tft_dir"]))
    return FL.select_stack(rows=rows, header=lab["header"],
                           hypothesis=hypothesis, registry=lab["registry"],
                           out_dir=tmp_path, cycle_id="2026-11-25",
                           run_id=run_id, code_commit="unit-commit")


# ---------------------------------------------------------------------------
# remove-only invariant (§9 L141 — structural, not convention)
# ---------------------------------------------------------------------------
def test_remove_only_invariant_holds_on_real_table(lab):
    population = FL.discovery_population(lab["rows"], lab["registry"], ["zz"])
    kept, removed = FL.apply_stack(
        population, [{"feature": "entry_hour", "op": "==", "value": 2}], "loser")
    kept_ids = {r["trade_id"] for r in kept}
    before_ids = {r["trade_id"] for r in population}
    removed_ids = {r["trade_id"] for r in removed}
    assert kept_ids <= before_ids and not (kept_ids & removed_ids)
    assert len(kept) + len(removed) == len(population)
    assert len(removed) == 60  # hour==2 catches BOTH layered pockets (X and H)
    # survivor direction (Q10) removes the complement — still remove-only
    kept_s, removed_s = FL.apply_stack(
        population, [{"feature": "entry_hour", "op": "==", "value": 2}], "survivor")
    assert {r["trade_id"] for r in kept_s} == removed_ids
    assert {r["trade_id"] for r in removed_s} == kept_ids


def test_composition_error_on_row_adding_evaluation(lab):
    """A predicate type that would ADD rows hits the loud guard (§11)."""
    population = FL.discovery_population(lab["rows"], lab["registry"], ["zz"])
    foreign = dict(population[0])
    foreign["trade_id"] = "zz@IS/foreign"
    with pytest.raises(FL.CompositionError, match="ADDED rows"):
        FL._assert_remove_only(population, [foreign], [])
    with pytest.raises(FL.CompositionError, match="both kept and removed"):
        FL._assert_remove_only(population, population[:1], population[:1])


def test_predicate_validation_rejects_foreign_axes_and_ops():
    with pytest.raises(FL.CompositionError, match="not one of the 11"):
        FL.validate_predicate({"feature": "moon_phase", "op": "==", "value": 1})
    with pytest.raises(FL.CompositionError, match="Q4"):
        FL.validate_predicate({"feature": "entry_hour", "op": "<", "value": 2})
    with pytest.raises(FL.CompositionError, match="direction"):
        FL.apply_stack([], [{"feature": "entry_hour", "op": "==", "value": 2}],
                       "both")


# ---------------------------------------------------------------------------
# candidate universe + RSI2-16 admissibility (consulted BEFORE enumeration)
# ---------------------------------------------------------------------------
def test_candidate_universe_observed_values_and_exclusions(lab):
    population = FL.discovery_population(lab["rows"], lab["registry"], ["zz"])
    forced = [{"feature": "entry_hour", "op": "==", "value": 2}]
    candidates, adm = FL.candidate_universe(population, lab["header"], forced)
    hours = {c["value"] for c in candidates if c["feature"] == "entry_hour"}
    assert hours == {2, 8}
    assert any(c["forced"] for c in candidates), "registered anomaly is a candidate"
    # spread_percentile is blocked repo-wide → excluded → no candidates
    assert adm["excluded_axes"] == ["spread_percentile"]
    assert not any(c["feature"] == "spread_percentile" for c in candidates)
    # both Q4 ops are enumerated per observed value
    ops = {c["op"] for c in candidates if c["feature"] == "entry_hour"}
    assert ops == {"==", "!="}


def test_forced_candidate_on_excluded_axis_dropped_with_report(lab):
    population = FL.discovery_population(lab["rows"], lab["registry"], ["zz"])
    forced = [{"feature": "spread_percentile", "op": "==", "value": 0.5},
              {"feature": "entry_hour", "op": "==", "value": 2}]
    _candidates, adm = FL.candidate_universe(population, lab["header"], forced)
    dropped = adm["forced_dropped_for_coverage"]
    assert len(dropped) == 1
    assert dropped[0]["feature"] == "spread_percentile"
    assert "RSI2-16" in dropped[0]["reason"]
    assert adm["forced_candidates"] == 2


# ---------------------------------------------------------------------------
# greedy forward selection (§4, Q5) — every intermediate emitted
# ---------------------------------------------------------------------------
def test_greedy_finds_depth2_winner_with_lineage(lab, tmp_path):
    hyp = _hypothesis()
    out = _select(lab, tmp_path, hyp)
    assert out["best"] is not None, "fixture must produce a winning stack"
    best = out["best"]
    assert best["depth"] == 2
    assert best["selection"]["greedy"]["step"] == 2
    assert best["parent_stack_id"] is not None
    parents = {r["stack_id"] for r in out["records"]}
    assert best["parent_stack_id"] in parents, "lineage resolves to a step-1 stack"
    # step-1 winner exists and strictly improved on the empty incumbent
    step1_winners = [r for r in out["records"]
                     if r["selection"]["greedy"]["step"] == 1
                     and r["selection"]["status"] == "winner-at-step-1"]
    assert len(step1_winners) == 1
    assert step1_winners[0]["selection"]["expectancy_delta"] > 0
    # step 2 strictly improved on step 1 (greedy property); step 3 was then
    # evaluated (every candidate logged) but plateaued — no step-3 winner (Q5)
    assert best["selection"]["expectancy_delta"] > \
        step1_winners[0]["selection"]["expectancy_delta"]
    assert not any(r["selection"]["status"] == "winner-at-step-3"
                   for r in out["records"]), \
        "plateau after the depth-2 winner stops greedy (Q5)"


def test_every_intermediate_stack_emitted(lab, tmp_path):
    hyp = _hypothesis()
    out = _select(lab, tmp_path, hyp)
    by_step = {}
    for rec in out["records"]:
        by_step.setdefault(rec["selection"]["greedy"]["step"], 0)
        by_step[rec["selection"]["greedy"]["step"]] += 1
    # candidates_evaluated on each record matches its step's emission count
    for rec in out["records"]:
        step = rec["selection"]["greedy"]["step"]
        assert rec["selection"]["greedy"]["candidates_evaluated"] == by_step[step]
    # winners and losers: exactly one winner per greedy step taken; losers too
    winners = [r for r in out["records"]
               if str(r["selection"]["status"]).startswith("winner-at-step")]
    assert len(winners) == 2
    losers = [r for r in out["records"] if r["selection"]["status"] == "evaluated"]
    assert losers, "losing candidates are recorded, never dropped"
    assert all(r["selection"]["partition"] == "discovery" for r in out["records"])
    # every record landed on disk under stacks/<cycle>/<hyp>/
    stack_dir = tmp_path / "stacks" / "2026-11-25" / hyp["hypothesis_id"]
    on_disk = {p.name for p in stack_dir.glob("stack-*.json")}
    assert on_disk == {f"stack-{r['stack_id']}.json" for r in out["records"]}
    for p in stack_dir.glob("stack-*.json.sha256"):
        assert p.exists()


def test_stack_records_match_the_approved_schema(lab, tmp_path):
    hyp = _hypothesis()
    out = _select(lab, tmp_path, hyp)
    for rec in out["records"] + ([out["best"]] if out["best"] else []):
        assert rec["schema"] == FL.STACK_SCHEMA
        assert set(rec) == {
            "schema", "stack_id", "hypothesis_id", "cycle_id", "run_id",
            "code_commit", "depth", "direction", "predicates",
            "parent_stack_id", "selection", "per_cell", "admissibility"}
        sel = rec["selection"]
        assert set(sel) == {
            "partition", "span_refs", "n_before", "n_removed", "n_kept",
            "mean_r_before", "mean_r_kept", "expectancy_delta",
            "mean_r_gross_kept", "h1_h2_flag", "inert", "status", "greedy"}
        assert set(sel["greedy"]) == {
            "step", "candidates_evaluated", "objective_rank", "tie_break"}
        assert sel["greedy"]["tie_break"] == "n_kept desc, stack_id asc"
        assert rec["code_commit"] == "unit-commit"
        assert rec["cycle_id"] == "2026-11-25"


def test_rank_and_tiebreak_fields_recorded(lab, tmp_path):
    hyp = _hypothesis()
    out = _select(lab, tmp_path, hyp)
    step1 = [r for r in out["records"] if r["selection"]["greedy"]["step"] == 1]
    ranks = sorted(r["selection"]["greedy"]["objective_rank"]
                   for r in step1 if r["selection"]["greedy"]["objective_rank"])
    assert ranks == list(range(1, len(ranks) + 1))
    best_delta = max(r["selection"]["expectancy_delta"] for r in step1
                     if r["selection"]["greedy"]["objective_rank"] == 1)
    worst_eligible = [r for r in step1
                      if r["selection"]["greedy"]["objective_rank"] == max(ranks)]
    assert best_delta >= worst_eligible[0]["selection"]["expectancy_delta"]


# ---------------------------------------------------------------------------
# depth cap (Q10: depth = predicate count, hard cap 3)
# ---------------------------------------------------------------------------
def test_depth_cap_three(lab, tmp_path):
    assert FL.MAX_DEPTH == 3
    out = _select(lab, tmp_path, _hypothesis())
    for rec in out["records"]:
        assert rec["depth"] <= 3
        assert rec["selection"]["greedy"]["step"] <= 3
        assert len(rec["predicates"]) == rec["depth"]


def test_depth_cap_binds_the_selection_loop(lab, tmp_path, monkeypatch):
    """The loop bound IS the cap: lowering MAX_DEPTH changes the search."""
    monkeypatch.setattr(FL, "MAX_DEPTH", 2)
    out = _select(lab, tmp_path / "cap2", _hypothesis())
    assert out["best"] is not None
    assert all(r["selection"]["greedy"]["step"] <= 2 for r in out["records"])
    assert all(r["depth"] <= 2 for r in out["records"])


# ---------------------------------------------------------------------------
# determinism (NFR-1): byte-identical stack set on re-run
# ---------------------------------------------------------------------------
def test_stack_set_deterministic_byte_identical(lab, tmp_path):
    hyp = _hypothesis()
    out1 = _select(lab, tmp_path / "run1", hyp, run_id="same-run")
    out2 = _select(lab, tmp_path / "run2", hyp, run_id="same-run")
    ids1 = sorted(r["stack_id"] for r in out1["records"])
    ids2 = sorted(r["stack_id"] for r in out2["records"])
    assert ids1 == ids2
    for sid in ids1:
        b1 = (tmp_path / "run1" / "stacks" / "2026-11-25" /
              hyp["hypothesis_id"] / f"stack-{sid}.json").read_bytes()
        b2 = (tmp_path / "run2" / "stacks" / "2026-11-25" /
              hyp["hypothesis_id"] / f"stack-{sid}.json").read_bytes()
        assert b1 == b2, f"stack {sid} not byte-identical across runs"


# ---------------------------------------------------------------------------
# inert stacks (§4 / failure 1) — flagged on the record, loud
# ---------------------------------------------------------------------------
def test_inert_stack_detection(lab):
    population = FL.discovery_population(lab["rows"], lab["registry"], ["zz"])
    # a conjunction that matches nothing removes 0 rows → inert
    kept, removed = FL.apply_stack(population, [
        {"feature": "entry_hour", "op": "==", "value": 2},
        {"feature": "day_of_week", "op": "!=", "value": "Mon"},
    ], "loser")
    assert removed == [] and len(kept) == len(population)
    metrics = FL.stack_metrics(population, kept, removed,
                               lambda r: datetime(2024, 9, 9, tzinfo=timezone.utc))
    assert metrics["inert"] is True and metrics["n_removed"] == 0
    # delta ≈ 0 is inert too: remove a pair when every outcome is identical
    balanced = [
        {"trade_id": "a", "cell_id": "c", "outcome_r": 0.5, "outcome_r_gross": 0.5,
         "entry_ts": "2024-09-09T02:15:00+00:00",
         "features": {"entry_hour_utc": 2, "atr14_tercile": "T1"}},
        {"trade_id": "b", "cell_id": "c", "outcome_r": 0.5, "outcome_r_gross": 0.5,
         "entry_ts": "2024-09-09T02:15:00+00:00",
         "features": {"entry_hour_utc": 2, "atr14_tercile": "T1"}},
        {"trade_id": "c", "cell_id": "c", "outcome_r": 0.5, "outcome_r_gross": 0.5,
         "entry_ts": "2024-09-09T08:15:00+00:00",
         "features": {"entry_hour_utc": 8, "atr14_tercile": "T1"}},
        {"trade_id": "d", "cell_id": "c", "outcome_r": 0.5, "outcome_r_gross": 0.5,
         "entry_ts": "2024-09-09T08:15:00+00:00",
         "features": {"entry_hour_utc": 8, "atr14_tercile": "T1"}},
    ]
    kept2, removed2 = FL.apply_stack(
        balanced, [{"feature": "entry_hour", "op": "==", "value": 2}], "loser")
    assert len(removed2) == 2
    metrics2 = FL.stack_metrics(balanced, kept2, removed2,
                                lambda r: datetime(2024, 9, 9, tzinfo=timezone.utc))
    assert metrics2["expectancy_delta"] == 0.0
    assert metrics2["inert"] is True


def test_h1_h2_flag_disclosed_not_gated(lab):
    population = FL.discovery_population(lab["rows"], lab["registry"], ["zz"])
    kept, removed = FL.apply_stack(
        population, [{"feature": "entry_hour", "op": "==", "value": 2}], "loser")
    boundary = FL.cell_boundary_fn(FL.resolve_discovery_records(
        lab["registry"], ["zz"]))
    metrics = FL.stack_metrics(population, kept, removed, boundary)
    assert metrics["h1_h2_flag"] in ("stable", "unstable", "insufficient-halves")
    # halves below the selection minimum disclose insufficient-halves
    small = kept[:10]
    assert FL.h1_h2_flag(small, boundary) == "insufficient-halves"


# ---------------------------------------------------------------------------
# selection-side partition discipline (§5 / failure 10 / red-side proof)
# ---------------------------------------------------------------------------
def test_selection_span_violation_halts(lab, tmp_path):
    """A discovery row outside the REGISTERED cell span → SelectionPartitionError."""
    rows = list(C.iter_rows(lab["tft_dir"]))
    # rebuild a registry whose zz@IS span covers only the first 40 rows' window
    narrow = [r for r in rows if r["features"]["entry_hour_utc"] == 2]
    _t, header = _build_tft(tmp_path, narrow, name="tft_narrow")
    _reg, reg_path = _registry(narrow, header, tmp_path, batch_id="narrow")
    registry = json.loads(reg_path.read_text(encoding="utf-8"))
    with pytest.raises(FL.SelectionPartitionError, match="outside the registered"):
        FL.discovery_population(rows, registry, ["zz"])
    hyp = _hypothesis()
    with pytest.raises(FL.SelectionPartitionError):
        FL.select_stack(rows=rows, header=lab["header"], hypothesis=hyp,
                        registry=registry, out_dir=tmp_path / "halt",
                        cycle_id="2026-11-25", run_id="halt-run",
                        code_commit="unit-commit")


def test_unresolved_span_ref_refuses_selection(lab, tmp_path):
    rows = list(C.iter_rows(lab["tft_dir"]))
    hyp = _hypothesis(span_refs=["never-mined"])
    with pytest.raises(FL.SelectionPartitionError, match="never-mined"):
        FL.select_stack(rows=rows, header=lab["header"], hypothesis=hyp,
                        registry=lab["registry"], out_dir=tmp_path,
                        cycle_id="2026-11-25", run_id="ref-run",
                        code_commit="unit-commit")


def test_foreign_cell_rows_are_not_selection_population(lab):
    """Rows of unreferenced cells are another cohort's discovery — skipped,
    not a violation; referenced rows still pass the span check."""
    rows = list(C.iter_rows(lab["tft_dir"]))
    rows = rows + [_lab_row(900, "other@IS", hour=2, tercile="T1", outcome=-1.0)]
    population = FL.discovery_population(rows, lab["registry"], ["zz"])
    assert all(r["cell_id"] == "zz@IS" for r in population)


# ---------------------------------------------------------------------------
# selection floor + plateau (Q5)
# ---------------------------------------------------------------------------
def test_below_selection_minimum_recorded_never_wins(tmp_path_factory):
    root = tmp_path_factory.mktemp("small")
    rows = [_lab_row(i, "zz@IS", hour=2 if i % 2 else 8,
                     tercile="T1" if i % 3 else "T2",
                     outcome=-1.0 if i % 2 else 0.4) for i in range(10)]
    tft_dir, header = _build_tft(root, rows)
    reg, _path = _registry(rows, header, root)
    hyp = _hypothesis()
    out = FL.select_stack(rows=list(C.iter_rows(tft_dir)), header=header,
                          hypothesis=hyp, registry=reg, out_dir=root,
                          cycle_id="2026-11-25", run_id="small-run",
                          code_commit="unit-commit")
    assert out["best"] is None, "no candidate may win below the 30 floor"
    for rec in out["records"]:
        assert rec["selection"]["n_kept"] < FL.SELECTION_MIN_KEPT
        assert rec["selection"]["status"] == "below-selection-minimum"


def test_empty_discovery_population_refuses(lab, tmp_path):
    hyp = _hypothesis(span_refs=["dc-rsi"])  # registered elsewhere, not here
    registry = {"schema": P.REGISTRY_SCHEMA, "records": [
        {"batch_id": "b", "cohort": "dc-rsi", "cohort_mode": "family-pool",
         "span": ["2024-01-01T00:00:00+00:00", "2024-01-02T00:00:00+00:00"],
         "boundary_ts": "2024-01-01T12:00:00+00:00", "n": 1, "cells": []}]}
    with pytest.raises(FL.SelectionPartitionError, match="discovery population"):
        FL.select_stack(rows=[], header=lab["header"], hypothesis=hyp,
                        registry=registry, out_dir=tmp_path,
                        cycle_id="2026-11-25", run_id="empty-run",
                        code_commit="unit-commit")
