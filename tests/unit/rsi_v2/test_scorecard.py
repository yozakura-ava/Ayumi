"""B5-1 progression scorecard emitter (card b97edb24, RSI2-9 scorecard half
+ RSI2-16 denominators).

Block completeness (insufficient rows NEVER blank — unit-tested), the RSI2-2
corpse-coverage formula, verbatim B3 mortality consumption (all-attempts
denominator incl. INERT + HALT rows per Rin r1 F1 on 0be893a9),
findings-promotion attribution, RSI2-16 cohort feature-coverage basis via the
B1 TFT contract, header-only wall-clock determinism (B2/B3 convention), and
atomic writes + sha256 sidecars (B1 artifact helpers).
"""

import copy
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import conversion_ledger as CL  # noqa: E402
from rsi_v2 import ledger_v2  # noqa: E402
from rsi_v2 import scorecard as SC  # noqa: E402

NOW = datetime(2025, 1, 20, 12, 0, 0, tzinfo=timezone.utc)

#: real-shape B0 coverage summary (values from the live manifest on disk).
COV_SUMMARY = {
    "exactly_replayable": 608,
    "approximate": 180,
    "lost": 314,
    "enumerated": 1102,
    "coverage_pct": 55.172413793103445,
}

TFT_HEADER = {
    "coverage": {
        "zz@live-A": {"session": 1.0, "spread_percentile": 0.5, "adx": 0.9},
    },
    "excluded_features": {"zz@live-A": ["spread_percentile"]},
}


def _hyp(hid="h-1", source="MINED"):
    return {"hypothesis_id": hid, "novelty_id": f"n-{hid}",
            "payload": {"source_class": source},
            "partition_sha256": f"p-{hid}"}


def _row(verdict, hid="h-1", *, clauses=None, cells=("zz@live-A",),
         source="MINED"):
    attempt = None
    if clauses is not None or cells:
        attempt = {"evaluation_partition": [{"cells": list(cells)}],
                   "paired_comparison": None, "clauses": clauses}
    return CL.build_row(cycle_id="c1", run_id="r1", code_commit="unit-commit",
                        hypothesis=_hyp(hid, source), verdict=verdict,
                        attempted_at_utc="2025-01-20T12:00:00Z",
                        attempt=attempt)


def _full_kwargs(**over):
    kwargs = dict(
        cycle_id="c1", run_id="r1", code_commit="unit-commit",
        ledger_rows=[
            _row("CONVERTED", "h-1"),
            _row("NOT-CONVERTED", "h-2",
                 clauses={"C2_flip_negative_to_positive": "FAIL"}),
            _row("INERT", "h-3"),
            _row("HALT", "h-4", cells=[]),
        ],
        coverage_summary=dict(COV_SUMMARY),
        coverage_manifest_ref="data/bqes2/rsi2-b0/coverage-manifest.json",
        findings_records=None, cells_report=None, tft_header=None,
        evaluation_reads=2, hypotheses_processed=4,
        now=NOW,
    )
    kwargs.update(over)
    return kwargs


# ---------------------------------------------------------------------------
# schema completeness + the never-blank contract (AC2)
# ---------------------------------------------------------------------------
def test_all_blocks_present_on_full_artifact():
    card = SC.build_scorecard(**_full_kwargs())
    assert card["schema"] == "ayumi-scorecard-v1"
    for block in SC.BLOCKS:
        assert block in card, f"missing RSI2-9 block {block}"
        assert card[block]["status"] in ("ok", "insufficient")
    assert card["scorecard_id"] and card["scorecard_ref"].startswith("scorecard-")


def test_insufficient_rows_never_blank_when_inputs_absent():
    """No data at all → every block is an explicit insufficient row with a
    non-empty reason and its value fields carried as explicit nulls."""
    card = SC.build_scorecard(**_full_kwargs(
        ledger_rows=None, coverage_summary=None, coverage_manifest_ref=None,
        findings_records=None, cells_report=None, tft_header=None,
        evaluation_reads=None, hypotheses_processed=None))
    for block in SC.BLOCKS:
        assert card[block]["status"] == "insufficient", block
        assert isinstance(card[block]["reason"], str) and card[block]["reason"], block
    cells = card["cells"]
    assert set(cells) >= {"cells_tested", "qualifiers", "qualifiers_per_100",
                          "denominator_note"}
    assert cells["cells_tested"] is None and cells["qualifiers_per_100"] is None
    assert cells["denominator_note"] == "all cells tested this cycle (RSI2-9 denominator)"
    conv = card["conversions"]
    for key in ("attempts", "converted", "mortality", "clause_failure_histogram"):
        assert key in conv and conv[key] is None, key


# ---------------------------------------------------------------------------
# cells: qualifiers/100
# ---------------------------------------------------------------------------
def test_cells_qualifiers_per_100_math():
    block = SC._cells_block({"cells_tested": 40, "qualifiers": 7})
    assert block["status"] == "ok"
    assert block["qualifiers_per_100"] == pytest.approx(17.5)
    assert block["denominator_note"].startswith("all cells tested this cycle")
    with pytest.raises(ValueError):
        SC._cells_block({"cells_tested": 10, "qualifiers": 11})
    # a zero-cell report is ABSENT data (denominator undefined), not invalid:
    insufficient = SC._cells_block({"cells_tested": 0, "qualifiers": 0})
    assert insufficient["status"] == "insufficient"


# ---------------------------------------------------------------------------
# corpse coverage: RSI2-2 formula
# ---------------------------------------------------------------------------
def test_corpse_coverage_rsi2_formula_recomputed_from_counts():
    block = SC._corpse_coverage_block(dict(COV_SUMMARY), "cov-ref")
    assert block["status"] == "ok"
    assert block["coverage_ratio"] == round(608 / 1102, 6)
    assert block["coverage_pct"] == round(608 / 1102 * 100, 6)
    assert block["manifest_agreement"] is True
    assert block["manifest_recorded_pct"] == pytest.approx(
        COV_SUMMARY["coverage_pct"], abs=1e-6)
    assert block["approximate"] == 180 and block["lost"] == 314


def test_corpse_coverage_insufficient_and_loud_refusals(tmp_path):
    block = SC._corpse_coverage_block(None, None)
    assert block["status"] == "insufficient" and block["coverage_pct"] is None
    foreign = tmp_path / "cov.json"
    foreign.write_text(json.dumps({"schema": "not-b0"}), encoding="utf-8")
    with pytest.raises(ValueError, match="foreign schema"):
        SC.load_coverage_summary(foreign)
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"schema": SC.COVERAGE_MANIFEST_SCHEMA,
                                 "summary": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="missing exactly_replayable"):
        SC.load_coverage_summary(empty)
    with pytest.raises(ValueError, match="empty enumeration"):
        SC._corpse_coverage_block({"enumerated": 0, "exactly_replayable": 0},
                                  None)


# ---------------------------------------------------------------------------
# conversions: reads the B3 ledger EXACTLY (AC3)
# ---------------------------------------------------------------------------
def test_conversions_block_equals_b3_mortality_tally_verbatim():
    rows = _full_kwargs()["ledger_rows"]
    block = SC._conversions_block(rows)
    tally = CL.mortality_tally(rows)
    assert block["status"] == "ok"
    for key, value in tally.items():
        assert block[key] == value, key
    # all-attempts denominator INCLUDING INERT + HALT rows (Rin r1 F1)
    assert block["attempts"] == 4
    assert block["halted"] == 1 and block["inert"] == 1
    assert block["mortality"] == round(1 - 1 / 4, 6)
    assert block["clause_failure_histogram"] == {
        "C2_flip_negative_to_positive": 1}
    assert "INCLUDING INERT and HALT" in block["denominator_note"]


def test_conversions_empty_ledger_ok_vs_absent_ledger_insufficient():
    empty = SC._conversions_block([])
    assert empty["status"] == "ok"
    assert empty["attempts"] == 0 and empty["mortality"] is None
    assert "zero-attempt" in empty["empty_cycle_note"]
    missing = SC._conversions_block(None)
    assert missing["status"] == "insufficient"
    assert "no conversion ledger" in missing["reason"]


# ---------------------------------------------------------------------------
# findings promoted
# ---------------------------------------------------------------------------
def test_findings_promoted_cycle_attribution_via_conversion_links():
    rows = _full_kwargs()["ledger_rows"]
    cycle_ids = {r["ledger_row_id"] for r in rows}
    records = [
        {"verdict": "STABLE-CONFIRMED", "conversion_links": [rows[0]["ledger_row_id"]]},
        {"verdict": "STABLE-CONFIRMED", "conversion_links": ["unrelated-row"]},
        {"verdict": "CONVERTED", "conversion_links": [rows[1]["ledger_row_id"]]},
    ]
    block = SC._findings_block(records, cycle_ids)
    assert block["status"] == "ok"
    assert block["promoted_this_cycle"] == 1
    assert block["store_total_stable_confirmed"] == 2


def test_findings_promoted_missing_store_insufficient_empty_store_ok():
    missing = SC._findings_block(None, {"x"})
    assert missing["status"] == "insufficient"
    empty = SC._findings_block([], {"x"})
    assert empty == {
        "status": "ok", "promoted_this_cycle": 0,
        "store_total_stable_confirmed": 0, "cycle_row_ids_considered": 1,
        "attribution_note": ("cycle attribution via conversion_links matching "
                             "this cycle's B3 ledger row ids; promotions from "
                             "other paths count in the store total only")}


# ---------------------------------------------------------------------------
# compute spent
# ---------------------------------------------------------------------------
def test_compute_spent_counters_with_explicit_unmetered_subrow():
    block = SC._compute_block(2, 4, 4)
    assert block["status"] == "ok"
    assert block["evaluation_reads"] == 2
    assert block["hypotheses_processed"] == 4
    assert block["conversion_attempts"] == 4
    assert block["compute_seconds"]["status"] == "insufficient"
    assert "B6" in block["compute_seconds"]["reason"]
    assert SC._compute_block(None, None, None)["status"] == "insufficient"


def test_meta_test_block_insufficient_without_records():
    """B5-2 (card 22edd02c) implemented the block; without per-hypothesis
    floor-evaluation records (B6 runner wiring), it stays an explicit
    insufficient with the card reference — never a blank field."""
    card = SC.build_scorecard(**_full_kwargs())
    block = card["meta_test"]
    assert block["status"] == "insufficient"
    assert "22edd02c" in block["reason"]
    assert "Newcombe hybrid-score" in block["method_note"]
    assert block["decision"]["status"] == "insufficient"


# ---------------------------------------------------------------------------
# B5-2: meta_test block integrated (card 22edd02c) — appended integration tests
# ---------------------------------------------------------------------------
from rsi_v2 import metatest as MT  # noqa: E402


def _mt_rec(hid, source, tested, survived):
    return {"hypothesis_id": hid, "source_class": source,
            "tested": tested, "survived": survived}


def _meta_records():
    """3/3 matched budget: MINED 2/3 survive vs prior 2/3 (diff 0.0)."""
    return [
        _mt_rec("h-mined-1", "MINED", True, True),
        _mt_rec("h-mined-2", "MINED", True, True),
        _mt_rec("h-mined-3", "MINED", True, False),
        _mt_rec("h-adv-1", "ADVERSARIAL", True, True),
        _mt_rec("h-style-1", "STYLE-LENS", True, False),
        _mt_rec("h-own-1", "OWNER", True, True),
    ]


def test_build_scorecard_meta_test_full_accounting():
    card = SC.build_scorecard(**_full_kwargs(meta_test_records=_meta_records(),
                                             meta_test_cycle_number=2))
    block = card["meta_test"]
    assert block["status"] == "ok"
    assert "Newcombe hybrid-score" in block["method_note"]
    assert "first evaluation" in block["survival_endpoint_note"]
    mined, prior = block["arms"]["mined"], block["arms"]["prior"]
    assert (mined["hypotheses"], mined["tested"], mined["survived"]) == (3, 3, 2)
    assert (prior["hypotheses"], prior["tested"], prior["survived"]) == (3, 3, 2)
    assert block["equal_budget"]["status"] == "matched"
    assert block["equal_budget"]["matched_budget"] == 3
    assert block["decision_statistic"]["status"] == "ok"
    assert block["decision_statistic"]["difference"] == 0.0
    assert block["decision"]["cycle_number"] == 2
    assert block["decision"]["status"] == "pending"
    assert block["decision"]["thesis_not_supported"] is None
    # schema unchanged: same seven blocks, same header fields
    assert card["schema"] == "ayumi-scorecard-v1"
    assert set(SC.BLOCKS) == {"cells", "corpse_coverage", "conversions",
                              "findings_promoted", "compute_spent",
                              "meta_test", "cohort_denominators"}


def test_build_scorecard_meta_test_shortfall_recorded():
    records = [
        _mt_rec("m1", "MINED", True, True),
        _mt_rec("m2", "MINED", True, False),
        _mt_rec("p1", "ADVERSARIAL", True, True),
        _mt_rec("p2", "STYLE-LENS", True, True),
        _mt_rec("p3", "EXTERNAL", True, False),
        _mt_rec("p4", "OWNER", True, True),
    ]
    block = SC.build_scorecard(
        **_full_kwargs(meta_test_records=records,
                       meta_test_cycle_number=1))["meta_test"]
    assert block["equal_budget"]["status"] == "shortfall"
    assert block["equal_budget"]["shortfall"]["arm"] == "mined"
    assert "RECORDED shortfall" in block["equal_budget"]["shortfall"]["note"]
    # numbers still reported every cycle despite the shortfall (RSI2-9)
    assert block["decision_statistic"]["status"] == "ok"


def test_build_scorecard_meta_test_verdict_at_cycle3():
    kill = ([_mt_rec(f"m{i}", "MINED", True, False) for i in range(10)]
            + [_mt_rec(f"p{i}", "OWNER", True, True) for i in range(10)])
    block = SC.build_scorecard(
        **_full_kwargs(meta_test_records=kill,
                       meta_test_cycle_number=3))["meta_test"]
    assert block["decision"]["status"] == "verdict"
    assert block["decision"]["thesis_not_supported"] is True
    assert block["decision_statistic"]["ci95_upper"] < 0
    save = ([_mt_rec(f"m{i}", "MINED", True, True) for i in range(10)]
            + [_mt_rec(f"p{i}", "OWNER", True, False) for i in range(10)])
    block = SC.build_scorecard(
        **_full_kwargs(meta_test_records=save,
                       meta_test_cycle_number=3))["meta_test"]
    assert block["decision"]["thesis_not_supported"] is False


def test_build_scorecard_meta_test_determinism_and_id():
    """meta_test content is part of the canonical card → different records,
    different scorecard_id; same records, stable id (NFR-1 family)."""
    a = SC.build_scorecard(**_full_kwargs(meta_test_records=_meta_records(),
                                          meta_test_cycle_number=2))
    b = SC.build_scorecard(**_full_kwargs(meta_test_records=_meta_records(),
                                          meta_test_cycle_number=2))
    assert a["scorecard_id"] == b["scorecard_id"]
    c = SC.build_scorecard(**_full_kwargs(meta_test_records=_meta_records(),
                                          meta_test_cycle_number=3))
    assert a["scorecard_id"] != c["scorecard_id"]
    plain = SC.build_scorecard(**_full_kwargs())
    assert plain["scorecard_id"] != a["scorecard_id"]


def test_emit_for_cycle_carries_meta_test_records(tmp_path):
    ledger = tmp_path / "conversion-ledger-c1.jsonl"
    CL.append_row(ledger, _row("CONVERTED", "h-1"))
    out_dir = tmp_path / "cycle"
    path = SC.emit_for_cycle(
        cycle_id="c1", run_id="r1", code_commit="unit-commit",
        out_dir=out_dir, ledger_path=ledger,
        meta_test_records=_meta_records(), meta_test_cycle_number=2,
        now=NOW)
    card = A.verify_json_artifact(path, expected_schema=SC.SCORECARD_SCHEMA)
    block = card["meta_test"]
    assert block["status"] == "ok"
    assert block["arms"]["mined"]["tested"] == 3
    assert block["decision"]["status"] == "pending"
    assert Path(str(path) + ".sha256").exists()
    # without records the emission stays honest-insufficient (B6 wiring)
    path2 = SC.emit_for_cycle(
        cycle_id="c1", run_id="r2", code_commit="unit-commit",
        out_dir=out_dir, ledger_path=ledger, now=NOW)
    card2 = A.verify_json_artifact(path2, expected_schema=SC.SCORECARD_SCHEMA)
    assert card2["meta_test"]["status"] == "insufficient"


def test_meta_test_block_lands_inside_canonical_hash():
    # pin that the meta_test block is hashed into scorecard_id like every
    # other block (determinism contract, B2/B3 convention).
    card = SC.build_scorecard(**_full_kwargs(meta_test_records=_meta_records()))
    body = {k: v for k, v in card.items()
            if k not in ("scorecard_id", "scorecard_ref", "generated_at_utc")}
    import hashlib
    expect = hashlib.sha256(
        json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    assert card["scorecard_id"] == expect
    assert MT.METHOD_NOTE in json.dumps(card["meta_test"])


# ---------------------------------------------------------------------------
# cohort denominators: RSI2-16 feature-coverage basis (AC4)
# ---------------------------------------------------------------------------
def test_cohort_denominators_state_feature_coverage_basis():
    rows = _full_kwargs()["ledger_rows"]
    block = SC._cohort_block(TFT_HEADER, rows)
    assert block["status"] == "ok"
    assert block["coverage_floor"] == 0.80
    assert block["basis_note"].startswith("feature-coverage basis per cohort")
    by_cohort = {c["cohort"]: c for c in block["cohorts"]}
    assert set(by_cohort) == {"zz@live-A"}  # HALT row carries no cells
    cohort = by_cohort["zz@live-A"]
    assert cohort["status"] == "ok"
    assert cohort["feature_coverage"] == {"adx": 0.9, "session": 1.0,
                                          "spread_percentile": 0.5}
    assert cohort["excluded_features"] == ["spread_percentile"]
    assert "RSI2-16" in cohort["note"]


def test_cohort_denominators_insufficient_without_tft_and_unknown_cohort():
    rows = _full_kwargs()["ledger_rows"]
    block = SC._cohort_block(None, rows)
    assert block["status"] == "insufficient"
    assert block["referenced_cohorts"] == ["zz@live-A"]
    assert block["cohorts"] == []
    partial = SC._cohort_block(
        {"coverage": {}, "excluded_features": {}}, rows)
    assert partial["status"] == "ok"
    assert partial["cohorts"][0]["status"] == "insufficient"
    assert partial["cohorts"][0]["reason"]


# ---------------------------------------------------------------------------
# determinism: wall clock lives in the header only (B2/B3 convention)
# ---------------------------------------------------------------------------
def test_determinism_scorecard_id_ignores_wall_clock():
    early = SC.build_scorecard(**_full_kwargs(now=NOW))
    late = SC.build_scorecard(**_full_kwargs(now=NOW + timedelta(hours=1)))
    assert early["generated_at_utc"] != late["generated_at_utc"]
    assert early["scorecard_id"] == late["scorecard_id"]
    a = copy.deepcopy(early)
    b = copy.deepcopy(late)
    a.pop("generated_at_utc")
    b.pop("generated_at_utc")
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_scorecard_id_matches_canonical_recompute():
    card = SC.build_scorecard(**_full_kwargs())
    body = {k: v for k, v in card.items()
            if k not in ("scorecard_id", "scorecard_ref", "generated_at_utc")}
    import hashlib
    expect = hashlib.sha256(
        json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    assert card["scorecard_id"] == expect
    assert card["scorecard_ref"] == f"scorecard-{expect[:12]}"


# ---------------------------------------------------------------------------
# writes: atomic + sha256 sidecar (B1 helpers), schema-guarded
# ---------------------------------------------------------------------------
def test_write_scorecard_atomic_sidecar_and_verified_roundtrip(tmp_path):
    card = SC.build_scorecard(**_full_kwargs())
    out = tmp_path / "scorecard.json"
    sha = SC.write_scorecard(card, out)
    assert (tmp_path / "scorecard.json.sha256").exists()
    assert sha == A.sha256_file(out)
    back = A.verify_json_artifact(out, expected_schema=SC.SCORECARD_SCHEMA)
    assert back == card
    with pytest.raises(ValueError, match="foreign schema"):
        SC.write_scorecard({"schema": "other"}, out)


# ---------------------------------------------------------------------------
# emit_for_cycle: disk plumbing (absent inputs → insufficient blocks)
# ---------------------------------------------------------------------------
def test_emit_for_cycle_writes_verified_artifact_from_disk_inputs(tmp_path):
    ledger = tmp_path / "conversion-ledger-c1.jsonl"
    row = _row("CONVERTED", "h-1")
    CL.append_row(ledger, row)
    findings = tmp_path / "findings-v2.jsonl"
    ledger_v2.record_verdict(
        "h-1", "STABLE-CONFIRMED", [], store_path=findings, source_class="MINED",
        novelty_id="n-h-1", partition_record_ref="p-h-1",
        conversion_links=[row["ledger_row_id"]], now=NOW)
    cov = tmp_path / "coverage-manifest.json"
    cov.write_text(json.dumps({"schema": SC.COVERAGE_MANIFEST_SCHEMA,
                               "summary": COV_SUMMARY}), encoding="utf-8")
    out_dir = tmp_path / "cycle"
    path = SC.emit_for_cycle(
        cycle_id="c1", run_id="r1", code_commit="unit-commit",
        out_dir=out_dir, ledger_path=ledger, findings_store_path=findings,
        tft_dir=None, coverage_manifest_path=cov,
        run_summary={"evaluation_reads": 1, "hypotheses": [{"hypothesis_id": "h-1"}]},
        now=NOW)
    assert path == out_dir / "runs" / "r1" / "scorecard.json"
    card = A.verify_json_artifact(path, expected_schema=SC.SCORECARD_SCHEMA)
    assert card["conversions"]["attempts"] == 1
    assert card["conversions"]["converted"] == 1
    assert card["corpse_coverage"]["coverage_pct"] == round(608 / 1102 * 100, 6)
    assert card["findings_promoted"]["promoted_this_cycle"] == 1
    assert card["compute_spent"]["hypotheses_processed"] == 1
    assert card["cohort_denominators"]["status"] == "insufficient"
    assert card["cells"]["status"] == "insufficient"
    assert card["meta_test"]["status"] == "insufficient"


def test_emit_for_cycle_all_absent_inputs_still_emits_honest_artifact(tmp_path):
    path = SC.emit_for_cycle(
        cycle_id="c9", run_id="r9", code_commit="unit-commit",
        out_dir=tmp_path, ledger_path=tmp_path / "nope.jsonl",
        findings_store_path=tmp_path / "no-findings.jsonl",
        tft_dir=None, coverage_manifest_path=tmp_path / "no-cov.json",
        run_summary=None, now=NOW)
    card = A.verify_json_artifact(path, expected_schema=SC.SCORECARD_SCHEMA)
    for block in SC.BLOCKS:
        assert card[block]["status"] == "insufficient", block
        assert card[block]["reason"], block
    assert (Path(str(path) + ".sha256")).exists()


def test_default_coverage_manifest_path_anchors_repo_root():
    """HIGH-1 (Rin r1): the DEFAULT manifest anchor is the repo root
    (parents[2] family convention), NOT scripts/ (parents[1]) — the
    auto-wired convert.py hook never passes coverage_manifest_path, so a
    scripts/-anchored default resolved <repo>/scripts/data/bqes2/...
    (nonexistent) and corpse_coverage never populated in the production
    path while the real manifest sits at <repo>/data/bqes2/...."""
    expected = REPO / "data" / "bqes2" / "rsi2-b0" / "coverage-manifest.json"
    assert SC.default_coverage_manifest_path() == expected
    # same parents[2] anchor as the module-family convention (mine.py's REPO)
    assert SC.REPO_ROOT == REPO


def test_emit_for_cycle_default_manifest_goes_through_the_helper(
        tmp_path, monkeypatch):
    """Wiring proof: with NO explicit coverage_manifest_path, emit_for_cycle
    loads coverage through default_coverage_manifest_path() — corpse_coverage
    is ok against whatever that helper anchors (HIGH-1 regression guard: an
    inline parents[1] expression would bypass the patched helper and fail
    this test with status=insufficient)."""
    manifest = tmp_path / "coverage-manifest.json"
    manifest.write_text(json.dumps({"schema": SC.COVERAGE_MANIFEST_SCHEMA,
                                    "summary": COV_SUMMARY}), encoding="utf-8")
    monkeypatch.setattr(SC, "default_coverage_manifest_path",
                        lambda: manifest)
    path = SC.emit_for_cycle(
        cycle_id="c-def", run_id="r-def", code_commit="unit-commit",
        out_dir=tmp_path / "cycle", ledger_path=tmp_path / "nope.jsonl",
        findings_store_path=None, tft_dir=None,
        run_summary=None, now=NOW)
    card = A.verify_json_artifact(path, expected_schema=SC.SCORECARD_SCHEMA)
    cc = card["corpse_coverage"]
    assert cc["status"] == "ok"
    assert cc["exactly_replayable"] == 608
    assert cc["enumerated_cells"] == 1102
    assert cc["coverage_pct"] == round(608 / 1102 * 100, 6)
    assert cc["manifest_recorded_pct"] == 55.172414
    assert cc["manifest_agreement"] is True


def test_manifest_ref_repo_relative_under_repo_root(tmp_path):
    """LOW-1 (Rin r1): manifest_ref carried in the artifact body (and hashed
    into scorecard_id) is repo-relative when the manifest lives under
    REPO_ROOT — bodies stay stable across checkouts/install locations;
    outside paths keep their absolute form (fallback)."""
    inside = REPO / "data" / "bqes2" / "rsi2-b0" / "coverage-manifest.json"
    assert SC._manifest_ref(inside) == "data/bqes2/rsi2-b0/coverage-manifest.json"
    outside = tmp_path / "coverage-manifest.json"
    assert SC._manifest_ref(outside) == str(outside.resolve())


# ---------------------------------------------------------------------------
# m2: the additive cycle-completion hook in convert.run_cycle (card b97edb24)
# ---------------------------------------------------------------------------
from rsi_v2 import conversion as CV  # noqa: E402
from rsi_v2 import convert  # noqa: E402

from tests.unit.rsi_v2.test_conversion_ledger import _e2e_fixture  # noqa: E402


def _run_hook_cycle(tmp_path, *, run_id="hook-run", cap_eval=None):
    fx = _e2e_fixture(tmp_path)
    ledger = tmp_path / "conversions" / "conversion-ledger-2026-11-25.jsonl"
    calls = {"n": 0}

    def counting(**kwargs):
        calls["n"] += 1
        return CV.evaluate(**kwargs)

    summary = convert.run_cycle(
        cycle_id="2026-11-25", backlog_dir=fx["backlog"], tft_dir=fx["tft_dir"],
        registry_path=fx["registry_path"], out_dir=tmp_path / "cycle",
        ledger_path=ledger, findings_store_path=tmp_path / "findings-v2.jsonl",
        run_id=run_id, code_commit="unit-commit", now=NOW,
        rr_floor_hash="unit-floor-hash", evaluate_fn=counting)
    return summary, tmp_path / "cycle" / "runs" / run_id / "scorecard.json"


def test_cycle_hook_emits_scorecard_next_to_summary(tmp_path, capsys):
    summary, sc_path = _run_hook_cycle(tmp_path)
    assert summary["cycle_blocked"] is False and summary["attempts"] == 3
    assert "[scorecard] emitted" in capsys.readouterr().out
    card = A.verify_json_artifact(sc_path, expected_schema=SC.SCORECARD_SCHEMA)
    assert card["cycle_id"] == "2026-11-25" and card["run_id"] == "hook-run"
    # mortality block mirrors the B3 ledger exactly (same tally the summary
    # carries — all-attempts denominator incl. INERT + HALT rows)
    assert card["conversions"]["attempts"] == summary["attempts"] == 3
    assert card["conversions"]["mortality"] == summary["mortality"]
    assert card["conversions"]["inert"] == 1 and card["conversions"]["halted"] == 0
    # compute spent rides the run summary
    assert card["compute_spent"]["hypotheses_processed"] == 3
    assert card["compute_spent"]["evaluation_reads"] == 2
    # the fixture TFT exists -> RSI2-16 cohort basis consulted for the
    # referenced cells; B6-dependent blocks stay honestly insufficient
    assert card["cohort_denominators"]["status"] == "ok"
    assert "zz@live-A" in card["cohort_denominators"]["referenced_cohorts"]
    assert card["cells"]["status"] == "insufficient"
    assert card["meta_test"]["status"] == "insufficient"


def test_cycle_hook_failure_does_not_change_cycle_behavior(tmp_path, capsys,
                                                           monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("scorecard backend down")

    monkeypatch.setattr(SC, "emit_for_cycle", boom)
    summary, sc_path = _run_hook_cycle(tmp_path)
    captured = capsys.readouterr()
    assert summary["cycle_blocked"] is False and summary["attempts"] == 3
    assert summary["mortality"] == round(1 - 1 / 3, 6)
    assert summary["evaluation_reads"] == 2
    assert not sc_path.exists()  # nothing half-written
    assert "WARN emission failed" in captured.err
    assert "[scorecard] emitted" not in captured.out


def test_cycle_cli_hook_smoke(tmp_path):
    """CLI path (m2 smoke): the hook fires on the real main() path. The unit
    fixture pins a fake R:R floor hash, so the REAL CV.evaluate HALTs the
    cycle (FloorDriftError, exit 1) — and S4 requires the scorecard to emit
    EVERY cycle regardless: the artifact must mirror the summary tally of
    the blocked cycle exactly."""
    fx = _e2e_fixture(tmp_path)
    rc = convert.main([
        "--cycle-id", "2026-11-25", "--backlog-dir", str(fx["backlog"]),
        "--tft-dir", str(fx["tft_dir"]), "--registry-path",
        str(fx["registry_path"]), "--out-dir", str(tmp_path / "cycle-cli"),
        "--ledger-path", str(tmp_path / "cli-ledger.jsonl"),
        "--findings-store", str(tmp_path / "cli-findings.jsonl"),
        "--run-id", "cli-run", "--code-commit", "unit-commit",
        "--now", "2025-01-20T12:00:00Z"])
    assert rc == 1  # floor-drift HALT (fixture-pinned fake hash vs real)
    summary = json.loads((tmp_path / "cycle-cli" / "runs" / "cli-run"
                          / "summary.json").read_text(encoding="utf-8"))
    assert summary["cycle_blocked"] is True and summary["halted"] == 1
    card = A.verify_json_artifact(
        tmp_path / "cycle-cli" / "runs" / "cli-run" / "scorecard.json",
        expected_schema=SC.SCORECARD_SCHEMA)
    tally = CL.mortality_tally(CL.read_rows(tmp_path / "cli-ledger.jsonl"))
    for key in ("attempts", "converted", "not_converted", "inert", "halted",
                "mortality"):
        assert card["conversions"][key] == tally[key], key
    assert card["conversions"]["halted"] == 1
    assert card["conversions"]["status"] == "ok"


# ---------------------------------------------------------------------------
# B6-1 integration (card 217e0657 — appended by m3, append-only): the v2
# cycle runner composes scorecards through the LANDED pure builders above
# (scorecard.py untouched) and the published artifact must CARRY the
# feed-quality provenance field (round-2 amendment 2) while scorecard_id
# stays verifiable with the landed scorer; meta_test carries the runner's
# REAL per-cycle records. Fixtures are synthetic — no anchor values ship.
# ---------------------------------------------------------------------------
def _b61_synth_tft(tmp_path: Path) -> Path:
    import json as _json
    tft_dir = tmp_path / "workspace" / "tft"
    tft_dir.mkdir(parents=True, exist_ok=True)
    header = {
        "schema": "ayumi-tft-header-v1", "tft_schema": "tft_trade_v1",
        "coverage": {"zz@IS": {"session": 1.0, "spread_percentile": 0.5,
                                "adx": 0.9}},
        "provenance_notes": {}, "cells": {},
        "excluded_features": {"zz@IS": ["spread_percentile"]},
    }
    (tft_dir / "tft_header.json").write_text(
        _json.dumps(header, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (tft_dir / "tft_trade_v1.jsonl").write_text("", encoding="utf-8")
    A.write_checksum_sidecar(tft_dir / "tft_header.json")
    A.write_checksum_sidecar(tft_dir / "tft_trade_v1.jsonl")
    return tft_dir


def _b61_fake_convert(tmp_path: Path, rows_spec):
    """Minimal B3 step fake: writes real-shaped conversion-ledger rows and
    returns a run summary shaped like convert.run_cycle's."""
    from rsi_v2 import conversion_ledger as CL

    def convert(*, cycle_id, ledger_path, run_id, **kwargs):
        for hyp, verdict, source_class in rows_spec:
            CL.append_row(Path(ledger_path), {
                "schema": CL.ROW_SCHEMA, "cycle_id": cycle_id,
                "run_id": run_id, "ledger_row_id": f"row-{hyp}",
                "hypothesis_id": hyp, "source_class": source_class,
                "verdict": verdict})
        return {"run_id": run_id, "cycle_id": cycle_id,
                "no_eligible_hypotheses": not rows_spec, "attempts": 1,
                "converted": 1, "not_converted": 0, "inert": 0, "halted": 0,
                "mortality": 0.0, "clause_failure_histogram": {},
                "cycle_blocked": False, "halt_reason": None, "refusals": [],
                "hypotheses": [{"hypothesis_id": h} for h, _, _ in rows_spec],
                "evaluation_reads": 1, "ledger_path": str(ledger_path)}
    return convert


def _b61_fake_mine(argv):
    import json as _json
    from pathlib import Path as _P
    out = _P(argv[argv.index("--out-dir") + 1])
    profile = out / "profile-0001" / "profile.json"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}\n", encoding="utf-8")
    print(_json.dumps({"batch_id": "b61-fake-batch", "profile": str(profile),
                       "splits_enumerated": 1, "calibration_passing": 0,
                       "quarantined": 1, "registry": "",
                       "homogeneous_corpse": False}, sort_keys=True))
    return 0


def test_b61_runner_scorecard_carries_feed_quality_and_real_records(tmp_path):
    """The published artifact carries feed_quality; scorecard_id recomputes
    with the LANDED scorer over the extended body; meta_test has real arms
    (runner-fed records) and the kill-line inputs are flagged, not blank."""
    from rsi_v2 import cycle_runner as CR
    out_dir = tmp_path / "workspace"
    tft = _b61_synth_tft(tmp_path)
    result = CR.run_cycle(
        cycle_id="2025-06-01", tft_dir=tft, backlog_dir=tmp_path / "backlog",
        out_dir=out_dir, probe_what="calendar lens", probe_why="prior gap",
        cycle_ledger_path=tmp_path / "cycle-ledger.jsonl",
        registry_path=tmp_path / "registry.json",
        conversions_dir=out_dir / "conversions",
        findings_store_path=tmp_path / "findings-v2.jsonl",
        mine_fn=_b61_fake_mine,
        convert_fn=_b61_fake_convert(tmp_path,
                                     [("h1", "CONVERTED", "MINED"),
                                      ("h2", "NOT-CONVERTED", "ADVERSARIAL")]),
        gate_fn=lambda p, prior_hash=None: ({"governance": {}}, "stub"),
        now=NOW, code_commit="c0ffee00")
    card = json.loads(Path(result["scorecard_path"]).read_text(
        encoding="utf-8"))
    # feed-quality provenance present in the PUBLISHED body
    assert card["feed_quality"]["status"] == "ok"
    assert card["feed_quality"]["mode"] == "cycle-close-integrity"
    assert card["feed_quality"]["kill_line_note"]
    # identity remains verifiable with the landed scorer (body-wide hash)
    assert card["scorecard_id"] == SC.scorecard_id(card)
    assert card["scorecard_ref"] == f"scorecard-{card['scorecard_id'][:12]}"
    # real records feed: arms populated from the cycle's ledger rows
    assert card["meta_test"]["status"] == "ok"
    assert card["meta_test"]["arms"]["mined"] == {
        "hypotheses": 1, "tested": 1, "survived": 1, "survival_rate": 1.0}
    assert card["meta_test"]["arms"]["prior"]["tested"] == 1
    # ledger row carries the SAME feed_quality block
    assert result["ledger_row"]["feed_quality"] == card["feed_quality"]


def test_b61_degraded_feed_quality_travels_with_the_artifact(tmp_path):
    """An unverifiable interior input is FLAGGED on the published scorecard
    (status degraded) — the RSI2-9 kill-line never computes unflagged."""
    from rsi_v2 import cycle_runner as CR
    out_dir = tmp_path / "workspace"
    tft = _b61_synth_tft(tmp_path)
    (tft / "tft_header.json.sha256").unlink()  # unverified input
    result = CR.run_cycle(
        cycle_id="2025-06-01", tft_dir=tft, backlog_dir=tmp_path / "backlog",
        out_dir=out_dir, probe_what="calendar lens", probe_why="prior gap",
        cycle_ledger_path=tmp_path / "cycle-ledger.jsonl",
        registry_path=tmp_path / "registry.json",
        conversions_dir=out_dir / "conversions",
        findings_store_path=tmp_path / "findings-v2.jsonl",
        mine_fn=_b61_fake_mine,
        convert_fn=_b61_fake_convert(tmp_path, []),
        gate_fn=lambda p, prior_hash=None: ({"governance": {}}, "stub"),
        now=NOW, code_commit="c0ffee00")
    card = json.loads(Path(result["scorecard_path"]).read_text(
        encoding="utf-8"))
    assert card["feed_quality"]["status"] == "degraded"
    assert any(c["status"] == "unverified"
               for c in card["feed_quality"]["checks"])
    assert card["scorecard_id"] == SC.scorecard_id(card)
    assert result["ledger_row"]["feed_quality"]["status"] == "degraded"
