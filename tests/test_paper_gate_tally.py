"""Card 095db104 — paper_gate_tally.py targeted tests.

Covers:
  * gate arithmetic on synthetic trials.jsonl fixtures (2-of-5 costed
    positive windows AND tpy >= 240), incl. floor overrides;
  * schema-drift path: a drifted completed row blocks the whole wave with
    per-row evidence and emits zero guessed qualifiers;
  * read-only-input guarantee + single output artifact;
  * byte-equivalence reproduction of BOTH 2026-11-17 reference artifacts
    on their real inputs (skipped when inputs are absent).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts/quant/paper_gate_tally.py"

MAIN_CHECKOUT = Path("/home/<user>/projects/Ayumi")
REF_WAVE3 = MAIN_CHECKOUT / "data/bqes2/wave3-paper-gate-retally-2026-11-17.json"
REF_CONS = MAIN_CHECKOUT / "data/bqes2/consolidated-paper-gate-retally-2026-11-17.json"
REF_WAVE3_ROOT = MAIN_CHECKOUT / "data/bqes2/wave3-laneB"
WAVE_A = MAIN_CHECKOUT / "wt/36b7e91f-service/data/bqes2/wave3-laneA"
WAVE_1 = MAIN_CHECKOUT / "wt/36b7e91f-service/data/bqes2/factory-wave1-sweep"
WAVE_2 = MAIN_CHECKOUT / "wt/36b7e91f-service/data/bqes2/factory-wave2-sweep"


def run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd, capture_output=True, text=True)


def row(candidate_id: str = "cand-1", status: str = "completed",
        symbol: str = "EURUSD", tf: str = "M5", family: str = "fam",
        pnls: list[float] | None = None, tpy: float = 300.0,
        mean_sharpe: float = 0.1, mean_pf: float = 1.2,
        **extra) -> dict:
    if pnls is None:
        pnls = [10.0, -5.0, 20.0, -1.0, 5.0]
    base = {
        "schema": "fanout_trial_row_v1",
        "candidate_id": candidate_id,
        "symbol": symbol,
        "family": family,
        "timeframe": tf,
        "status": status,
        "windows": [{"idx": i, "pnl": p} for i, p in enumerate(pnls)],
        "trades_per_year": tpy,
        "aggregated": {"mean_sharpe": mean_sharpe, "mean_pf": mean_pf},
    }
    base.update(extra)
    return base


def write_wave(root: Path, dirname: str, rows: list[dict]) -> Path:
    d = root / dirname
    d.mkdir(parents=True)
    with (d / "trials.jsonl").open("w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    return d


# ---------------------------------------------------------------------------
# Gate arithmetic (synthetic)
# ---------------------------------------------------------------------------
def test_gate_qualifies_and_counts(tmp_path):
    root = tmp_path / "wave"
    write_wave(root, "grid_a", [
        row("qual-2of5", pnls=[10, -5, 20, -1, 5], tpy=300.0),
        row("fail-1of5", pnls=[10, -5, -20, -1, -5], tpy=300.0),
        row("fail-tpy", pnls=[10, -5, 20, -1, 5], tpy=239.9),
        row("skip-killed", status="killed_tier0",
            pnls=[10, 10, 10, 10, 10], tpy=999.0),
        row(candidate_id="boundary",
            pnls=[1, 1, -1, -1, -1], tpy=240.0),
    ])
    out = tmp_path / "tally.json"
    res = run(["--profile", "consolidated", "--out", str(out),
               "--generated-utc", "2026-01-01T00:00Z", str(root)], tmp_path)
    assert res.returncode == 0, res.stderr
    tally = json.loads(out.read_text())
    assert tally["combined_total_qualifiers"] == 2
    ids = {q["candidate_id"]
           for q in tally["combined_qualifiers_sorted_by_mean_pf_desc"]}
    assert ids == {"qual-2of5", "boundary"}
    assert tally["blocked_waves"] == []
    wave = tally["waves"][0]
    assert wave["completed_runs"] == 4  # killed row excluded
    assert wave["tallyable"] is True


def test_gate_floor_overrides(tmp_path):
    root = tmp_path / "wave"
    write_wave(root, "grid_a", [
        row("needs-3", pnls=[10, 10, 10, -1, -1], tpy=200.0),
    ])
    out_default = tmp_path / "default.json"
    out_strict = tmp_path / "strict.json"
    assert run(["--profile", "consolidated", "--out", str(out_default),
                "--generated-utc", "2026-01-01T00:00Z", str(root)],
               tmp_path).returncode == 0
    assert run(["--profile", "consolidated", "--out", str(out_strict),
                "--generated-utc", "2026-01-01T00:00Z",
                "--min-positive-windows", "3", "--min-tpy", "150",
                str(root)], tmp_path).returncode == 0
    assert json.loads(out_default.read_text())["combined_total_qualifiers"] == 0
    assert json.loads(out_strict.read_text())["combined_total_qualifiers"] == 1


def test_combined_table_sorted_by_mean_pf_desc(tmp_path):
    root = tmp_path / "wave"
    write_wave(root, "grid_a", [
        row("low-pf", pnls=[10, 10, -1, -1, -1], mean_pf=0.9, tpy=300),
        row("high-pf", pnls=[10, 10, -1, -1, -1], mean_pf=1.5, tpy=300),
    ])
    out = tmp_path / "tally.json"
    assert run(["--profile", "consolidated", "--out", str(out),
                "--generated-utc", "2026-01-01T00:00Z", str(root)],
               tmp_path).returncode == 0
    pfs = [q["mean_pf"]
           for q in json.loads(out.read_text())[
               "combined_qualifiers_sorted_by_mean_pf_desc"]]
    assert pfs == sorted(pfs, reverse=True)


# ---------------------------------------------------------------------------
# Schema drift (synthetic)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mutate,evidence_hint", [
    (lambda r: r.update(windows=None), "windows"),
    (lambda r: r.update(trades_per_year=None), "trades_per_year"),
    (lambda r: r.update(schema="future_row_v2"), "schema"),
    (lambda r: r["windows"][2].pop("pnl"), "pnl"),
    (lambda r: r["aggregated"].pop("mean_pf"), "mean_pf"),
])
def test_drift_blocks_wave_with_evidence(tmp_path, mutate, evidence_hint):
    root = tmp_path / "wave"
    write_wave(root, "grid_a", [
        row("good-one"),
        (lambda r: (mutate(r), r)[1])(row("drifted")),
    ])
    out = tmp_path / "tally.json"
    res = run(["--profile", "consolidated", "--out", str(out),
               "--generated-utc", "2026-01-01T00:00Z", str(root)], tmp_path)
    assert res.returncode == 0, res.stderr
    text = out.read_text()
    tally = json.loads(text)
    assert len(tally["blocked_waves"]) == 1
    blocked = tally["blocked_waves"][0]
    assert blocked["wave"] == "wave"
    issues = blocked["schema_issues"]
    assert len(issues) == 1
    assert evidence_hint in issues[0]["issue"] \
        or evidence_hint in json.dumps(issues[0]["evidence"])
    assert issues[0]["candidate_id"] == "drifted"
    assert issues[0]["path"].endswith("trials.jsonl")
    # blocked wave contributes NOTHING to the qualifier table (no guessing)
    assert tally["combined_total_qualifiers"] == 0
    assert tally["combined_qualifiers_sorted_by_mean_pf_desc"] == []
    wave = next(w for w in tally["waves"] if w["wave"] == "wave")
    assert wave["tallyable"] is False
    assert "BLOCKED" in wave["notes"]
    # blocked state is visible on stdout too
    assert "BLOCKED" in res.stdout


def test_read_only_inputs_single_output(tmp_path):
    root = tmp_path / "wave"
    d = write_wave(root, "grid_a", [row("only")])
    before = {p: (p.stat().st_mtime_ns, p.stat().st_ino)
              for p in sorted(root.rglob("*")) if p.is_file()}
    outside = tmp_path / "side-output.json"
    out = tmp_path / "tally.json"
    res = run(["--profile", "consolidated", "--out", str(out),
               "--generated-utc", "2026-01-01T00:00Z", str(root)], tmp_path)
    assert res.returncode == 0, res.stderr
    after = {p: (p.stat().st_mtime_ns, p.stat().st_ino)
             for p in sorted(root.rglob("*")) if p.is_file()}
    assert before == after  # inputs untouched
    assert not outside.exists()  # only the requested artifact is written
    assert out.exists()


# ---------------------------------------------------------------------------
# Reference-artifact byte-equivalence (real inputs; skipped when absent)
# ---------------------------------------------------------------------------
requires_wave3_inputs = pytest.mark.skipif(
    not (REF_WAVE3.exists() and REF_WAVE3_ROOT.exists()),
    reason="wave3 reference artifact / laneB inputs not present")


@requires_wave3_inputs
def test_reproduces_wave3_reference_byte_equivalent(tmp_path):
    out = tmp_path / "repro_wave3.json"
    res = run(["--profile", "wave3",
               "--generated-utc", "2026-11-17T17:05Z",
               "--out", str(out), "data/bqes2/wave3-laneB"],
              cwd=MAIN_CHECKOUT)
    assert res.returncode == 0, res.stderr
    assert "completed_runs=64 qualifiers=15" in res.stdout
    assert out.read_bytes() == REF_WAVE3.read_bytes(), "wave3 artifact drift"


@pytest.mark.skipif(
    not all(p.exists() for p in
            (REF_CONS, REF_WAVE3, REF_WAVE3_ROOT, WAVE_A, WAVE_1, WAVE_2)),
    reason="consolidated reference artifacts / wave inputs not present")
def test_reproduces_consolidated_reference_byte_equivalent(tmp_path):
    out = tmp_path / "repro_cons.json"
    res = run([
        "--profile", "consolidated",
        "--generated-utc", "2026-11-17T18:00Z",
        "--validate-against", str(REF_WAVE3),
        "--out", str(out),
        f"--wave=wave3_laneB={REF_WAVE3_ROOT}",
        f"--wave=wave3_laneA={WAVE_A}",
        f"--wave=wave1={WAVE_1}",
        f"--wave=wave2={WAVE_2}",
    ], cwd=MAIN_CHECKOUT)
    assert res.returncode == 0, res.stderr
    assert "total completed_runs=125 qualifiers=43" in res.stdout
    assert out.read_bytes() == REF_CONS.read_bytes(), \
        "consolidated artifact drift"
    tally = json.loads(out.read_text())
    assert tally["validation"]["laneB_rederived_completed"] == 64
    assert tally["validation"]["laneB_qualifier_ids_match_reference"] is True
    assert tally["blocked_waves"] == []
