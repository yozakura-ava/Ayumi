"""Multisymbol hopper-feed expansion tests (card 929ae3b9).

Covers the per-grid symbol threading end-to-end at the unit level:
run_fanout symbol helpers (resolve/pip/ATR-bounds/spread paths), the
min-move pip-scale trap, random_search --symbol id embedding,
ftmo_paper_stage symbol keying + duplicate fail-loud, optuna killzone
policy flag, export_bars_csv on a synthetic duckdb, and the hopper
drop-path helper's envelope validation.

Isolation note: every filesystem write in this file targets ``tmp_path``
mirrors; relative repo-style strings inside envelope fixtures are relative
to those mirrors and can never touch production ``data/``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import duckdb
import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "factory"))
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))
sys.path.insert(0, str(REPO / "src"))

import export_bars_csv  # noqa: E402
import ftmo_paper_stage  # noqa: E402
import hopper_drop_wave  # noqa: E402
import optuna_walkforward  # noqa: E402
import random_search  # noqa: E402
import run_fanout  # noqa: E402

SPREAD_INFO = {"effective_pips": 3.0, "stats_p90_pips": 2.0, "provisional_floor_pips": 3.0,
               "n_samples": 7, "applied_to": ["SpreadGate", "cost_model", "confidence_ctx"]}


# ---------------- run_fanout symbol resolution ----------------

def test_resolve_symbol_grid_and_fallback():
    assert run_fanout.resolve_symbol({"symbol": "GBPUSD"}) == "GBPUSD"
    assert run_fanout.resolve_symbol({}) == "XAUUSD"
    assert run_fanout.resolve_symbol({"symbol": None}) == "XAUUSD"
    with pytest.raises(SystemExit) as ei:
        run_fanout.resolve_symbol({"symbol": "DOGEUSD"})
    assert ei.value.code == 2


def test_pip_size_and_atr_bounds_per_symbol():
    assert run_fanout.pip_size_for("XAUUSD") == 0.1
    assert run_fanout.pip_size_for("EURUSD") == 0.0001
    assert run_fanout.pip_size_for("GBPUSD") == 0.0001
    assert run_fanout.pip_size_for("USDJPY") == 0.01
    with pytest.raises(SystemExit) as ei:
        run_fanout.pip_size_for("NOPE")
    assert ei.value.code == 2
    assert set(run_fanout.SYMBOL_ATR_BOUNDS) >= {"XAUUSD", "EURUSD", "GBPUSD", "USDJPY"}
    # Min-move threshold sanity: with the CORRECT FX pip size a typical FX
    # ATR (0.001 for EUR-scale pairs, 0.1 for JPY-scale) passes 3x-spread.
    fx_threshold_eur = run_fanout.MIN_MOVE_SPREAD_MULT * 2.0 * run_fanout.pip_size_for("EURUSD")
    fx_threshold_jpy = run_fanout.MIN_MOVE_SPREAD_MULT * 2.0 * run_fanout.pip_size_for("USDJPY")
    assert 0.001 > fx_threshold_eur, "EUR-scale ATR must clear the 3x-spread min-move bar"
    assert 0.1 > fx_threshold_jpy, "JPY-scale ATR must clear the 3x-spread min-move bar"
    # And the legacy XAUUSD constant would have failed the EUR case (the trap):
    assert 0.001 < run_fanout.MIN_MOVE_SPREAD_MULT * 2.0 * run_fanout.XAUUSD_PIP_SIZE


def test_spread_for_tf_symbol_floor():
    stats = {"per_timeframe": {"M15": {"n": 5, "spread_pips": {"p90": 1.5}}}}
    fx = run_fanout.spread_for_tf(stats, "M15", "EURUSD")
    assert fx["provisional_floor_pips"] == 0.0  # no FX floor in the live-gate table
    assert fx["effective_pips"] == 1.5  # measured p90 governs
    xau = run_fanout.spread_for_tf(stats, "M15", "XAUUSD")
    assert xau["provisional_floor_pips"] == 3.0  # bootstrap floor unchanged
    assert xau["effective_pips"] == 3.0


def test_stats_and_samples_paths_per_symbol():
    assert run_fanout.stats_path_for("XAUUSD") == run_fanout.DEFAULT_STATS
    assert run_fanout.stats_path_for("EURUSD") == "data/spreads/eurusd_spread_stats.json"
    assert run_fanout.samples_path_for("GBPUSD") == "data/spreads/gbpusd_spread_samples.jsonl"


def test_gate_config_per_symbol():
    cfg = run_fanout.build_gate_config("M15", SPREAD_INFO, "USDJPY")
    assert cfg.symbol_tf_max_spreads == {"USDJPY:M15": 3.0}
    lo, hi = run_fanout.SYMBOL_ATR_BOUNDS["USDJPY"]
    assert cfg.volatility_min_atr == {"USDJPY": lo}
    assert cfg.volatility_max_atr == {"USDJPY": hi}


# ---------------- random_search symbol embedding ----------------

def test_random_search_symbol_ids():
    fx = random_search.sample_candidates(3, 20261102, "GBPUSD")
    assert all("-gbpusd-rnd20261102-" in c["candidate_id"] for c in fx)
    legacy = random_search.sample_candidates(3, 20261102)
    assert all("-gbpusd-" not in c["candidate_id"] for c in legacy)
    # matched-seed design: identical params across symbols, disjoint ids
    assert [c["params"] for c in fx] == [c["params"] for c in legacy]
    assert {c["candidate_id"] for c in fx}.isdisjoint({c["candidate_id"] for c in legacy})


# ---------------- ftmo_paper_stage symbol keying ----------------

def _summary(tmp_path: Path, candidates: list[dict]) -> Path:
    doc = {"schema": "fanout_run_summary_v1", "candidates": candidates,
           "generated_utc": "2026-11-02T00:00:00"}
    p = tmp_path / "run_summary.json"
    p.write_text(json.dumps(doc))
    return p


def _good_candidate(cid: str, symbol: str | None) -> dict:
    return {"candidate_id": cid, "symbol": symbol, "timeframe": "M15", "family": "f",
            "go_nogo": True, "mean_sharpe": 1.0, "mean_pf": 1.5,
            "windows_passed": 4, "total_windows": 5, "n_signals": 10, "blocked": 1}


def test_ftmo_symbol_keying(tmp_path: Path):
    s = _summary(tmp_path, [_good_candidate("dc-rsi-m15-gbpusd-rnd1-00", "GBPUSD"),
                            _good_candidate("sq-vol-m15-rnd1-00", None)])
    report = tmp_path / "rep.json"
    cfg = tmp_path / "cfg.yaml"
    rc = ftmo_paper_stage.main(["--summary", str(s), "--out-report", str(report),
                                "--out-config", str(cfg)])
    assert rc == 0
    rep = json.loads(report.read_text())
    assert sorted(rep["symbols"]) == ["GBPUSD", "XAUUSD"]
    by_id = {r["candidate_id"]: r for r in rep["results"]}
    assert by_id["dc-rsi-m15-gbpusd-rnd1-00"]["symbol"] == "GBPUSD"
    assert by_id["sq-vol-m15-rnd1-00"]["symbol"] == "XAUUSD"  # legacy rows default
    text = cfg.read_text()
    assert "symbol: GBPUSD" in text
    assert "dc-rsi-m15-gbpusd-rnd1-00" in text


def test_ftmo_duplicate_candidate_id_fail_loud(tmp_path: Path):
    s = _summary(tmp_path, [_good_candidate("dup", "GBPUSD"), _good_candidate("dup", "EURUSD")])
    rc = ftmo_paper_stage.main(["--summary", str(s),
                                "--out-report", str(tmp_path / "r.json"),
                                "--out-config", str(tmp_path / "c.yaml")])
    assert rc == 2


# ---------------- optuna killzone policy flag ----------------

def _art(cid: str, family: str) -> dict:
    return {"candidate_id": cid, "family": family, "schema": "fanout_candidate_v1",
            "status": "completed", "walk_forward": {"go_nogo": True}}


def test_optuna_killzone_policy_flag():
    artifacts = {"a": _art("kz-fresh", "killzone_momentum_grid_v1"),
                 "b": _art("kz-staged", "killzone_momentum_grid_v1"),
                 "c": _art("dc-1", "donchian_breakout_grid_v1")}
    staged = {"kz-staged"}
    fams = ["killzone_momentum_grid_v1", "donchian_breakout_grid_v1"]
    wave3 = optuna_walkforward.select_candidates(artifacts, fams, staged, "wave3_staged_only")
    assert sorted(a["candidate_id"] for a in wave3) == ["dc-1", "kz-staged"]
    modern = optuna_walkforward.select_candidates(artifacts, fams, staged, "all")
    assert sorted(a["candidate_id"] for a in modern) == ["dc-1", "kz-fresh", "kz-staged"]


# ---------------- export_bars_csv synthetic duckdb ----------------

@pytest.fixture()
def synth_db(tmp_path: Path) -> Path:
    db = tmp_path / "market.duckdb"
    con = duckdb.connect(str(db))
    con.execute("""CREATE TABLE bars (
        symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT,
        open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
        volume BIGINT, spread_pips DOUBLE)""")
    base = 1_700_000_000  # seconds epoch, aligned to 15m
    rows = []
    for i in range(40):
        ts = base + i * 900
        rows.append(("GBPUSD", "M15", ts, 1.26 + i * 1e-4, 1.27 + i * 1e-4,
                     1.25 + i * 1e-4, 1.265 + i * 1e-4, 100,
                     0.00008 + (i % 5) * 0.00002))  # PRICE-domain spread
    for i in range(10):  # ms-epoch rows must be normalized
        rows.append(("GBPUSD", "M5", base * 1000 + i * 300_000, 1.26, 1.27, 1.25, 1.265, 50, 0.00013))
    rows.append(("GBPUSD", "M15", base + 0 * 900, 9.9, 9.9, 9.9, 9.9, 1, 0.5))  # dup ts
    con.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.close()
    return db


def test_export_bars_csv_synthetic(synth_db: Path, tmp_path: Path):
    out = tmp_path / "exports"
    stats = tmp_path / "spreads"
    rc = export_bars_csv.main(["--symbol", "GBPUSD", "--timeframes", "M15,M5",
                               "--db", str(synth_db), "--out-dir", str(out),
                               "--stats-dir", str(stats)])
    # rc 3 = BELOW-ADMISSION flag: the synthetic fixture is intentionally tiny
    # vs the 20k/50k floors; export still writes the CSVs (fanout re-checks
    # admission fail-loud at freeze time).
    assert rc == 3
    csv_path = out / "GBPUSD_M15_full.csv"
    lines = csv_path.read_text().splitlines()
    assert lines[0] == "Date,Open,High,Low,Close,Volume"
    assert len(lines) == 41  # 40 unique (dup ts dropped)
    assert lines[1].startswith("2023-11-14")  # 1700000000 -> UTC wall clock
    first_ts = out / "GBPUSD_M5_full.csv"
    assert "2023-11-14" in first_ts.read_text()  # ms epochs normalized to seconds
    doc = json.loads((stats / "gbpusd_spread_stats.json").read_text())
    assert doc["schema"] == "1" and doc["symbol"] == "GBPUSD"
    assert doc["pip_size"] == 0.0001
    assert set(doc["per_timeframe"]) == {"M15", "M5"}
    # price-domain 0.00008-0.00016 must land at 0.8-1.6 PIPS after conversion
    p90 = doc["per_timeframe"]["M15"]["spread_pips"]["p90"]
    assert 0.8 <= p90 <= 1.6, p90
    atr = json.loads((out / "GBPUSD_M15_atr_summary.json").read_text())
    assert atr["atr14"]["max"] >= atr["atr14"]["p50"] > 0


def test_export_unknown_symbol_fail_loud(synth_db: Path, tmp_path: Path):
    rc = export_bars_csv.main(["--symbol", "NOPE", "--timeframes", "M15",
                               "--db", str(synth_db), "--out-dir", str(tmp_path / "o"),
                               "--stats-dir", str(tmp_path / "s")])
    assert rc == 2


# ---------------- hopper_drop_wave validation ----------------

def _mirror(tmp_path: Path) -> Path:
    (tmp_path / "data" / "hopper-queue" / "grids").mkdir(parents=True)
    (tmp_path / "data" / "exports" / "x").mkdir(parents=True)
    (tmp_path / "data" / "hopper-queue" / "grids" / "g.json").write_text("{}")
    return tmp_path


def test_drop_wave_validation(tmp_path: Path):
    root = _mirror(tmp_path)
    good = {"wave_id": "fx-gbpusd-m15", "grid": {"path": "data/hopper-queue/grids/g.json"},
            "data_dir": "data/exports/x", "symbol": "GBPUSD"}
    assert hopper_drop_wave.validate_envelope(good, root) is None
    bad_cases = [
        {**good, "wave_id": ""},
        {**good, "wave_id": "bad slug!"},
        {k: v for k, v in good.items() if k != "grid"},
        {**good, "grid": {"path": "/abs/path.json"}},
        {**good, "grid": {"path": "data/../../etc/passwd"}},
        {**good, "data_dir": "data/exports/missing"},
        {**good, "symbol": "gbp"},
        {**good, "symbol": "GBP USD"},
    ]
    for case in bad_cases:
        assert hopper_drop_wave.validate_envelope(case, root) is not None, case


def test_drop_wave_dry_run_no_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      capsys: pytest.CaptureFixture[str]):
    root = _mirror(tmp_path)
    monkeypatch.setattr(hopper_drop_wave, "REPO_ROOT", root)
    env_file = tmp_path / "env.json"
    env_file.write_text(json.dumps({"wave_id": "fx-eurusd-m15",
                                    "grid": {"path": "data/hopper-queue/grids/g.json"},
                                    "data_dir": "data/exports/x"}))
    assert hopper_drop_wave.main([str(env_file), "--dry-run"]) == 0
    assert "VALID envelope" in capsys.readouterr().out
