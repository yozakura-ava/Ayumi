"""TFT builder unit tests (card 604bc6e7 m2, AC4): verified ingestion, B0
re-check, halted refusal, coverage <80% exclusion + report (synthetic gaps).

Combines a real replay run (synthetic market, lbo@IS) with hand-built run
dirs for gap scenarios.
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import (
    replay,  # noqa: E402
    tft,  # noqa: E402
)
from rsi_v2.features import FEATURE_KEYS, PROVENANCE_KEYS  # noqa: E402

LBO_IS = {"strategy_id": "lbo", "label": "", "diff": {}, "timeframe": "M15",
          "window": "IS"}


def _market_factory(synth_csv_root):
    import rsi_cycle_runner_stageb as R

    def make():
        return R.MarketBars(source="csv", csv_root=str(synth_csv_root),
                            csv_justification="unit fixture (card ddc7e36f note 4 path)")
    return make


# ---------------------------------------------------------------------------
# real replay run -> TFT build -> contract read
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def built_tft(tmp_path_factory, stageb, synth_csv_root):
    out_root = tmp_path_factory.mktemp("tft_run")
    summary = replay.run_replay(requested_cells=[LBO_IS], out_root=out_root, cap=60000,
                                b0_manifest_path=None,
                                market_factory=_market_factory(synth_csv_root))
    out_dir = out_root / "tft"
    header = tft.build_tft(run_dir=Path(summary["run_dir"]), out_dir=out_dir,
                           repo_root=REPO, b0_manifest_path=None)
    return header, out_dir, Path(summary["run_dir"])


def test_built_tft_header_and_rows_contract_valid(built_tft):
    header, out_dir, _run = built_tft
    loaded = C.open_tft(out_dir)
    assert loaded["tft_schema"] == C.TFT_SCHEMA
    assert loaded["row_count"] >= 1
    rows = list(C.iter_rows(out_dir))  # full validation per row
    assert len(rows) == loaded["row_count"]
    row = rows[0]
    assert row["schema"] == C.TFT_SCHEMA
    for f in C.REQUIRED_TRADE_FIELDS:
        assert f in row
    assert set(row["features"]) == set(FEATURE_KEYS)
    assert set(row["provenance"]) == set(PROVENANCE_KEYS)
    # the anchor cell entered via the recorded precedent, cited in the header
    assert "cycle-005" in header["cells"]["lbo@IS"]["gate_source"]


def test_spread_percentile_excluded_and_reported(built_tft):
    header, out_dir, _run = built_tft
    cov = C.cohort_coverage(header, "lbo@IS")
    assert cov["spread_percentile"] == 0.0  # no per-bar spread series exists
    assert "spread_percentile" in C.excluded_features(header, "lbo@IS")
    assert "no-per-bar-spread-series" in header["provenance_notes"]["spread_percentile"]


def test_coverage_floor_honored_per_cohort(built_tft):
    header, _out, _run = built_tft
    for cohort, groups in header["excluded_features"].items():
        for g in groups:
            assert header["coverage"][cohort][g] < tft.COVERAGE_FLOOR


def test_halted_cell_refused_but_healthy_cell_ingested(tmp_path, stageb, synth_csv_root):
    run_dir = tmp_path / "run"
    dcr = {"strategy_id": "dc-rsi", "label": "", "diff": {}, "timeframe": "M15",
           "window": "OOS"}
    replay.run_replay(requested_cells=[LBO_IS, dcr], out_root=tmp_path, cap=60000,
                      b0_manifest_path=None, market_factory=_market_factory(synth_csv_root),
                      run_dir=run_dir)
    victim = run_dir / "cells" / "dc-rsi@OOS" / "trades.json"
    victim.write_text('{"schema": "rsi_v2_trades_v1", "corrupted": true}')
    (run_dir / "cells" / "dc-rsi@OOS" / "COMPLETE.json").write_text(
        json.dumps({"schema": A.COMPLETE_SCHEMA, "cell_id": "dc-rsi@OOS",
                    "artifact": "trades.json", "artifact_sha256": "00" * 32,
                    "completed_at_utc": "2026-01-01T00:00:00Z"}))
    summary = replay.run_replay(requested_cells=[LBO_IS, dcr], out_root=tmp_path,
                                cap=60000, b0_manifest_path=None,
                                market_factory=_market_factory(synth_csv_root),
                                run_dir=run_dir)
    assert summary["halted"] == ["dc-rsi@OOS"]
    header = tft.build_tft(run_dir=run_dir, out_dir=tmp_path / "tft", repo_root=REPO,
                           b0_manifest_path=None)
    assert "dc-rsi@OOS" in {r["cell"] for r in header["refused_cells"]}
    assert "halted" in header["refused_cells"][0]["reason"]
    assert "lbo@IS" in header["cells"]  # healthy cell ingested


def test_corrupt_artifact_refuses_the_build(tmp_path, stageb, synth_csv_root):
    run_dir = tmp_path / "run"
    replay.run_replay(requested_cells=[LBO_IS], out_root=tmp_path, cap=60000,
                                b0_manifest_path=None,
                                market_factory=_market_factory(synth_csv_root),
                                run_dir=run_dir)
    trades = run_dir / "cells" / "lbo@IS" / "trades.json"
    trades.write_text('{"schema": "rsi_v2_trades_v1", "tampered": true}')
    with pytest.raises(tft.TftBuildError, match="integrity"):
        tft.build_tft(run_dir=run_dir, out_dir=tmp_path / "tft", repo_root=REPO,
                      b0_manifest_path=None)


# ---------------------------------------------------------------------------
# hand-built run dirs: synthetic gaps + empty-features refusal
# ---------------------------------------------------------------------------
def _synth_row(i: int, cell: str, *, gap_groups: tuple[str, ...] = ()) -> dict:
    """A fully-populated tft row with optional blocked provenance groups."""
    feats = {
        "session": "london", "day_of_week": "Mon", "entry_hour_utc": 8,
        "atr14": 1.0 + i * 0.01, "atr14_tercile": ("T1", "T2", "T3")[i % 3],
        "atr_vs_sma20": 1.05, "atr_regime": "expanding", "spread_percentile": None,
        "htf_state": "up", "htf_alignment": ("aligned" if i % 2 else "against"),
        "vwap255_side": "premium", "vwap255_dist_atr": 0.4,
        "rsi14": 55.0 + i, "rsi14_state": ("neutral" if i % 3 else "overbought"),
        "adx14": 24.0, "adx14_direction": "up", "streak_length": 1 + (i % 4),
    }
    prov = {g: "primary" for g in PROVENANCE_KEYS}
    prov["spread_percentile"] = "blocked:no-per-bar-spread-series"
    for g in gap_groups:
        prov[g] = "blocked:warmup"
        feats[_value_key(g)] = None
        if g == "atr_tercile":
            feats["atr14_tercile"] = None
        if g == "atr_vs_sma20":
            feats["atr_regime"] = None
        if g == "htf_alignment":
            feats["htf_alignment"] = None
        if g == "vwap255":
            feats["vwap255_dist_atr"] = None
        if g == "rsi_state":
            pass
        if g == "adx":
            feats["adx14_direction"] = None
    return {
        "schema": "rsi_v2_trades_v1", "trade_id": f"{cell}/t{i:06d}", "cell_id": cell,
        "family": cell.split("@")[0], "label": "baseline", "symbol": "XAUUSD",
        "timeframe": "M15", "window": cell.split("@")[1],
        "entry_ts": f"2024-09-09T0{i % 10}:15:00+00:00",
        "exit_ts": f"2024-09-09T0{i % 10}:45:00+00:00",
        "entry_bar_idx": 100 + i, "exit_bar_idx": 104 + i, "bars_held": 4,
        "side": 1 if i % 2 else -1, "session_at_entry": "london",
        "entry_price": 101.0, "sl_price": 99.2, "tp_price": 102.8,
        "exit_reason": "tp" if i % 2 else "sl",
        "outcome_r": (0.8 if i % 2 else -1.02),
        "outcome_r_gross": (1.0 if i % 2 else -1.0),
        "cost_fraction": 0.02, "cost_modeled": True,
        "mfe_r": 1.3, "mae_r": 0.2, "features": feats, "provenance": prov,
    }


def _value_key(group: str) -> str:
    from rsi_v2.contract import _value_key
    return _value_key(group)


def _hand_built_run(tmp_path: Path, cell: str, rows: list[dict]) -> Path:
    """A verified run dir containing one hand-built cell (checksums + marker)
    PLUS a synthetic B0 manifest classifying the cell exactly-replayable
    (so coverage tests exercise the missingness policy, not the gate)."""
    cell_dir = tmp_path / "cells" / cell
    payload = {"schema": A.TRADES_SCHEMA, "cell_id": cell, "rows": rows,
               "row_count": len(rows),
               "cell": {"strategy_id": cell.split("@")[0], "label": "baseline",
                        "timeframe": "M15", "window": cell.split("@")[1],
                        "bars_used": 200, "window_start": "2024-09-06",
                        "window_end": "2024-09-10", "bars_truncated": False,
                        "source_mode": "csv-fallback"},
               "signal_count": len(rows), "features_meta": {},
               "aggregates": {"count": len(rows)}}
    sha = A.write_json_atomic(cell_dir / "trades.json", payload)
    A.write_checksum_sidecar(cell_dir / "trades.json")
    A.write_complete_marker(cell_dir, cell, "trades.json", sha, A.TRADES_SCHEMA)
    manifest = A.build_run_manifest(
        run_id="hand-run", code_commit="0" * 40, container_digest="host-run",
        container_digest_basis="unit", env_fingerprint={"a": 1},
        source_bar_hashes={}, seeds={"values": {}},
        anchors={"windows": {"IS": ("2024-09-06", "2024-09-10")}},
        schema_versions={"trades": A.TRADES_SCHEMA},
        b0_gate={"planned": [cell], "refused": [], "gate_sources": {}},
        cells={cell: {"status": "run", "trades_sha256": sha, "row_count": len(rows)}})
    A.write_json_atomic(tmp_path / "run_manifest.json", manifest)
    b0 = tmp_path / "b0_coverage_manifest.json"
    b0.write_text(json.dumps({
        "schema": "ayumi-b0-coverage-manifest-v1",
        "cells": {cell: {"classification": "exactly-replayable",
                         "freeze_citation": "unit fixture: synthetic freeze md5=deadbeef"}}}))
    return tmp_path


def _synth_b0_path(run_dir: Path) -> Path:
    return run_dir / "b0_coverage_manifest.json"


def test_synthetic_gaps_exclude_under_80_percent(tmp_path):
    """AC4's synthetic-gap test: 30% of rows missing rsi_state -> 70% coverage
    -> EXCLUDED from mining for that cohort and reported; 97% coverage stays
    mineable."""
    rows = []
    for i in range(30):
        gaps = ("rsi_state",) if i % 10 in (0, 1, 2) else ()
        rows.append(_synth_row(i, "zz@IS", gap_groups=gaps))
    run = _hand_built_run(tmp_path, "zz@IS", rows)
    header = tft.build_tft(run_dir=run, out_dir=tmp_path / "tft", repo_root=REPO,
                           b0_manifest_path=_synth_b0_path(run))
    cov = C.cohort_coverage(header, "zz@IS")
    assert cov["rsi_state"] == pytest.approx(0.7)
    assert "rsi_state" in C.excluded_features(header, "zz@IS")
    assert cov["streak"] == 1.0 and "streak" not in C.excluded_features(header, "zz@IS")
    # consumers see the exclusion, not just the builder (spread is blocked
    # everywhere -> 0% coverage -> excluded alongside the synthetic gap)
    assert C.excluded_features(C.open_tft(tmp_path / "tft"), "zz@IS") == \
        ["rsi_state", "spread_percentile"]


def test_synthetic_gaps_at_floor_boundary(tmp_path):
    """Exactly 80% coverage is NOT excluded (floor is exclusive-below)."""
    rows = [_synth_row(i, "zz@IS",
                       gap_groups=("rsi_state",) if i % 5 == 0 else ())
            for i in range(20)]  # 4 of 20 blocked = 80% coverage
    run = _hand_built_run(tmp_path, "zz@IS", rows)
    header = tft.build_tft(run_dir=run, out_dir=tmp_path / "tft", repo_root=REPO,
                           b0_manifest_path=_synth_b0_path(run))
    assert header["coverage"]["zz@IS"]["rsi_state"] == pytest.approx(0.8)
    assert "rsi_state" not in C.excluded_features(header, "zz@IS")


def test_empty_features_section_refuses(tmp_path):
    """The m1 reserved sections must never enter the TFT empty (fail-loud)."""
    rows = [_synth_row(0, "zz@IS")]
    rows[0]["features"] = {}
    rows[0]["provenance"] = {}
    run = _hand_built_run(tmp_path, "zz@IS", rows)
    with pytest.raises(tft.TftBuildError, match="empty features"):
        tft.build_tft(run_dir=run, out_dir=tmp_path / "tft", repo_root=REPO,
                      b0_manifest_path=_synth_b0_path(run))


def test_unclassified_cell_refused_at_ingestion(tmp_path):
    """AC8 defense in depth: a hand-built run for a NON-anchor cell with no
    B0 manifest is refused at TFT ingestion (not just at replay planning)."""
    rows = [_synth_row(i, "zz@IS") for i in range(3)]
    run = _hand_built_run(tmp_path, "zz@IS", rows)
    with pytest.raises(Exception, match="TFT ingestion refused"):
        tft.build_tft(run_dir=run, out_dir=tmp_path / "tft", repo_root=REPO,
                      b0_manifest_path=None)


def test_anchor_cell_accepted_without_b0_manifest(tmp_path):
    rows = [_synth_row(i, "kz-adx@IS") for i in range(3)]
    run = _hand_built_run(tmp_path, "kz-adx@IS", rows)
    header = tft.build_tft(run_dir=run, out_dir=tmp_path / "tft", repo_root=REPO,
                           b0_manifest_path=None)
    assert header["cells"]["kz-adx@IS"]["row_count"] == 3
