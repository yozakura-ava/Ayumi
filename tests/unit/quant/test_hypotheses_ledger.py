"""Tests for quant.hypotheses_ledger (card 7dad0e05, §10-R1/R2/R4).

Schema v2: immutable entries + status_transitions append-log, write-once
evidence, sha256 pre-registration anchoring BEFORE execution, runner
refusal of unanchored hypotheses, pinned snapshot sha, append-safe writes
with count verification.
"""
from __future__ import annotations

import json

import pytest
from quant.hypotheses_ledger import (
    LEDGER_SCHEMA,
    LedgerError,
    HypothesesLedger,
    canonical_json,
    spec_anchor,
)


@pytest.fixture()
def ledger(tmp_path):
    led = HypothesesLedger(tmp_path / "hypotheses-ledger.json")
    led.register(
        hypothesis_id="H-test-001",
        statement="X rises, Y follows: positive mean costed pnl-per-R in both halves.",
        style_lens="aqr_cross_sectional",
        symbol_scope=["XAUUSD"],
        timeframe_scope=["M15"],
        priors="AQR momentum school.",
    )
    return led


SPEC = {"gate": "screening_gate_v1", "window": "2024-01/2025-06", "buckets": 1}


class TestRegistration:
    def test_seed_ledger_schema_v2_and_lenses(self):
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        seed = repo / "data/rsi/hypotheses-ledger.json"
        if not seed.exists():
            # The seeded hypotheses ledger is a private artifact
            # (deliberately excluded from the public repo); its content
            # assertions (>=15 hypotheses, lens coverage) cannot run here.
            pytest.skip("requires private seed ledger artifact "
                        "(data/rsi/hypotheses-ledger.json)")
        data = json.loads(seed.read_text())
        assert data["schema"] == LEDGER_SCHEMA
        assert len(data["hypotheses"]) >= 15
        lenses = {h["style_lens"] for h in data["hypotheses"]}
        assert lenses == {
            "aqr_cross_sectional",
            "quant_macro_regime",
            "volatility_structure",
            "microstructure_session",
            "stat_arb_pairs",
            "lopez_de_prado_path",
        }
        for h in data["hypotheses"]:
            assert h["statement"] and h["priors"]
            assert h["symbol_scope"] and h["timeframe_scope"]

    def test_duplicate_id_refused(self, ledger):
        with pytest.raises(LedgerError, match="already registered"):
            ledger.register(
                hypothesis_id="H-test-001",
                statement="dup",
                style_lens="aqr_cross_sectional",
                symbol_scope=["XAUUSD"],
                timeframe_scope=["M15"],
                priors="x",
            )


class TestAnchoring:
    def test_anchor_is_sha256_of_canonical_spec(self):
        import hashlib

        expected = hashlib.sha256(canonical_json(SPEC).encode()).hexdigest()
        assert spec_anchor(SPEC) == expected

    def test_pre_register_before_execution(self, ledger):
        info = ledger.pre_register("H-test-001", SPEC, snapshot_sha="abcd1234abcd1234")
        assert len(info["test_spec_sha256"]) == 64
        entry = ledger.get("H-test-001")
        assert entry["status"] == "testing"
        assert entry["preregistration"]["snapshot_sha"] == "abcd1234abcd1234"
        assert entry["preregistration"]["anchored_at"]

    def test_runner_refuses_unanchored(self, ledger):
        with pytest.raises(LedgerError, match="UNANCHORED"):
            ledger.run_test("H-test-001", test_fn=lambda spec: {})

    def test_runner_refuses_missing_snapshot(self, ledger):
        ledger.pre_register("H-test-001", SPEC, snapshot_sha=None)
        with pytest.raises(LedgerError, match="snapshot"):
            ledger.run_test("H-test-001", test_fn=lambda spec: {})

    def test_anchor_write_once(self, ledger):
        ledger.pre_register("H-test-001", SPEC, snapshot_sha="abcd1234abcd1234")
        with pytest.raises(LedgerError, match="write-once"):
            ledger.pre_register("H-test-001", {"different": True}, snapshot_sha="x")


class TestExecution:
    def test_run_test_writes_evidence_once_with_stamps(self, ledger):
        ledger.pre_register("H-test-001", SPEC, snapshot_sha="abcd1234abcd1234")
        calls = []

        def backtest(spec):
            calls.append(spec)
            return {"mean_pnl_per_r": 0.4, "n_trades": 120}

        result = ledger.run_test("H-test-001", backtest)
        assert calls == [SPEC]
        entry = ledger.get("H-test-001")
        ev = entry["evidence"]
        assert ev["preregistration_sha256"] == entry["preregistration"]["test_spec_sha256"]
        assert ev["payload"] == {"mean_pnl_per_r": 0.4, "n_trades": 120}
        with pytest.raises(LedgerError, match="write-once"):
            ledger.write_evidence("H-test-001", {"again": True})

    def test_verdict_requires_evidence(self, ledger):
        ledger.pre_register("H-test-001", SPEC, snapshot_sha="abcd1234abcd1234")
        with pytest.raises(LedgerError, match="evidence"):
            ledger.verdict("H-test-001", "passed", "no evidence yet")


class TestTransitions:
    def test_append_log_and_illegal_moves(self, ledger):
        ledger.pre_register("H-test-001", SPEC, snapshot_sha="abcd1234abcd1234")
        entry = ledger.get("H-test-001")
        assert entry["status_transitions"] == [
            {"from": "backlog", "to": "testing", "reason": "pre-registered (anchor committed before execution)", "at": entry["status_transitions"][0]["at"]}
        ]
        ledger.write_evidence("H-test-001", {"ok": 1})
        ledger.verdict("H-test-001", "killed", "execution kill")
        assert ledger.get("H-test-001")["status"] == "killed"
        with pytest.raises(LedgerError, match="illegal transition"):
            ledger.transition("H-test-001", "backlog")
        with pytest.raises(LedgerError, match="illegal transition"):
            ledger.transition("H-test-001", "killed")

    def test_entries_immutable_fields(self, ledger):
        # Ledger returns defensive copies: tampering with a returned entry
        # must not corrupt the ledger's source of truth.
        entry = ledger.get("H-test-001")
        entry["statement"] = "TAMPERED"
        assert ledger.get("H-test-001")["statement"].startswith("X rises, Y follows")
        ledger.save()
        fresh = HypothesesLedger(ledger.path)
        assert fresh.get("H-test-001")["statement"].startswith("X rises, Y follows")


class TestTamperRefusal:
    def test_tampered_spec_refused_at_execution(self, ledger, tmp_path):
        """RW-1 regression: a stored spec tampered post-registration (anchor
        left stale) must be refused, not executed with the modified spec."""
        ledger.pre_register("H-test-001", SPEC, snapshot_sha="abcd1234abcd1234")
        ledger.save()
        # Hand-tamper the ledger file like Rin's probe: change the stored
        # spec, keep the original anchor.
        on_disk = json.loads(ledger.path.read_text())
        on_disk["hypotheses"][0]["pre_registered_test"]["window"] = "2024->2030 TAMPERED"
        ledger.path.write_text(json.dumps(on_disk))
        fresh = HypothesesLedger(ledger.path)
        with pytest.raises(LedgerError, match="ANCHOR MISMATCH"):
            fresh.run_test("H-test-001", test_fn=lambda spec: {"executed": True})
        # And the runner-level gate refuses too.
        entry = fresh.get("H-test-001")
        with pytest.raises(LedgerError, match="ANCHOR MISMATCH"):
            fresh.require_anchored(entry)


class TestVerdictReviewGate:
    def _executed(self, ledger):
        ledger.pre_register("H-test-001", SPEC, snapshot_sha="abcd1234abcd1234")
        ledger.write_evidence("H-test-001", {"ok": 1})

    def test_pass_verdict_without_review_refused(self, ledger):
        """RW-3 regression: reviewless pass verdict is refused."""
        self._executed(ledger)
        with pytest.raises(LedgerError, match="requires a validated"):
            ledger.verdict("H-test-001", "passed", "self-declared pass")

    def test_pass_verdict_with_recorded_review_allowed(self, ledger):
        from quant.adversarial_checklist import CHECKLIST, validate_review

        self._executed(ledger)
        items = [{"id": c["id"], "verdict": "pass", "note": "clean"} for c in CHECKLIST]
        items[-1]["recomputed"] = {"ok": 1}
        validated = validate_review(
            {"hypothesis_id": "H-test-001", "reviewer": "rin", "items": items},
            evidence_payload={"ok": 1},
        )
        ledger.record_review("H-test-001", validated)
        ledger.verdict("H-test-001", "passed", "reviewed pass")
        assert ledger.get("H-test-001")["status"] == "passed"

    def test_kill_verdict_still_allowed_without_review(self, ledger):
        self._executed(ledger)
        ledger.verdict("H-test-001", "killed", "execution kill")
        assert ledger.get("H-test-001")["status"] == "killed"

    def test_record_review_write_once(self, ledger):
        ledger.record_review("H-test-001", {"verdict": "pass", "failed_items": []})
        with pytest.raises(LedgerError, match="write-once"):
            ledger.record_review("H-test-001", {"verdict": "fail", "failed_items": []})


class TestReproposeRule:
    def _killed_pred(self, ledger):
        ledger.register(
            hypothesis_id="H-pred",
            statement="killed predecessor",
            style_lens="aqr_cross_sectional",
            symbol_scope=["XAUUSD"],
            timeframe_scope=["M15"],
            priors="AQR momentum school.",
        )
        ledger.pre_register("H-pred", SPEC, snapshot_sha="aaaa1111aaaa1111")
        ledger.write_evidence("H-pred", {"dead": True})
        ledger.verdict("H-pred", "killed", "adversarial fail")

    def test_repropose_requires_killed_new_priors(self, ledger):
        self._killed_pred(ledger)
        with pytest.raises(LedgerError, match="NEW priors"):
            ledger.register_repropose(
                hypothesis_id="H-re1",
                repropose_of="H-pred",
                statement="same again",
                style_lens="aqr_cross_sectional",
                symbol_scope=["XAUUSD"],
                timeframe_scope=["M15"],
                priors="AQR momentum school.",  # identical to predecessor
            )
        entry = ledger.register_repropose(
            hypothesis_id="H-re1",
            repropose_of="H-pred",
            statement="new angle",
            style_lens="aqr_cross_sectional",
            symbol_scope=["XAUUSD"],
            timeframe_scope=["M15"],
            priors="NEW: vol-of-vol conditioning prior.",
        )
        assert ledger.get("H-re1")["repropose_of"] == "H-pred"

    def test_second_repropose_is_permanent_kill(self, ledger):
        self._killed_pred(ledger)
        ledger.register_repropose(
            hypothesis_id="H-re1",
            repropose_of="H-pred",
            statement="new angle",
            style_lens="aqr_cross_sectional",
            symbol_scope=["XAUUSD"],
            timeframe_scope=["M15"],
            priors="NEW priors A.",
        )
        ledger.pre_register("H-re1", SPEC, snapshot_sha="bbbb2222bbbb2222")
        ledger.write_evidence("H-re1", {"dead again": True})
        ledger.verdict("H-re1", "killed", "failed again")
        with pytest.raises(LedgerError, match="permanent kill"):
            ledger.register_repropose(
                hypothesis_id="H-re2",
                repropose_of="H-re1",
                statement="third try",
                style_lens="aqr_cross_sectional",
                symbol_scope=["XAUUSD"],
                timeframe_scope=["M15"],
                priors="NEW priors B.",
            )

    def test_repropose_requires_fresh_snapshot(self, ledger):
        self._killed_pred(ledger)
        ledger.register_repropose(
            hypothesis_id="H-re1",
            repropose_of="H-pred",
            statement="new angle",
            style_lens="aqr_cross_sectional",
            symbol_scope=["XAUUSD"],
            timeframe_scope=["M15"],
            priors="NEW priors A.",
        )
        with pytest.raises(LedgerError, match="FRESH snapshot"):
            ledger.pre_register("H-re1", SPEC, snapshot_sha="aaaa1111aaaa1111")

    def test_stale_sha_refusal_leaves_entry_retryable(self, ledger):
        """RW-5 regression (Rin r2): a stale-sha pre_register refusal must
        NOT commit the write-once anchor — the fresh-sha retry succeeds."""
        self._killed_pred(ledger)
        ledger.register_repropose(
            hypothesis_id="H-re1",
            repropose_of="H-pred",
            statement="new angle",
            style_lens="aqr_cross_sectional",
            symbol_scope=["XAUUSD"],
            timeframe_scope=["M15"],
            priors="NEW priors A.",
        )
        with pytest.raises(LedgerError, match="FRESH snapshot"):
            ledger.pre_register("H-re1", SPEC, snapshot_sha="aaaa1111aaaa1111")
        # The refusal must not have bricked the entry: no preregistration,
        # still in backlog.
        entry = ledger.get("H-re1")
        assert entry["preregistration"] is None
        assert entry["status"] == "backlog"
        # Retry with a fresh sha now succeeds.
        info = ledger.pre_register("H-re1", SPEC, snapshot_sha="bbbb2222bbbb2222")
        assert len(info["test_spec_sha256"]) == 64
        assert ledger.get("H-re1")["status"] == "testing"

    def test_repropose_refused_for_non_killed(self, ledger):
        with pytest.raises(LedgerError, match="only KILLED"):
            ledger.register_repropose(
                hypothesis_id="H-x",
                repropose_of="H-test-001",  # still backlog
                statement="s",
                style_lens="aqr_cross_sectional",
                symbol_scope=["XAUUSD"],
                timeframe_scope=["M15"],
                priors="p",
            )


class TestAppendSafeWrites:
    def test_save_verifies_count(self, ledger, tmp_path):
        assert ledger.save() == 1
        ledger.register(
            hypothesis_id="H-test-002",
            statement="s",
            style_lens="volatility_structure",
            symbol_scope=["XAUUSD"],
            timeframe_scope=["M5"],
            priors="p",
        )
        assert ledger.save() == 2
        on_disk = json.loads(ledger.path.read_text())
        assert len(on_disk["hypotheses"]) == 2

    def test_top_backlog_fifo_rotation(self, ledger):
        ledger.register(
            hypothesis_id="H-test-003",
            statement="later",
            style_lens="aqr_cross_sectional",
            symbol_scope=["XAUUSD"],
            timeframe_scope=["M15"],
            priors="p",
        )
        assert ledger.top_backlog("aqr_cross_sectional")["hypothesis_id"] == "H-test-001"
        ledger.pre_register("H-test-001", SPEC, snapshot_sha="abcd1234abcd1234")
        assert ledger.top_backlog("aqr_cross_sectional")["hypothesis_id"] == "H-test-003"
        assert ledger.top_backlog("stat_arb_pairs") is None
