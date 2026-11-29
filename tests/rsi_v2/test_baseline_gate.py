#!/usr/bin/env python3
"""B6-2 v1 baseline regression gate (card 49caeb37, DELEG-REF).

Pins the validated checklist assertions:
  * gate_green_exact_match   — 8 verdict rows, 0-tolerance aggregates;
  * gate_red_blocks_cycle    — smallest divergence → cell red, cycle
    BLOCKED with an explicit failure state, defect-card instruction,
    no downstream step;
  * replay_determinism_pinned — byte-identical verdict rows on rerun +
    append-only ledger (both runs' rows present);
  * degraded_feed_flagged    — degraded-feed provenance is surfaced on the
    verdict rows, never silently compared.

Anchor pins come from data/rsi/cycle-003-review.json (never re-pinned
here); the replay is injected, so these tests are deterministic and do
not touch the market source.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import anchor_regression as AR  # noqa: E402
from rsi_v2 import b0_gate  # noqa: E402
from rsi_v2 import cycle_runner as CR  # noqa: E402

NOW = datetime(2025, 6, 1, 9, 0, 0, tzinfo=timezone.utc)
CYCLE_ID = "2025-06-01"

#: the recorded anchor pins, verbatim from the recorded review (the gate
#: must compare against THESE values; load_recorded never re-pins).
_RECORDED, _ = AR.load_recorded(REPO / AR.RECORDED_REVIEW)
ANCHOR_CELLS = tuple(sorted(b0_gate.ANCHOR_CELL_IDS))


def _replayed(*, mutate: str | None = None) -> dict[str, dict]:
    """Exact-reproduction replay aggregates for all 8 anchor cells (from
    the recorded pins — the cycle-005 exact-reproduction precedent), with
    an optional single smallest-representable mutation for the red path."""
    out = {}
    for cid in ANCHOR_CELLS:
        got = {k: _RECORDED[cid][k] for k in AR.GATE_METRICS}
        if mutate == cid:
            # smallest representable float divergence on expectancy_r
            got["expectancy_r"] = (
                _RECORDED[cid]["expectancy_r"]
                + sys.float_info.epsilon)
        out[cid] = got
    return out


def _green_gate_fn():
    cells = {cid: (_RECORDED[cid], rep)
             for cid, rep in _replayed().items()}
    return AR.evaluate_baseline_gate(
        cells, lineage_digest=AR.HOST_RUN_DIGEST,
        lineage_basis=("v2 replay executed host-side under the workspace "
                       "cpu_guard fence; the recorded v1 cycle lineage "
                       "(ayumi-rsi-runner:rin-verify, cycle-003 anchors) "
                       "applies to the v1 recorded numbers being "
                       "reproduced, not to this host process"))


def _red_gate_fn():
    cells = {cid: (_RECORDED[cid], rep)
             for cid, rep in _replayed(mutate=ANCHOR_CELLS[0]).items()}
    return AR.evaluate_baseline_gate(
        cells, lineage_digest=AR.HOST_RUN_DIGEST,
        lineage_basis="... the recorded v1 cycle lineage (ayumi-rsi-runner:"
                      "rin-verify, cycle-003 anchors) applies ...")


# ---------------------------------------------------------------------------
# runner fixture (B6-1 fake steps, minimal)
# ---------------------------------------------------------------------------
class _FakeSteps:
    """Injectable MINE/B3 fakes (same shapes as the B6-1 runner tests)."""

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.calls: list[dict] = []

    def mine(self, argv: list[str]) -> int:
        self.calls.append({"step": "mine"})
        out_dir = Path(argv[argv.index("--out-dir") + 1])
        profile = out_dir / "profile-0001" / "profile.json"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text("{}\n", encoding="utf-8")
        print(json.dumps({
            "batch_id": "batch-fake-0001", "profile": str(profile),
            "splits_enumerated": 12, "calibration_passing": 1,
            "quarantined": 11, "registry": argv[argv.index("--registry") + 1],
            "homogeneous_corpse": False,
        }, sort_keys=True))
        return 0

    def convert(self, *, ledger_path, **kwargs):
        self.calls.append({"step": "convert"})
        return {
            "run_id": kwargs["run_id"], "cycle_id": kwargs["cycle_id"],
            "code_commit": kwargs.get("code_commit"),
            "no_eligible_hypotheses": True, "attempts": 0, "converted": 0,
            "not_converted": 0, "inert": 0, "halted": 0, "mortality": None,
            "clause_failure_histogram": {}, "cycle_blocked": False,
            "halt_reason": None, "refusals": [], "hypotheses": [],
            "evaluation_reads": 0, "ledger_path": str(ledger_path),
        }


def _stub_anchor_gate(path, prior_hash=None):
    return ({"governance": {"authority": "stub"}}, "stub-anchor-sha")


def _synth_tft(out_dir: Path) -> Path:
    from rsi_v2 import artifacts as A
    from rsi_v2 import contract as C
    tft_dir = out_dir / "tft"
    tft_dir.mkdir(parents=True, exist_ok=True)
    header = {
        "schema": C.HEADER_SCHEMA, "tft_schema": C.TFT_SCHEMA,
        "coverage": {"fam@IS": {}}, "provenance_notes": {},
        "cells": {"fam@IS": {"trades_sha256": "sha", "gate_source": "g"}},
        "excluded_features": {"fam@IS": ["spread_percentile"]},
    }
    (tft_dir / C.TFT_HEADER_NAME).write_text(
        json.dumps(header, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (tft_dir / C.TFT_ROWS_NAME).write_text("", encoding="utf-8")
    A.write_checksum_sidecar(tft_dir / C.TFT_HEADER_NAME)
    A.write_checksum_sidecar(tft_dir / C.TFT_ROWS_NAME)
    return tft_dir


def _run_cycle(tmp_path: Path, *, gate_fn, steps: _FakeSteps,
               ledger: Path | None = None) -> dict:
    out_dir = tmp_path / "workspace"
    kwargs = dict(
        cycle_id=CYCLE_ID, tft_dir=_synth_tft(out_dir),
        backlog_dir=tmp_path / "backlog", out_dir=out_dir,
        probe_what="seasonal lens", probe_why="prior undersamples it",
        cycle_ledger_path=ledger or (tmp_path / "cycle-ledger.jsonl"),
        registry_path=tmp_path / "registry.json",
        conversions_dir=out_dir / "conversions",
        findings_store_path=tmp_path / "findings-v2.jsonl",
        v1_path=tmp_path / "findings-v1.json",
        anchor_manifest_path=tmp_path / "v2-anchor-set.json",
        mine_fn=steps.mine, convert_fn=steps.convert,
        gate_fn=_stub_anchor_gate, baseline_gate_fn=gate_fn,
        now=NOW, code_commit="c0ffee00")
    return CR.run_cycle(**kwargs)


def _gate_rows(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("kind") == CR.KIND_GATE]


# ---------------------------------------------------------------------------
# gate_green_exact_match
# ---------------------------------------------------------------------------
def test_gate_green_exact_match(tmp_path):
    report = _green_gate_fn()
    assert report["verdict"] == "GREEN"
    assert len(report["cells"]) == 8
    for cell in report["cells"]:
        assert cell["match_all"] is True
        assert cell["verdict"] == "green"
        assert cell["deltas"] == {}
    steps = _FakeSteps(tmp_path)
    result = _run_cycle(tmp_path, gate_fn=_green_gate_fn, steps=steps)
    rows = CR.read_ledger(tmp_path / "cycle-ledger.jsonl")
    verdicts = _gate_rows(rows)
    assert len(verdicts) == 8  # one verdict row per anchor cell
    assert {r["cell_id"] for r in verdicts} == set(ANCHOR_CELLS)
    for row in verdicts:
        assert row["gate_verdict"] == "GREEN"
        assert row["cell_verdict"] == "green"
        assert row["defect_card_instruction"] is None
        assert row["cycle_number"] is None  # marker: consumes no ordinal
    # 0-tolerance recorded vs replayed are byte-equal on every metric
    for row in verdicts:
        for metric in AR.GATE_METRICS:
            assert row["recorded"][metric] == row["replayed"][metric]
    # green gate: the cycle completed (downstream steps ran)
    assert [c["step"] for c in steps.calls] == ["mine", "convert"]
    assert result["cycle_number"] == 1


# ---------------------------------------------------------------------------
# gate_red_blocks_cycle
# ---------------------------------------------------------------------------
def test_gate_red_blocks_cycle(tmp_path):
    steps = _FakeSteps(tmp_path)
    with pytest.raises(CR.BaselineGateRed, match="BLOCKED"):
        _run_cycle(tmp_path, gate_fn=_red_gate_fn, steps=steps)
    # no downstream cycle step executed after the red gate
    assert steps.calls == []
    rows = CR.read_ledger(tmp_path / "cycle-ledger.jsonl")
    verdicts = _gate_rows(rows)
    assert len(verdicts) == 8
    red_rows = [r for r in verdicts if r["cell_verdict"] == "red"]
    assert len(red_rows) == 1
    red = red_rows[0]
    assert red["cell_id"] == ANCHOR_CELLS[0]
    assert red["gate_verdict"] == "RED"
    # smallest representable divergence — exactly one metric, one delta
    assert set(red["deltas"]) == {"expectancy_r"}
    # explicit defect-card instruction surfaced on the red row
    assert red["defect_card_instruction"] == AR.DEFECT_CARD_INSTRUCTION
    assert "re-pin" in red["defect_card_instruction"].lower()
    # explicit blocked marker row (loud failure state on the ledger)
    blocked = [r for r in rows if r.get("kind") == CR.KIND_BLOCKED
               and "baseline regression gate RED" in (r.get("reason") or "")]
    assert len(blocked) == 1
    # no executed-cycle row: no ordinal consumed by a blocked cycle
    assert CR.cycle_rows(rows) == []


# ---------------------------------------------------------------------------
# replay_determinism_pinned
# ---------------------------------------------------------------------------
def test_replay_determinism_pinned(tmp_path):
    ledger = tmp_path / "cycle-ledger.jsonl"
    steps = _FakeSteps(tmp_path)
    _run_cycle(tmp_path, gate_fn=_green_gate_fn, steps=steps, ledger=ledger)
    # cycle 2 + cycle 3: identical gate inputs (same prior-state shape) →
    # byte-identical verdict bodies
    _run_cycle(tmp_path, gate_fn=_green_gate_fn, steps=steps, ledger=ledger)
    second = _gate_rows(CR.read_ledger(ledger))[8:]
    _run_cycle(tmp_path, gate_fn=_green_gate_fn, steps=steps, ledger=ledger)
    third = _gate_rows(CR.read_ledger(ledger))[16:]
    assert len(third) == 8  # append-only: every run's rows kept
    assert len(CR.read_ledger(ledger)) == 27  # 3 cycles x (8 verdicts + 1 cycle row)
    def _body(rows):
        return [json.dumps(CR.canonical_row_body(r), sort_keys=True)
                for r in rows]
    # determinism pin: verdict bodies identical across runs (the ledger
    # append order per run is deterministic — sorted cells)
    assert _body(second) == _body(third)
    # and row ids (hash of the canonical body) are identical
    assert [r["row_id"] for r in second] == [r["row_id"] for r in third]


# ---------------------------------------------------------------------------
# degraded_feed_flagged
# ---------------------------------------------------------------------------
def test_degraded_feed_flagged(tmp_path):
    # prior cycle's ledger row carries degraded feed_quality provenance;
    # the gate must FLAG it on the verdict rows, never silently compare.
    ledger = tmp_path / "cycle-ledger.jsonl"
    steps = _FakeSteps(tmp_path)
    _run_cycle(tmp_path, gate_fn=_green_gate_fn, steps=steps, ledger=ledger)
    # rewrite the executed row's feed_quality to degraded (deterministic
    # fixture surgery: recompute the row id so the ledger stays valid)
    rows = CR.read_ledger(ledger)
    for i, row in enumerate(rows):
        if row.get("kind") == CR.KIND_CYCLE:
            row["feed_quality"] = {"status": "degraded", "mode": "x"}
            row["row_id"] = CR.row_id(CR.canonical_row_body(row))
            rows[i] = row
    ledger.write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows),
        encoding="utf-8")
    steps2 = _FakeSteps(tmp_path)
    _run_cycle(tmp_path, gate_fn=_green_gate_fn, steps=steps2, ledger=ledger)
    verdicts = _gate_rows(CR.read_ledger(ledger))[8:]
    assert len(verdicts) == 8
    for row in verdicts:
        flag = row["feed_quality_flag"]
        assert flag["flagged"] is True
        assert flag["status"] == "degraded"
        assert "never silently" in flag.get("note", "") or flag.get(
            "source") == "prior cycle feed_quality provenance"


# ---------------------------------------------------------------------------
# crashed gate is never green + pure-comparison determinism
# ---------------------------------------------------------------------------
def test_crashed_gate_is_never_green(tmp_path):
    def _boom():
        raise RuntimeError("replay exploded")
    report = CR.execute_baseline_gate(
        baseline_gate_fn=_boom, cycle_ledger_path=tmp_path / "l.jsonl",
        out_dir=tmp_path, run_id="r", prior_feed_quality=None, now=NOW)
    assert report["verdict"] == "RED"
    assert report["crashed"] is True
    assert "defect_card_instruction" in report


def test_canonical_metric_no_float_repr_drift():
    assert AR.canonical_metric(-0.3276836966244017) == repr(
        -0.3276836966244017)
    assert AR.canonical_metric(1969) == "1969"
    assert AR.canonical_metric(1969) != AR.canonical_metric(1969.0)
    # smallest representable divergence flips the verdict
    v = AR.compare_cell("kz-adx@IS", _RECORDED["kz-adx@IS"],
                        {k: _RECORDED["kz-adx@IS"][k] for k in AR.GATE_METRICS}
                        | {"expectancy_r": _RECORDED["kz-adx@IS"]["expectancy_r"]
                           + sys.float_info.epsilon})
    assert v["verdict"] == "red"
    assert set(v["deltas"]) == {"expectancy_r"}
