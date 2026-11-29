"""Crypto factory enablement tests (card b749ab36).

Covers: crypto pip-size/ATR-bound tables in the fanout admission path
(catalog single source merged into run_fanout), random_search --symbol
BTCUSD grid emission, and export_bars_csv BTC/ETH end-to-end on a
synthetic duckdb (CSV + schema-1 spread stats, pip-size conversion).

Isolation note: every filesystem write in this file targets ``tmp_path``
mirrors; no production ``data/`` path is read or written.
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
import random_search  # noqa: E402
import run_fanout  # noqa: E402
from forex_bot.factory.templates.catalog import (  # noqa: E402
    CRYPTO_SYMBOL_ATR_BOUNDS,
    CRYPTO_SYMBOL_PIP_SIZE,
)


# ---------------- admission-path tables ----------------

def test_pip_size_for_crypto_symbols():
    assert run_fanout.pip_size_for("BTCUSD") == 1.0
    assert run_fanout.pip_size_for("ETHUSD") == 0.1
    # unknown-symbol fail-loud preserved after the merge
    with pytest.raises(SystemExit) as ei:
        run_fanout.pip_size_for("DOGEUSD")
    assert ei.value.code == 2


def test_atr_bounds_present_for_crypto():
    lo, hi = run_fanout.SYMBOL_ATR_BOUNDS["BTCUSD"]
    assert lo < 12.11 < hi  # below observed OKX M15 ATR14 min
    assert hi > 2814.38  # ~2x observed max
    lo, hi = run_fanout.SYMBOL_ATR_BOUNDS["ETHUSD"]
    assert lo < 0.77 < hi
    assert hi > 140.02


def test_resolve_symbol_accepts_crypto():
    assert run_fanout.resolve_symbol({"symbol": "BTCUSD"}) == "BTCUSD"
    assert run_fanout.resolve_symbol({"symbol": "ETHUSD"}) == "ETHUSD"


def test_catalog_tables_single_source():
    """run_fanout tables carry the catalog crypto entries verbatim."""
    for sym, pip in CRYPTO_SYMBOL_PIP_SIZE.items():
        assert run_fanout.SYMBOL_PIP_SIZE[sym] == pip
    for sym, bounds in CRYPTO_SYMBOL_ATR_BOUNDS.items():
        assert run_fanout.SYMBOL_ATR_BOUNDS[sym] == bounds
    # and the legacy FX/XAU entries are untouched
    assert run_fanout.SYMBOL_PIP_SIZE["XAUUSD"] == 0.1
    assert run_fanout.SYMBOL_ATR_BOUNDS["EURUSD"] == (0.00005, 0.015)


# ---------------- random_search --symbol BTCUSD (AC1) ----------------

def test_random_search_btcusd_grid():
    cands = random_search.sample_candidates(5, seed=7, symbol="BTCUSD")
    assert len(cands) == 5
    for c in cands:
        assert "-btcusd-" in c["candidate_id"]
        assert c["timeframe"] in run_fanout.ADMISSION_MIN_BARS
        assert c["params"]


# ---------------- export_bars_csv BTC/ETH end-to-end ----------------

def _mk_duckdb(tmp_path: Path, symbol: str, pip: float, n: int = 40):
    """Synthetic bars table mirroring the live schema (card b749ab36)."""
    db = tmp_path / f"{symbol.lower()}_market.duckdb"
    con = duckdb.connect(str(db))
    con.execute(
        "CREATE TABLE bars (symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT,"
        " open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE,"
        " spread_pips DOUBLE)"
    )
    base_ts = 1_700_000_000  # any seconds-epoch; spread chosen < ATR by far
    rows = []
    for tf, step in (("M15", 900), ("M30", 1800), ("H1", 3600)):
        rows.extend(
            (symbol, tf, base_ts + i * step, 100.0 + i, 101.0 + i, 99.5 + i,
             100.5 + i, 10.0, 2.0 * pip)  # price-domain spread = 2 pips at this pip size
            for i in range(n)
        )
    con.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    # one NULL-spread + one ms-epoch duplicate row to exercise the filters (M15)
    con.execute(
        "INSERT INTO bars VALUES (?, 'M15', ?, 100.0, 101.0, 99.5, 100.5, 1.0, NULL)",
        [symbol, base_ts + n * 900],
    )
    con.execute(
        "INSERT INTO bars VALUES (?, 'M15', ?, 100.0, 101.0, 99.5, 100.5, 1.0, 2.0)",
        [symbol, (base_ts + 5 * 900) * 1000],
    )
    con.close()
    return db


@pytest.mark.parametrize("symbol,pip", [("BTCUSD", 1.0), ("ETHUSD", 0.1)])
def test_export_bars_csv_crypto_end_to_end(tmp_path, symbol, pip):
    db = _mk_duckdb(tmp_path, symbol, pip)
    out_dir = tmp_path / "exports"
    stats_dir = tmp_path / "spreads"
    rc = export_bars_csv.main([
        "--symbol", symbol, "--timeframes", "M15",
        "--db", str(db), "--out-dir", str(out_dir), "--stats-dir", str(stats_dir),
    ])
    # rc 3 = BELOW-ADMISSION verdict: synthetic depth (41 bars) < the 20k
    # M15 floor — the fail-loud flag is the contract, not a failure here.
    assert rc == 3
    csv_path = out_dir / f"{symbol}_M15_full.csv"
    lines = csv_path.read_text().strip().splitlines()
    assert lines[0] == "Date,Open,High,Low,Close,Volume"
    assert len(lines) == 42  # 41 unique M15 bars (ms-epoch dup dropped; NULL-spread row kept as bar)
    stats = json.loads((stats_dir / f"{symbol.lower()}_spread_stats.json").read_text())
    assert stats["schema"] == export_bars_csv.SPREAD_STATS_SCHEMA == "1"
    assert stats["symbol"] == symbol
    assert stats["pip_size"] == pip
    cell = stats["per_timeframe"]["M15"]
    # NULL spread excluded from samples; ms-epoch dup dropped.
    # 41 non-null spread rows inserted (40 loop + 1 ms-epoch reinsert),
    # the dup row is dropped in fetch -> 40 kept samples.
    assert cell["n"] == 40
    for key in ("p50", "p90", "p99", "max", "mean"):
        assert key in cell["spread_pips"]
        assert cell["spread_pips"][key] == pytest.approx(2.0)  # price 2*pip -> 2.0 pips


def test_spread_stats_schema_compat_consumer_contract(tmp_path):
    """Consumer contract: run_fanout.spread_for_tf indexes per_timeframe[tf].spread_pips."""
    symbol, pip = "BTCUSD", 1.0
    db = _mk_duckdb(tmp_path, symbol, pip)
    out_dir = tmp_path / "exports"
    stats_dir = tmp_path / "spreads"
    export_bars_csv.main([
        "--symbol", symbol, "--timeframes", "M15,M30,H1",
        "--db", str(db), "--out-dir", str(out_dir), "--stats-dir", str(stats_dir),
    ])
    stats = json.loads((stats_dir / f"{symbol.lower()}_spread_stats.json").read_text())
    for tf in ("M15", "M30", "H1"):
        assert tf in stats["per_timeframe"]
    info = run_fanout.spread_for_tf(stats, "M15", symbol=symbol)
    assert info["effective_pips"] == pytest.approx(2.0)
    assert info["provisional_floor_pips"] == 0.0  # no crypto entry in the live-gate table
    assert info["stats_p90_pips"] == pytest.approx(2.0)
