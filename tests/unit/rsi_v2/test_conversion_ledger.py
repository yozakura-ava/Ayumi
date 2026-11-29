"""B3 ledger + CLI + end-to-end red-side proofs (m3 of card 0be893a9).

All-attempts ledger completeness (failing conversions REPORTED not dropped),
mortality tally, findings-ledger v2 write-back bridge with conversion_links,
determinism (byte-identical bodies, header wall-clock normalized), honest
empty cycle, partition-violation cycle block (no further attempts), and the
real-data smoke against today's zero-intake backlog (design §9, §11, §12
B3-3 exit proof).
"""

import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import (
    backlog_intake,  # noqa: E402
    convert,  # noqa: E402
    ledger_v2,  # noqa: E402
)
from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import conversion as CV  # noqa: E402
from rsi_v2 import conversion_ledger as CL  # noqa: E402

from tests.unit.rsi_v2.test_conversion import STACK, _eval_rows  # noqa: E402
from tests.unit.rsi_v2.test_eligibility import EVAL_WINDOW, _make_lock  # noqa: E402
from tests.unit.rsi_v2.test_filterlab import (  # noqa: E402
    _build_tft_multi,
    _hypothesis,
    _lab_rows,
    _registry,
)

NOW = datetime(2025, 1, 20, 12, 0, 0, tzinfo=timezone.utc)


def _attempt(tmp_path, rows, *, stack=STACK, rr="unit-floor-hash"):
    """A real evaluate() attempt against a real lock (m2 path)."""
    s = _make_lock(tmp_path, rows=[r for r in _lab_rows()
                                   if r["cell_id"] == "zz@IS"] + rows,
                   hypothesis=_hypothesis(rows_for_eval=EVAL_WINDOW,
                                          cells=("zz@live-A",)))
    attempt = CV.evaluate(tft_dir=s["tft_dir"], hypothesis=s["hypothesis"],
                          lock=s["lock"], lock_path=s["lock_path"], stack=stack,
                          registry_path=s["registry_path"], rr_floor_hash=rr)
    return s, attempt


def test_failing_conversion_reported_not_dropped(tmp_path):
    """Red-side proof (§11): planted stack, Δ=+0.03, no flip → the
    NOT-CONVERTED row is PRESENT with clause detail, counted in the mortality
    tally, and written back with conversion_links=[row_id]."""
    # before −0.05 → after −0.02: no flip, delta +0.03 (§9 L144 territory)
    rows = _eval_rows(before_a=-0.6, kept=-0.02)
    s, attempt = _attempt(tmp_path, rows)
    assert attempt["verdict"] == "NOT-CONVERTED"
    ledger_path = tmp_path / "conversion-ledger-2026-11-25.jsonl"
    row = CL.build_row(cycle_id="2026-11-25", run_id="unit-run",
                       code_commit="unit-commit", hypothesis=s["hypothesis"],
                       verdict=attempt["verdict"], attempted_at_utc="2025-01-20T12:00:00Z",
                       stack_id=STACK["stack_id"], lock=s["lock"],
                       lock_path=s["lock_path"], attempt=attempt,
                       failure_reason=attempt["failure_reason"])
    CL.append_row(ledger_path, row)
    stored = CL.read_rows(ledger_path)
    assert len(stored) == 1
    assert stored[0]["verdict"] == "NOT-CONVERTED"
    assert stored[0]["clauses"]["C2_flip_negative_to_positive"] == "FAIL"
    assert stored[0]["clauses"]["C3_min_effect_delta_ge_0_10R"] == "PASS"
    assert "no flip" in stored[0]["failure_reason"]
    tally = CL.mortality_tally(stored)
    assert tally["attempts"] == 1 and tally["not_converted"] == 1
    assert tally["converted"] == 0 and tally["mortality"] == 1.0
    assert tally["clause_failure_histogram"] == \
        {"C2_flip_negative_to_positive": 1}
    v2 = CL.write_back(stored[0], s["hypothesis"],
                       store_path=tmp_path / "findings-ledger-v2.jsonl")
    assert v2["conversion_links"] == [stored[0]["ledger_row_id"]]
    assert v2["verdict"] == "NOT-CONVERTED"
    on_disk = ledger_v2.read_ledger(tmp_path / "findings-ledger-v2.jsonl")
    assert len(on_disk) == 1 and on_disk[0]["conversion_links"]


def test_all_attempts_completeness_and_tally(tmp_path):
    """CONVERTED + NOT-CONVERTED + INERT + HALT rows all land; the tally is
    the single mortality denominator (RSI2-9)."""
    rows = _eval_rows(before_a=-0.6, kept=0.5)  # converts
    s, attempt = _attempt(tmp_path, rows)
    hyp = s["hypothesis"]
    made = [
        CL.build_row(cycle_id="c", run_id="r", code_commit="cc", hypothesis=hyp,
                     verdict="CONVERTED", attempted_at_utc="2025-01-20T12:00:00Z",
                     stack_id=STACK["stack_id"], lock=s["lock"],
                     lock_path=s["lock_path"], attempt=attempt),
        CL.build_row(cycle_id="c", run_id="r", code_commit="cc", hypothesis=hyp,
                     verdict="INERT", attempted_at_utc="2025-01-20T12:00:00Z",
                     failure_reason="inert stack (no evaluation read, Q8)"),
        CL.build_row(cycle_id="c", run_id="r", code_commit="cc", hypothesis=hyp,
                     verdict="HALT", attempted_at_utc="2025-01-20T12:00:00Z",
                     failure_reason="partition violation at conversion"),
    ]
    path = tmp_path / "ledger.jsonl"
    for row in made:
        CL.append_row(path, row)
    stored = CL.read_rows(path)
    assert [r["verdict"] for r in stored] == ["CONVERTED", "INERT", "HALT"]
    assert stored[2]["conversion_ref"].startswith("conv-")
    tally = CL.mortality_tally(stored)
    assert tally == {"attempts": 3, "converted": 1, "not_converted": 0,
                     "inert": 1, "halted": 1, "mortality": round(1 - 1 / 3, 6),
                     "clause_failure_histogram": {}}
    empty = CL.mortality_tally([])
    assert empty["attempts"] == 0 and empty["mortality"] is None


def test_row_schema_exact(tmp_path):
    s, attempt = _attempt(tmp_path, _eval_rows())
    row = CL.build_row(cycle_id="c", run_id="r", code_commit="cc",
                       hypothesis=s["hypothesis"], verdict="CONVERTED",
                       attempted_at_utc="2025-01-20T12:00:00Z",
                       stack_id=STACK["stack_id"], lock=s["lock"],
                       lock_path=s["lock_path"], attempt=attempt)
    assert set(row) == {
        "schema", "ledger_row_id", "cycle_id", "run_id", "code_commit",
        "attempted_at_utc", "hypothesis_id", "novelty_id", "source_class",
        "stack_id", "eligibility_lock", "evaluation_partition",
        "paired_comparison", "clauses", "verdict", "failure_reason",
        "conversion_ref", "before_after_artifact_refs"}
    assert set(row["eligibility_lock"]) == {"lock_ref", "population_sha256",
                                            "verified"}
    assert row["conversion_ref"] == f"conv-{row['ledger_row_id'][:12]}"


def test_determinism_byte_identical_bodies(tmp_path):
    """NFR-1: identical inputs → identical row ids + byte-identical bodies
    with the wall-clock header normalized; stack sets identical too."""
    from rsi_v2 import filterlab as FL

    def run(tag):
        out = tmp_path / tag
        s, attempt = _attempt(out, copy.deepcopy(_eval_rows()))
        row = CL.build_row(cycle_id="c", run_id="same-run", code_commit="cc",
                           hypothesis=s["hypothesis"], verdict="CONVERTED",
                           attempted_at_utc="2025-01-20T12:00:00Z",
                           stack_id=STACK["stack_id"], lock=s["lock"],
                           lock_path=Path("locks/c/hyp.json"),  # relative (NFR-1)
                           attempt=attempt)
        CL.append_row(out / "ledger.jsonl", row)
        # also re-run selection to compare the stack set byte-for-byte
        registry = json.loads(s["registry_path"].read_text(encoding="utf-8"))
        FL.select_stack(rows=list(C.iter_rows(s["tft_dir"])),
                        header=C.open_tft(s["tft_dir"]),
                        hypothesis=s["hypothesis"], registry=registry,
                        out_dir=out, cycle_id="c", run_id="same-run",
                        code_commit="cc")
        return row, out

    row1, out1 = run("det1")
    row2, out2 = run("det2")
    assert row1["ledger_row_id"] == row2["ledger_row_id"]
    b1 = json.loads((out1 / "ledger.jsonl").read_text(encoding="utf-8").splitlines()[0])
    b2 = json.loads((out2 / "ledger.jsonl").read_text(encoding="utf-8").splitlines()[0])
    for blob in (b1, b2):
        blob["attempted_at_utc"] = "<normalized>"
    assert b1 == b2
    s1 = sorted(p.read_bytes() for p in
                (out1 / "stacks" / "c").rglob("stack-*.json"))
    s2 = sorted(p.read_bytes() for p in
                (out2 / "stacks" / "c").rglob("stack-*.json"))
    assert s1 == s2 and s1, "stack set byte-identical across runs"


# ---------------------------------------------------------------------------
# end-to-end: registered hypotheses via the REAL intake chain (Q6 door)
# ---------------------------------------------------------------------------
def _intake_payload(*, cycle_id, family, span_refs, evaluation, feature_predicates,
                    direction="loser"):
    return {
        "schema": backlog_intake.BACKLOG_SCHEMA,
        "proposed_by": "e2e-test", "cycle_id": cycle_id,
        "source_class": "MINED",
        "tuple": {"feature_predicates": feature_predicates,
                  "direction": direction,
                  "population": {"family": family, "cohort_mode": "family-pool"}},
        "consensus_prior": {"why_here": "mined anomaly", "why_now": "cycle ready",
                            "citations": ["unit"]},
        "partitions": {"discovery": {"span_refs": span_refs},
                       "registration": {"frozen_gates": {
                           "rr_floor_hash": "unit-floor-hash",
                           "config_hash": "unit-config",
                           "population_lock": "unit-lock"}},
                       "evaluation": evaluation},
        "preregistration": {"hypothesis_statement": "e2e statement",
                            "test_plan_ref": "e2e-plan",
                            "minimum_effect_r": 0.10},
    }


def _homogeneous_rows():
    """A 'ww' discovery cohort with NO removable structure: every candidate
    keeps a balanced population (delta 0) → greedy plateaus at the empty
    stack → the honest INERT/no-effective-stack path (design §1.7)."""
    from tests.unit.rsi_v2.test_eligibility import _eval_row

    rows = []
    for i in range(60):
        row = _eval_row(500 + i, "ww@IS", hour=8, outcome=-0.5,
                        entry=f"2024-09-09T0{8}:15:00+00:00")
        # CONSTANT outcomes: every remove-only candidate keeps the same mean
        # (delta exactly 0) -> greedy plateaus at the empty stack -> the honest
        # INERT/no-effective-stack path (design §1.7). Axis overrides keep the
        # candidate universe wide (the vocabulary is exercised, not the wins).
        row["features"]["htf_alignment"] = "aligned"
        row["features"]["session"] = "london"
        row["features"]["day_of_week"] = "Mon"
        row["features"]["atr_regime"] = "expanding"
        row["features"]["vwap255_side"] = "premium"
        row["features"]["adx14_direction"] = "up"
        rows.append(row)
    return rows


def _e2e_fixture(tmp_path):
    from tests.unit.rsi_v2.test_eligibility import _eval_row

    discovery_zz = [r for r in _lab_rows() if r["cell_id"] == "zz@IS"]
    eval_conv = _eval_rows(before_a=-0.6, kept=0.5)  # converts cleanly
    eval_thin = _eval_rows(before_a=-0.14, kept=0.05, cell="zz@live-B")  # Δ +0.095
    eval_ww = []
    for i in range(30):
        eval_ww.append(_eval_row(700 + i, "ww@live", hour=8, outcome=0.1,
                                 entry="2025-01-14T08:15:00+00:00"))
    discovery_ww = _homogeneous_rows()
    tft_dir, header = _build_tft_multi(tmp_path, {
        "zz@IS": discovery_zz, "ww@IS": discovery_ww,
        "zz@live-A": eval_conv, "zz@live-B": eval_thin,
        "ww@live": eval_ww})
    _reg, reg_path = _registry(discovery_zz + discovery_ww, header, tmp_path)
    registry = json.loads(Path(reg_path).read_text(encoding="utf-8"))

    backlog = tmp_path / "backlog_v2"
    backlog.mkdir()
    payloads = [
        _intake_payload(cycle_id="2026-11-25", family="zz", span_refs=["zz"],
                        evaluation=[{"source_class": "live-emitted",
                                     "window": EVAL_WINDOW,
                                     "cells": ["zz@live-A"]}],
                        feature_predicates=[{"feature": "entry_hour",
                                             "op": "==", "value": 2}]),
        _intake_payload(cycle_id="2026-11-25", family="zz", span_refs=["zz"],
                        evaluation=[{"source_class": "live-emitted",
                                     "window": EVAL_WINDOW,
                                     "cells": ["zz@live-B"]}],
                        feature_predicates=[{"feature": "entry_hour",
                                             "op": "==", "value": 2},
                                            {"feature": "atr_tercile",
                                             "op": "==", "value": "T2"}]),
        _intake_payload(cycle_id="2026-11-25", family="ww", span_refs=["ww"],
                        evaluation=[{"source_class": "live-emitted",
                                     "window": EVAL_WINDOW,
                                     "cells": ["ww@live"]}],
                        feature_predicates=[{"feature": "atr_tercile",
                                             "op": "==", "value": "T2"}]),
    ]
    for payload in payloads:
        backlog_intake.register_hypothesis(payload, store_dir=backlog,
                                           registry=registry,
                                           now=datetime(2025, 1, 15,
                                                        tzinfo=timezone.utc))
    return {"tft_dir": tft_dir, "registry_path": Path(reg_path),
            "backlog": backlog}


def test_e2e_cycle_all_attempts_and_mortality(tmp_path):
    """Full CLI cycle: 3 registered hypotheses → CONVERTED + NOT-CONVERTED +
    INERT rows, mortality block, write-back links, exit 0."""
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
        run_id="e2e-run", code_commit="unit-commit", now=NOW,
        rr_floor_hash="unit-floor-hash", evaluate_fn=counting)
    assert summary["cycle_blocked"] is False
    assert summary["attempts"] == 3
    assert summary["converted"] == 1
    assert summary["not_converted"] == 1
    assert summary["inert"] == 1
    assert summary["halted"] == 0
    assert summary["mortality"] == round(1 - 1 / 3, 6)
    assert summary["clause_failure_histogram"] == {
        "C2_flip_negative_to_positive": 1,
        "C3_min_effect_delta_ge_0_10R": 1}
    assert summary["no_eligible_hypotheses"] is False
    # the INERT hypothesis burned NO evaluation read (Q8 red-side proof)
    assert calls["n"] == 2 and summary["evaluation_reads"] == 2
    stored = CL.read_rows(ledger)
    assert len(stored) == 3
    verdicts = sorted(r["verdict"] for r in stored)
    assert verdicts == ["CONVERTED", "INERT", "NOT-CONVERTED"]
    v2 = ledger_v2.read_ledger(tmp_path / "findings-v2.jsonl")
    assert len(v2) == 3
    links = {r["hypothesis_id"]: r["conversion_links"] for r in v2}
    for row in stored:
        assert links[row["hypothesis_id"]] == [row["ledger_row_id"]]
    summary_disk = json.loads(
        (tmp_path / "cycle" / "runs" / "e2e-run" / "summary.json")
        .read_text(encoding="utf-8"))
    assert summary_disk["mortality"] == summary["mortality"]
    assert (tmp_path / "cycle" / "runs" / "e2e-run" / "summary.json.sha256").exists()


def test_e2e_determinism_cycle_bodies(tmp_path):
    """Two full cycles on identical fixtures (fixed run_id/now/commit) →
    byte-identical ledger row bodies after header normalization."""
    runs = []
    for tag in ("run-a", "run-b"):
        fx = _e2e_fixture(tmp_path / tag)
        ledger = tmp_path / tag / "ledger.jsonl"
        convert.run_cycle(cycle_id="2026-11-25", backlog_dir=fx["backlog"],
                          tft_dir=fx["tft_dir"],
                          registry_path=fx["registry_path"],
                          out_dir=tmp_path / tag / "cycle", ledger_path=ledger,
                          findings_store_path=tmp_path / tag / "findings.jsonl",
                          run_id="det-run", code_commit="unit-commit", now=NOW,
                          rr_floor_hash="unit-floor-hash")
        rows = [json.loads(ln) for ln in
                ledger.read_text(encoding="utf-8").splitlines() if ln]
        for r in rows:
            r["attempted_at_utc"] = "<normalized>"
        runs.append(sorted((r["ledger_row_id"], json.dumps(r, sort_keys=True))
                           for r in rows))
    assert runs[0] == runs[1]


def test_e2e_honest_empty_cycle(tmp_path):
    """Zero registered hypotheses → no_eligible_hypotheses report, mortality
    0/0, exit 0 — attempt-less cycles are reported, never fabricated (§1.7)."""
    empty_backlog = tmp_path / "backlog_v2"  # no hypotheses.jsonl at all
    summary = convert.run_cycle(
        cycle_id="2026-11-25", backlog_dir=empty_backlog,
        tft_dir=tmp_path / "nonexistent-tft", registry_path=tmp_path / "no-reg.json",
        out_dir=tmp_path / "cycle", ledger_path=tmp_path / "ledger.jsonl",
        findings_store_path=tmp_path / "findings.jsonl",
        run_id="empty-run", code_commit="unit-commit", now=NOW,
        rr_floor_hash="unit-floor-hash")
    assert summary["no_eligible_hypotheses"] is True
    assert summary["attempts"] == 0 and summary["mortality"] is None
    assert summary["cycle_blocked"] is False


def test_e2e_partition_violation_blocks_cycle(tmp_path):
    """Red-side proof (§11): registry grown into a locked window → HALT row
    naming the span, exit blocked, and NO further attempts after the block."""
    fx = _e2e_fixture(tmp_path)
    reg = json.loads(Path(fx["registry_path"]).read_text(encoding="utf-8"))
    import hashlib as _h

    intruder = {
        "batch_id": "midcycle-batch", "cohort": "zz", "cohort_mode": "family-pool",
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
    Path(fx["registry_path"]).write_text(
        json.dumps(reg, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    ledger = tmp_path / "ledger.jsonl"
    summary = convert.run_cycle(
        cycle_id="2026-11-25", backlog_dir=fx["backlog"], tft_dir=fx["tft_dir"],
        registry_path=fx["registry_path"], out_dir=tmp_path / "cycle",
        ledger_path=ledger, findings_store_path=tmp_path / "findings.jsonl",
        run_id="halt-run", code_commit="unit-commit", now=NOW,
        rr_floor_hash="unit-floor-hash")
    assert summary["cycle_blocked"] is True
    assert "midcycle-batch" in summary["halt_reason"]
    stored = CL.read_rows(ledger)
    assert len(stored) == 1  # the FIRST hypothesis HALTed; nothing followed
    assert stored[0]["verdict"] == "HALT"
    assert "midcycle-batch" in stored[0]["failure_reason"]
    assert summary["halted"] == 1
    v2 = ledger_v2.read_ledger(tmp_path / "findings.jsonl")
    assert len(v2) == 1 and v2[0]["verdict"] == "HALTED"


def test_write_back_retest_clock_preserved(tmp_path):
    """Q8: the retest clock is NEVER reset by a re-verdict."""
    s, attempt = _attempt(tmp_path, _eval_rows())
    hyp = s["hypothesis"]
    store = tmp_path / "findings-v2.jsonl"
    first = CL.build_row(cycle_id="c1", run_id="r1", code_commit="cc",
                         hypothesis=hyp, verdict="NOT-CONVERTED",
                         attempted_at_utc="2025-01-20T12:00:00Z",
                         attempt=attempt)
    CL.write_back(first, hyp, store_path=store, now=NOW)
    second = CL.build_row(cycle_id="c2", run_id="r2", code_commit="cc",
                          hypothesis=hyp, verdict="NOT-CONVERTED",
                          attempted_at_utc="2025-01-21T12:00:00Z",
                          attempt=attempt)
    rec = CL.write_back(second, hyp, store_path=store, now=NOW)
    assert rec["retest_clock_source"] == "preserved"
    assert rec["retest_clock"] is None  # new tuple started clockless; kept verbatim


# ---------------------------------------------------------------------------
# real-data smoke (design §12 B3-3): zero-intake backlog + real registry
# ---------------------------------------------------------------------------
def test_real_data_smoke_zero_intake(tmp_path):
    """The honest real-data run: today's backlog has ZERO registered
    hypotheses → no_eligible_hypotheses, exit 0. Reads the REAL partition
    registry (read-only; the live registry file is untracked, so it lives in
    the main checkout); writes only into the test tmp dir."""
    candidates = [REPO / "data" / "rsi" / "partition_registry.json",
                  Path("/home/<user>/projects/Ayumi/data/rsi/") /
                  "partition_registry.json"]
    registry_path = next((p for p in candidates if p.exists()), None)
    if registry_path is None:
        pytest.skip("real partition registry not present on this checkout")
    summary = convert.run_cycle(
        cycle_id="2026-11-25", backlog_dir=REPO / "data" / "rsi" / "backlog_v2",
        tft_dir=REPO / "data" / "rsi" / "tft",
        registry_path=registry_path, out_dir=tmp_path / "smoke",
        ledger_path=tmp_path / "smoke" / "ledger.jsonl",
        findings_store_path=tmp_path / "smoke" / "findings.jsonl",
        run_id="real-smoke", code_commit="smoke-commit", now=NOW,
        rr_floor_hash="unit-floor-hash")
    assert summary["no_eligible_hypotheses"] is True
    assert summary["attempts"] == 0
    assert summary["cycle_blocked"] is False
    assert json.loads((tmp_path / "smoke" / "runs" / "real-smoke" /
                       "summary.json").read_text(encoding="utf-8"))[
        "no_eligible_hypotheses"] is True
