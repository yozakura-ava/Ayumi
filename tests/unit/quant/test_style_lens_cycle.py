"""Tests for quant.style_lens_cycle (card 7dad0e05, §4-A3 + §10-R2/R4/R5).

End-to-end cycle: pull-top -> pre-register -> test via pinned gate ->
adversarial handoff -> terminal verdict (pass or kill).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from quant.hypotheses_ledger import HypothesesLedger, LedgerError
from quant.screening_gate import ScreeningGateHardFail
from quant.style_lens_cycle import STYLE_LENSES, CycleRunner, pin_snapshot


@pytest.fixture()
def runner(tmp_path):
    led = HypothesesLedger(tmp_path / "hypotheses-ledger.json")
    led.register(
        hypothesis_id="H-cyc-001",
        statement="positive mean costed pnl-per-R in both halves",
        style_lens="aqr_cross_sectional",
        symbol_scope=["XAUUSD"],
        timeframe_scope=["M15"],
        priors="AQR momentum school.",
    )
    led.register(
        hypothesis_id="H-cyc-002",
        statement="vol-regime conditional edge",
        style_lens="quant_macro_regime",
        symbol_scope=["XAUUSD"],
        timeframe_scope=["M15"],
        priors="Regime-switching school.",
    )
    return CycleRunner(led)


GOOD_SPEC = {"gate": "screening_gate_v1", "window": "2024-01/2025-06"}


def backtest_result(n=48, pnl=1.0, costed=True):
    return {
        "symbol": "XAUUSD",
        "window_start": "2025-01-01",
        "window_end": "2025-03-01",
        "trades": [{"pnl": pnl, "cost_modeled": costed} for _ in range(n)],
        "headline": {"mean_pnl_per_r": pnl, "n_trades": n, "trades_per_month": 24.0},
    }


def clean_review(hypothesis_id="H-cyc-001"):
    from quant.adversarial_checklist import CHECKLIST

    items = [{"id": c["id"], "verdict": "pass", "note": "clean"} for c in CHECKLIST]
    items[-1]["recomputed"] = {"mean_pnl_per_r": 1.0, "n_trades": 48, "trades_per_month": 24.0}
    return {"hypothesis_id": hypothesis_id, "reviewer": "rin", "items": items}


def test_lens_rotation_fifo_pull(runner):
    first = runner.pull_top()
    second = runner.pull_top()
    assert first["hypothesis_id"] == "H-cyc-001"
    assert second["hypothesis_id"] == "H-cyc-002"


def test_pull_empty_backlog_raises(runner):
    # pull_top is read-only; exhaustion shows once every entry leaves backlog
    runner.ledger.pre_register("H-cyc-001", {"k": 1}, snapshot_sha="abcd1234abcd1234")
    runner.ledger.pre_register("H-cyc-002", {"k": 2}, snapshot_sha="abcd1234abcd1234")
    with pytest.raises(LedgerError, match="exhausted"):
        runner.pull_top()


def test_full_cycle_passes_to_terminal_pass(runner, tmp_path):
    snapshot = {"sha16": "abcd1234abcd1234", "snapshot_path": str(tmp_path / "snap.duckdb")}
    record = runner.run_hypothesis(
        "H-cyc-001", GOOD_SPEC, snapshot, lambda spec: backtest_result()
    )
    assert record["stage"] == "tested"
    assert record["gate_passed"] is True
    assert record["review_handoff"]["preregistration_sha256"]
    validated = runner.apply_review(clean_review())
    assert validated["verdict"] == "pass"
    entry = runner.ledger.get("H-cyc-001")
    assert entry["status"] == "passed"  # terminal
    tos = [t["to"] for t in entry["status_transitions"]]
    assert tos == ["testing", "passed"]


def test_failed_review_kills(runner, tmp_path):
    snapshot = {"sha16": "abcd1234abcd1234", "snapshot_path": str(tmp_path / "s")}
    runner.run_hypothesis("H-cyc-001", GOOD_SPEC, snapshot, lambda spec: backtest_result())
    review = clean_review()
    review["items"][1]["verdict"] = "fail"  # cost_realism
    review["items"][1]["note"] = "costs not broker-scaled"
    validated = runner.apply_review(review)
    assert validated["verdict"] == "fail"
    assert runner.ledger.get("H-cyc-001")["status"] == "killed"


def test_hard_fail_parks_not_kills(runner):
    snapshot = {"sha16": "abcd1234abcd1234", "snapshot_path": "s"}
    record = runner.run_hypothesis(
        "H-cyc-002",
        GOOD_SPEC,
        snapshot,
        lambda spec: (_ for _ in ()).throw(ScreeningGateHardFail("no cost model for 'XAUUSD'")),
    )
    assert record["stage"] == "hard_fail"
    assert runner.ledger.get("H-cyc-002")["status"] == "parked"


def test_handoff_requires_evidence(runner):
    with pytest.raises(LedgerError, match="evidence"):
        runner.review_handoff("H-cyc-001")


def test_pin_snapshot_copies_and_hashes(tmp_path):
    db = tmp_path / "store.duckdb"
    db.write_bytes(b"duckdb-bytes-0001")
    snap = pin_snapshot(db, tmp_path / "snaps")
    assert len(snap["sha16"]) == 16
    assert snap["sha16"] != db.read_bytes()[:16].hex()
    assert snap["snapshot_path"] != str(db)
    # same content twice -> identical sha (deterministic)
    again = pin_snapshot(db, tmp_path / "snaps")
    assert again["sha16"] == snap["sha16"]


def test_pin_snapshot_modified_during_execution_refuses_evidence(runner, tmp_path):
    """RW-4: the pinned snapshot file is re-hashed at execution completion;
    a snapshot modified mid-run refuses evidence."""
    db = tmp_path / "store.duckdb"
    db.write_bytes(b"duckdb-bytes-0001")
    snap = pin_snapshot(db, tmp_path / "snaps")

    def tampering_backtest(spec):
        # rogue writer mutates the pinned snapshot during the run
        Path(snap["snapshot_path"]).write_bytes(b"duckdb-bytes-TAMPERED")
        return backtest_result()

    with pytest.raises(LedgerError, match="MODIFIED during execution"):
        runner.run_hypothesis("H-cyc-001", GOOD_SPEC, snap, tampering_backtest)
    assert runner.ledger.get("H-cyc-001")["evidence"] is None


def test_clean_snapshot_execution_passes_verification(runner, tmp_path):
    db = tmp_path / "store.duckdb"
    db.write_bytes(b"duckdb-bytes-clean")
    snap = pin_snapshot(db, tmp_path / "snaps")
    record = runner.run_hypothesis(
        "H-cyc-001", GOOD_SPEC, snap, lambda spec: backtest_result()
    )
    assert record["stage"] == "tested"


def test_lenses_match_spec_taxonomy():
    assert len(STYLE_LENSES) == 6
    assert "stat_arb_pairs" in STYLE_LENSES and "lopez_de_prado_path" in STYLE_LENSES
