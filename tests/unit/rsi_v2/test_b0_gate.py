"""B0 gate unit tests (card 604bc6e7 AC8): replay honors B0 — only
exactly-replayable cells replay; approximate/lost never enter the TFT;
fail-closed when the gate input is missing.

Pure unit (reads the repo's recorded cycle-005 regression; writes only to
tmp_path).
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import b0_gate  # noqa: E402


# ---------------------------------------------------------------------------
# recorded cycle-005 precedent (the anchor-set allowance)
# ---------------------------------------------------------------------------
def test_c5_precedent_certifies_exactly_the_8_anchor_cells():
    certified = b0_gate.load_c5_precedent(REPO)
    assert sorted(certified) == sorted(b0_gate.ANCHOR_CELL_IDS)
    assert len(certified) == 8


def test_c5_precedent_refused_when_verdict_not_pass(tmp_path):
    payload = json.loads((REPO / "data" / "rsi" / "cycle-005-baseline-regression.json")
                         .read_text())
    payload["verdict"] = "FAIL"
    p = tmp_path / "c5.json"
    p.write_text(json.dumps(payload))
    with pytest.raises(b0_gate.B0GateError, match="only on PASS"):
        b0_gate.load_c5_precedent(REPO, p)


def test_c5_precedent_refuses_widening(tmp_path):
    payload = json.loads((REPO / "data" / "rsi" / "cycle-005-baseline-regression.json")
                         .read_text())
    # one anchor loses its match.all=True: certified set != enumerated set
    payload["cells"]["lbo@OOS"]["match"]["all"] = False
    p = tmp_path / "c5.json"
    p.write_text(json.dumps(payload))
    with pytest.raises(b0_gate.B0GateError, match="refuses to widen"):
        b0_gate.load_c5_precedent(REPO, p)


# ---------------------------------------------------------------------------
# planning: fail-closed without B0; anchor allowance; refusals recorded
# ---------------------------------------------------------------------------
def test_plan_fail_closed_for_unclassified_cell():
    plan = b0_gate.plan_cells(["zz@IS"], b0_manifest_path=None, repo_root=REPO)
    assert plan["planned"] == []
    assert plan["refused"][0]["classification"] == "unclassified"
    assert "B0" in plan["refused"][0]["reason"]


def test_plan_anchors_pass_on_recorded_precedent():
    plan = b0_gate.plan_cells(list(b0_gate.ANCHOR_CELL_IDS)[:2],
                              b0_manifest_path=None, repo_root=REPO)
    assert sorted(plan["planned"]) == sorted(b0_gate.ANCHOR_CELL_IDS[:2])
    for cell in plan["planned"]:
        assert "cycle-005" in plan["gate_sources"][f"cell:{cell}"]


def _write_b0(tmp_path, cells) -> Path:
    p = tmp_path / "b0_coverage_manifest.json"
    p.write_text(json.dumps({"schema": b0_gate.B0_SCHEMA, "cells": cells}))
    return p


def test_plan_exact_cell_from_b0_manifest(tmp_path):
    p = _write_b0(tmp_path, {"zz@IS": {"classification": "exactly-replayable",
                                       "freeze_citation": "run_config_md5=abc; seeds pinned"}})
    plan = b0_gate.plan_cells(["zz@IS"], b0_manifest_path=p, repo_root=REPO)
    assert plan["planned"] == ["zz@IS"]
    assert plan["gate_sources"]["cell:zz@IS"] == "b0-manifest" or \
        "b0" in plan["gate_sources"]["cell:zz@IS"]


def test_plan_refuses_approximate_and_lost_with_classification(tmp_path):
    p = _write_b0(tmp_path, {
        "zz@IS": {"classification": "approximate", "freeze_citation": "seeds lost"},
        "ly@OOS": {"classification": "lost", "freeze_citation": "no freeze recorded"}})
    plan = b0_gate.plan_cells(["zz@IS", "ly@OOS"], b0_manifest_path=p, repo_root=REPO)
    assert plan["planned"] == []
    by_cell = {r["cell"]: r for r in plan["refused"]}
    assert by_cell["zz@IS"]["classification"] == "approximate"
    assert by_cell["ly@OOS"]["classification"] == "lost"
    assert "never replay" in by_cell["zz@IS"]["reason"]


def test_b0_manifest_bad_schema_fails_closed(tmp_path):
    p = tmp_path / "b0.json"
    p.write_text(json.dumps({"schema": "ayumi-b0-coverage-manifest-v9", "cells": {
        "zz@IS": {"classification": "exactly-replayable", "freeze_citation": "x"}}}))
    with pytest.raises(b0_gate.B0GateError, match="renegotiation"):
        b0_gate.load_b0_manifest(p)


def test_b0_manifest_missing_freeze_citation_fails_closed(tmp_path):
    p = _write_b0(tmp_path, {"zz@IS": {"classification": "exactly-replayable",
                                       "freeze_citation": "  "}})
    with pytest.raises(b0_gate.B0GateError, match="freeze_citation"):
        b0_gate.load_b0_manifest(p)


def test_b0_manifest_bad_classification_fails_closed(tmp_path):
    p = _write_b0(tmp_path, {"zz@IS": {"classification": "probably-fine",
                                       "freeze_citation": "x"}})
    with pytest.raises(b0_gate.B0GateError, match="classification"):
        b0_gate.load_b0_manifest(p)


def test_b0_manifest_absent_path_is_structural_error(tmp_path):
    with pytest.raises(b0_gate.B0GateError, match="FAIL-CLOSED"):
        b0_gate.load_b0_manifest(tmp_path / "absent.json")


# ---------------------------------------------------------------------------
# TFT ingestion re-check (defense in depth for AC8)
# ---------------------------------------------------------------------------
def test_tft_admissible_accepts_b0_exact(tmp_path):
    p = _write_b0(tmp_path, {"zz@IS": {"classification": "exactly-replayable",
                                       "freeze_citation": "md5"}})
    src = b0_gate.assert_tft_admissible("zz@IS", b0_manifest_path=p, repo_root=REPO)
    assert src


def test_tft_admissible_accepts_anchor_precedent():
    src = b0_gate.assert_tft_admissible("kz-adx@OOS", b0_manifest_path=None,
                                        repo_root=REPO)
    assert "cycle-005" in src


def test_tft_admissible_refuses_approximate(tmp_path):
    p = _write_b0(tmp_path, {"zz@IS": {"classification": "approximate",
                                       "freeze_citation": "x"}})
    with pytest.raises(b0_gate.B0GateError, match="approximate"):
        b0_gate.assert_tft_admissible("zz@IS", b0_manifest_path=p, repo_root=REPO)


def test_tft_admissible_refuses_unclassified_without_b0():
    with pytest.raises(b0_gate.B0GateError):
        b0_gate.assert_tft_admissible("not-a-cell@IS", b0_manifest_path=None,
                                      repo_root=REPO)
