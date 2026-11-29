"""Slice I4b acceptance tests — pbo_tier → verdict_eligible gate (§7.4).

Normative source: docs/specs/confidence-unification-scoring-abstraction.md
§7.4 (verdict-gate interaction :613-634), §6.3 (promotion gate :616-620),
§9 I4b (:663).

Pinned behaviours:

* binding mode trips mechanically on the first cell reporting
  ``pbo_absent_cause == "PBO_PRESENT"`` (spec :629);
* in binding mode ``verdict_eligible`` requires ``pbo_tier == "PROMOTE"``;
* while cells are NOT_APPLICABLE the gate is advisory and must **never**
  bind GO — a NOT_APPLICABLE tier must leave verdict_eligible identical to
  the pre-I4b outcome (spec :618-620 pre-guard, inherited from I3);
* the trip-wire metadata (owner / condition / expiry) travels in every
  payload (spec :625-633, M6);
* legacy-row byte-parity: additive payload keys only, legacy cells get the
  same T-verdicts and the same eligibility as before the change.

Tests write only to pytest ``tmp_path`` — never to ``data/`` or any
absolute workspace path.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODULE_PATH = _REPO / "reports" / "tournament" / "ingest_and_verdict.py"
_SPEC = importlib.util.spec_from_file_location("ingest_and_verdict", _MODULE_PATH)
iv = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("ingest_and_verdict", iv)
_SPEC.loader.exec_module(iv)

STRAT = "killzone_momentum"


def _row(**overrides) -> dict:
    row = {
        "strategy_id": STRAT,
        "symbol": "XAUUSD",
        "return_pct": 12.0,
        "max_dd_pct": 1.0,
        "daily_dd_breaches": 0,
        "trade_count": 40,
    }
    row.update(overrides)
    return row


def _write_scorecard(directory: Path, tf: str, rows: list[dict]) -> Path:
    card = {
        "meta": {
            "harness_meta": {"bars_loaded": 100000},
            "run_meta": {r["strategy_id"]: {"skipped": False} for r in rows},
        },
        "rows": rows,
    }
    path = directory / f"scorecard_stage1_XAUUSD_{tf}.json"
    path.write_text(json.dumps(card))
    return path


def _make_cells(tmp_path: Path, **row_overrides) -> list[dict]:
    """Two clearing TFs → the strategy clears T4 and becomes a candidate."""
    directory = tmp_path / "run"
    directory.mkdir()
    for tf in ("M5", "H1"):
        _write_scorecard(directory, tf, [_row(**row_overrides)])
    scorecards = iv.load_scorecards(str(directory))
    return iv.evaluate_cells(scorecards)


def _run_main(tmp_path: Path, **row_overrides) -> dict:
    directory = tmp_path / "run"
    directory.mkdir(parents=True, exist_ok=True)
    for tf in ("M5", "H1"):
        _write_scorecard(directory, tf, [_row(**row_overrides)])
    out = tmp_path / "payload.json"
    rc = iv.main(
        [
            "--dir",
            str(directory),
            "--staged",
            "--out",
            str(out),
        ]
    )
    assert rc == 0
    return json.loads(out.read_text())


# ── Trip-wire: advisory vs binding (spec :629) ─────────────────────────────


class TestGateMode:
    def test_legacy_cells_are_advisory(self, tmp_path):
        cells = _make_cells(tmp_path)  # no validity columns at all
        gate = iv.validity_gate_state(cells)
        assert gate["mode"] == "advisory"
        assert gate["binding"] is False
        assert "NO_VALIDITY_DATA" in gate["note"]

    def test_not_applicable_cause_is_advisory(self, tmp_path):
        cells = _make_cells(
            tmp_path,
            pbo_tier="NOT_APPLICABLE",
            pbo_absent_cause="INSUFFICIENT_TRIALS",
        )
        gate = iv.validity_gate_state(cells)
        assert gate["mode"] == "advisory"

    def test_pbo_present_trips_binding(self, tmp_path):
        cells = _make_cells(
            tmp_path, pbo_tier="REJECT", pbo_absent_cause="PBO_PRESENT"
        )
        gate = iv.validity_gate_state(cells)
        assert gate["mode"] == "binding"
        assert gate["pbo_present_cells"] == [[STRAT, "H1"], [STRAT, "M5"]]  # sorted

    def test_trip_wire_metadata_travels(self, tmp_path):
        payload = _run_main(tmp_path)
        gate = payload["validity_gate"]
        assert gate["trip_wire_owner"].startswith("Reina")
        assert "PBO_PRESENT" in gate["trip_wire_condition"]
        assert "5a355405" in gate["expiry"]


# ── Binding mode: verdict_eligible requires PROMOTE (§6.3/§7.4) ────────────


class TestBindingGate:
    def test_reject_blocks_eligibility(self, tmp_path):
        cells = _make_cells(
            tmp_path, pbo_tier="REJECT", pbo_absent_cause="PBO_PRESENT"
        )
        gate = iv.validity_gate_state(cells)
        best = cells[0]
        detail = iv.apply_validity_gate(best, gate)
        assert detail["pass"] is False
        assert "REJECT" in detail["blocked_reason"]

    def test_conditional_blocks_and_not_applicable_blocks(self, tmp_path):
        gate = {"mode": "binding", "binding": True}
        for tier in ("CONDITIONAL", "NOT_APPLICABLE", None):
            detail = iv.apply_validity_gate(_row(pbo_tier=tier), gate)
            assert detail["pass"] is False, tier

    def test_promote_passes_binding_gate(self, tmp_path):
        cells = _make_cells(
            tmp_path, pbo_tier="PROMOTE", pbo_absent_cause="PBO_PRESENT"
        )
        gate = iv.validity_gate_state(cells)
        detail = iv.apply_validity_gate(cells[0], gate)
        assert detail["pass"] is True
        assert detail["blocked_reason"] is None


# ── Pre-guard: NOT_APPLICABLE never binds GO (spec :618-620) ───────────────


class TestAdvisoryNeverBinds:
    def test_advisory_gate_passes_every_tier(self):
        gate = {"mode": "advisory", "binding": False}
        for tier in ("NOT_APPLICABLE", None, "CONDITIONAL", "REJECT"):
            detail = iv.apply_validity_gate(_row(pbo_tier=tier), gate)
            assert detail["pass"] is True, tier
            assert detail["blocked_reason"] is None

    def test_na_tier_leaves_eligibility_unchanged(self, tmp_path):
        """Legacy (no columns) vs NOT_APPLICABLE columns → identical outcome."""
        legacy = _run_main(tmp_path / "legacy")
        na = _run_main(tmp_path / "na", pbo_tier="NOT_APPLICABLE")
        for payload in (legacy, na):
            assert payload["validity_gate"]["mode"] == "advisory"
        assert (
            legacy["candidates_T4_pass"][0]["verdict_eligible"]
            == na["candidates_T4_pass"][0]["verdict_eligible"]
        )
        assert legacy["verdict"] == na["verdict"]

    def test_eligible_candidate_yields_go(self):
        """An eligible candidate is not gate-stranded: GO stays claimable."""
        candidates = [
            {
                "strategy_id": STRAT,
                "verdict_eligible": True,
            }
        ]
        assert iv.decide_verdict({}, candidates, "COMPUTED") == "GO"


# ── Payload integration + legacy parity (additive keys only) ───────────────


class TestPayloadIntegration:
    def test_candidate_carries_gate_detail(self, tmp_path):
        payload = _run_main(
            tmp_path, pbo_tier="REJECT", pbo_absent_cause="PBO_PRESENT"
        )
        cand = payload["candidates_T4_pass"][0]
        gate = payload["validity_gate"]
        assert gate["mode"] == "binding"
        assert cand["pbo_gate"]["pass"] is False
        assert cand["verdict_eligible"] is False

    def test_t6_still_required_even_when_gate_passes(self, tmp_path):
        """Gate pass ≠ eligibility: the §7.4 conjunction keeps T6 mandatory."""
        payload = _run_main(
            tmp_path, pbo_tier="PROMOTE", pbo_absent_cause="PBO_PRESENT"
        )
        cand = payload["candidates_T4_pass"][0]
        assert cand["pbo_gate"]["pass"] is True
        # T6 is UNEVALUABLE in this fixture → not eligible, verdict INCONCLUSIVE.
        assert cand["verdict_eligible"] is False
        assert payload["verdict"] == "INCONCLUSIVE"

    def test_legacy_payload_additive_keys_only(self, tmp_path):
        """Legacy rows: pre-existing payload keys keep their exact values."""
        payload = _run_main(tmp_path)
        cand = payload["candidates_T4_pass"][0]
        assert cand["T4"] is True
        assert cand["T6"] is False
        assert cand["best_cell"]["T1_return"] is True
        assert cand["best_cell"]["T5_trades"] is True
        # I4b additions are new keys, never mutations of legacy ones.
        assert set(payload["validity_gate"]) <= {
            "mode",
            "binding",
            "trip_wire_condition",
            "trip_wire_owner",
            "expiry",
            "pbo_present_cells",
            "note",
        }
        assert payload["verdict"] == "INCONCLUSIVE"
