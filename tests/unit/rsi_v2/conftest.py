"""Shared fixtures for the rsi_v2 unit tests (card 604bc6e7).

Synthetic, fully deterministic market: no live DuckDB, no numpy-free
pretences — these tests run under the venv interpreter (strategies + duckdb
import chains need numpy; run_test_scope.sh is invoked with
TEST_SCOPE_PY_PYTEST=<venv python>).

CSV naming note (throughput report 2026-11 §0.1 row 5 — STILL OPEN): the
fixtures write ``<SYMBOL>_<TF>_full.csv`` — the factory export convention the
v1 MarketBars reader consumes (card ddc7e36f note 4). The legacy loader's
``<SYMBOL>_<TF>.csv`` expectation is the known filename-mismatch defect; v2
code reads deep CSVs only through MarketBars' ``_full.csv`` paths, so the
defect cannot silently return empty here.
"""

from __future__ import annotations

import copy
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "scripts"

#: Synthetic stand-in for the private ``data/rsi/
#: cycle-005-baseline-regression.json`` record (deliberately excluded from
#: the public repo). Structurally identical to the recorded artifact: schema
#: ``ayumi-rsi-cycle5-baseline-regression-v1``, verdict PASS, 0-tolerance,
#: certifying exactly the 8 RSI2-10 anchor cells. The autouse fixture below
#: redirects ``b0_gate.C5_DEFAULT_PATH`` at it when the real record is not
#: present, so every gate/replay/TFT assertion still runs on a fixture
#: instead of erroring on missing private data.
C5_RECORD = {
    "schema": "ayumi-rsi-cycle5-baseline-regression-v1",
    "cycle": "cycle-005",
    "verdict": "PASS",
    "tolerance": "0",
    "cells": {
        f"{fam}@{win}": {"match": {"all": True}}
        for fam in ("kz-adx", "dc-rsi", "sq-vol", "lbo")
        for win in ("IS", "OOS")
    },
}


@pytest.fixture(scope="session", autouse=True)
def synth_c5_precedent(tmp_path_factory):
    """Point the B0 gate at a synthetic cycle-005 record when the private
    recorded artifact is absent (public checkout / CI)."""
    from rsi_v2 import b0_gate

    real = REPO / "data" / "rsi" / "cycle-005-baseline-regression.json"
    if real.exists():
        yield None
        return
    p = tmp_path_factory.mktemp("c5") / "cycle-005-baseline-regression.json"
    p.write_text(json.dumps(C5_RECORD), encoding="utf-8")
    saved = b0_gate.C5_DEFAULT_PATH
    b0_gate.C5_DEFAULT_PATH = str(p)
    try:
        yield p
    finally:
        b0_gate.C5_DEFAULT_PATH = saved


@pytest.fixture(scope="function")
def c5_payload():
    """A mutable deep copy of the synthetic cycle-005 payload (for tests
    that deliberately corrupt it and expect fail-closed refusals)."""
    return copy.deepcopy(C5_RECORD)
for _p in (str(SCRIPTS), str(REPO / "src"), str(REPO / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

#: Synthetic window (inside the frozen-CSV fixture; envs pinned BEFORE any
#: stageb import — WINDOWS binds at import time).
SYNTH_IS_START = "2024-09-06"
SYNTH_IS_END = "2024-09-10"
SYNTH_H1_START = "2024-07-01"  # EMA200 warmup depth for the HTF feature


@pytest.fixture(scope="session", autouse=True)
def pin_synth_windows():
    """Pin RSI_* envs before the first stageb import in this pytest process.

    CI (card 36c4ef2d): in a full ``pytest tests/unit`` run, COLLECTION imports
    root-level test modules such as tests/unit/test_stageb_duckdb_direct.py,
    whose module-level ``import rsi_cycle_runner_stageb`` binds WINDOWS to the
    wall-clock defaults BEFORE this fixture runs. Evicting the already-imported
    stageb modules (and emission's cached binding) after pinning makes the
    first rsi_v2 import rebind with the synthetic windows; the finalizer
    restores the pre-run environment and evicts again so later root-level
    importers see the same unpinned defaults they would have seen without
    rsi_v2 in the run.
    """
    import sys

    names = ("RSI_IS_START", "RSI_IS_END", "RSI_OOS_START", "RSI_OOS_END")
    saved = {k: os.environ.get(k) for k in names}
    for name, val in (("RSI_IS_START", SYNTH_IS_START), ("RSI_IS_END", SYNTH_IS_END),
                      ("RSI_OOS_START", SYNTH_IS_START), ("RSI_OOS_END", SYNTH_IS_END)):
        os.environ[name] = val

    def _evict_stageb():
        for mod_name in [m for m in sys.modules if m.startswith("rsi_cycle_runner_stageb")]:
            del sys.modules[mod_name]
        em = sys.modules.get("rsi_v2.emission") or sys.modules.get("emission")
        if em is not None and hasattr(em, "_STAGEB"):
            em._STAGEB = None

    _evict_stageb()
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _evict_stageb()


def _m15_day_bars(day: datetime) -> list[dict]:
    """One deterministic trading day of M15 OHLCV rows.

    Pattern per day (London-breakout-retest friendly, XAUUSD pip=0.1):
      h00-06  Asian range oscillating 99.5..100.5 (range = 10 pips: inside
              min 8 / max 60)
      h07     breakout bars closing 101.30 then 101.60 (> asian_high+3pip
              buffer)
      h08     retest bar: low 100.90 (within 1 ATR of asian_high), close
              101.00 (> asian_high) -> retest_long signal; entry 101.00
      h08-10  rally to 103.60 (TP = entry + risk ~= 103.0 -> TP hit)
      h10-23  gentle drift 103.2..104.0 (weekend-free, volume nonzero)
    """
    rows: list[dict] = []

    def add(ts, o, h, lo, c, v=120.0):
        rows.append({"Date": ts.strftime("%Y-%m-%d %H:%M:%S"), "Open": f"{o:.2f}",
                     "High": f"{h:.2f}", "Low": f"{lo:.2f}", "Close": f"{c:.2f}",
                     "Volume": f"{v:.1f}"})

    t = day.replace(hour=0, minute=0)
    # Asian range: 28 bars (h00..h06:45). NOTE (v1 strategy semantics): LBO
    # computes the Asian range ONCE at the day's FIRST evaluate call — at that
    # point only the first Asian bar exists, so that bar alone must span a
    # valid range (12 pips, inside min 8 / max 60) for the day to trade.
    add(t, 99.50, 100.60, 99.40, 99.90)
    t += timedelta(minutes=15)
    seq = [99.60, 99.90, 100.20, 99.80, 100.40, 99.70, 100.10] * 4
    for c in seq[:27]:
        add(t, c - 0.10, c + 0.15, c - 0.15, c)
        t += timedelta(minutes=15)
    # Breakout (h07)
    add(t, 100.80, 101.40, 100.70, 101.30)
    t += timedelta(minutes=15)
    add(t, 101.30, 101.70, 101.20, 101.60)
    t += timedelta(minutes=15)
    # Retest (h08:00) — low must dip under asian_high + 1*ATR (asian_high
    # 100.60, ATR ~0.35 -> threshold ~100.95); close holds above asian_high.
    add(t, 101.20, 101.30, 100.80, 101.00)
    t += timedelta(minutes=15)
    # Rally to TP then drift
    rally = [101.80, 102.30, 102.90, 103.60]
    for c in rally:
        add(t, c - 0.20, c + 0.10, c - 0.30, c)
        t += timedelta(minutes=15)
    drift = [103.40, 103.70, 103.90, 103.50, 103.80, 104.00]
    while t.date() == day.date():  # bounded: fills through 23:45 only
        c = drift[(t.hour * 4 + t.minute // 15) % len(drift)]
        add(t, c - 0.10, c + 0.12, c - 0.12, c)
        t += timedelta(minutes=15)
    return rows


def build_synth_csvs(csv_root: Path) -> Path:
    """Write the synthetic M15 + H1 deep-CSV fixtures; return csv_root."""
    import csv as _csv

    csv_root.mkdir(parents=True, exist_ok=True)
    # M15: Friday 2024-09-06 + Monday 2024-09-09 (day-2 breakout enters with
    # enough warmup bars: LBO needs >= 50 accumulated bars before evaluating).
    m15_rows: list[dict] = []
    for day in (datetime(2024, 9, 6, tzinfo=timezone.utc),
                datetime(2024, 9, 9, tzinfo=timezone.utc)):
        m15_rows.extend(_m15_day_bars(day))
    with (csv_root / "XAUUSD_M15_full.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = _csv.DictWriter(fh, ["Date", "Open", "High", "Low", "Close", "Volume"])
        writer.writeheader()
        writer.writerows(m15_rows)
    # H1: long flat pre-history (EMA200 warmup) + coarse align with the M15
    # pattern (close 100 during ranges, 103.5 after the rallies).
    h1_rows: list[dict] = []
    t = datetime(SYNTH_H1_START and 2024, 7, 1, tzinfo=timezone.utc)
    while t < datetime(2024, 9, 10, tzinfo=timezone.utc):
        if t >= datetime(2024, 9, 6, tzinfo=timezone.utc):
            c = 100.20 if (t.hour < 8 or t.day == 6) else 103.50
        else:
            c = 100.00
        h1_rows.append({"Date": t.strftime("%Y-%m-%d %H:%M:%S"), "Open": f"{c - 0.05:.2f}",
                        "High": f"{c + 0.10:.2f}", "Low": f"{c - 0.10:.2f}",
                        "Close": f"{c:.2f}", "Volume": "500.0"})
        t += timedelta(hours=1)
    with (csv_root / "XAUUSD_H1_full.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = _csv.DictWriter(fh, ["Date", "Open", "High", "Low", "Close", "Volume"])
        writer.writeheader()
        writer.writerows(h1_rows)
    return csv_root


@pytest.fixture(scope="session")
def synth_csv_root(tmp_path_factory) -> Path:
    return build_synth_csvs(tmp_path_factory.mktemp("synth_market"))


@pytest.fixture(scope="session")
def synth_market(synth_csv_root):
    """CSV-fallback MarketBars over the synthetic fixture (justified per card
    ddc7e36f note 4: the duckdb-snapshot source is unusable for unit scope)."""
    import rsi_cycle_runner_stageb as R

    return R.MarketBars(source="csv", csv_root=str(synth_csv_root),
                        csv_justification="unit fixture: deterministic synthetic "
                                          "CSV market (card 604bc6e7 tests)")


@pytest.fixture(scope="session")
def stageb():
    """The imported v1 stageb module with synthetic window pins + market source."""
    import rsi_cycle_runner_stageb as R
    from rsi_v2 import emission

    expected = {"IS": (SYNTH_IS_START, SYNTH_IS_END), "OOS": (SYNTH_IS_START, SYNTH_IS_END)}
    mod = emission.get_stageb(expected_windows=expected)
    assert {w: tuple(v) for w, v in R.WINDOWS.items()} == expected
    return mod
