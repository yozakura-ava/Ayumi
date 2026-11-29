"""Cycle-005 runner unit tests (card 0e9463ca, HR5 targeted scope).

Pure-unit: no bar CSV, no heavy runs, no docker needed.  Exercises the
regression-guard comparators (0-tolerance), recorded-anchor extraction/env
pinning, the A1 regime-gate shim on a fake runner module, and the CSV
coverage probe.  Full-window runs remain the detached pipeline's job.
"""

import os
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import rsi_cycle_runner_stageb_c5 as c5  # noqa: E402


# ---------------------------------------------------------------------------
# recorded anchors / env pinning
# ---------------------------------------------------------------------------
def test_recorded_anchors_from_cells():
    cells = {
        "kz-adx@IS": {"bars": {"window_start": "2024-09-06", "window_end": "2026-03-31", "bar_cap": 60000}},
        "kz-adx@OOS": {"bars": {"window_start": "2026-04-01", "window_end": "2026-10-27", "bar_cap": 60000}},
        "kz-adx/adx25@OOS": {"bars": {"window_start": "2026-04-01", "window_end": "2026-10-27", "bar_cap": 60000}},
    }
    anchors = c5._recorded_anchors(cells)
    assert anchors["IS"] == ("2024-09-06", "2026-03-31", 60000)
    assert anchors["OOS"] == ("2026-04-01", "2026-10-27", 60000)


def test_pin_env_sets_and_conflicts(monkeypatch):
    anchors = {"IS": ("2024-09-06", "2026-03-31", 60000),
               "OOS": ("2026-04-01", "2026-10-27", 60000)}
    for k in ("RSI_IS_START", "RSI_IS_END", "RSI_OOS_START", "RSI_OOS_END"):
        monkeypatch.delenv(k, raising=False)
    c5._pin_env_from_anchors(anchors)
    assert os.environ["RSI_OOS_START"] == "2026-04-01"
    assert os.environ["RSI_OOS_END"] == "2026-10-27"
    assert os.environ["RSI_IS_START"] == "2024-09-06"
    monkeypatch.setenv("RSI_OOS_START", "2026-10-28")
    with pytest.raises(SystemExit, match="conflicts with recorded anchor"):
        c5._pin_env_from_anchors(anchors)


# ---------------------------------------------------------------------------
# 0-tolerance comparators
# ---------------------------------------------------------------------------
def _fp(n, expR, pf, used, ws="2026-04-01", we="2026-10-27"):
    return {"n_trades": n, "expectancy_r": expR, "profit_factor": pf,
            "bars_used": used, "window_start": ws, "window_end": we,
            "bars_truncated": False}


def test_matches_requires_exact_equality():
    rec = _fp(786, -0.4430661577608142, 0.4817, 13568)
    ok = c5._matches(rec, _fp(786, -0.4430661577608142, 0.4817, 13568))
    assert ok["all"] is True
    # one-ulp drift on expectancy must FAIL (0 tolerance, E1 lesson)
    drifted = _fp(786, -0.4430661577608143, 0.4817, 13568)
    bad = c5._matches(rec, drifted)
    assert bad["expectancy_exact"] is False and bad["all"] is False
    bad_n = c5._matches(rec, _fp(785, -0.4430661577608142, 0.4817, 13568))
    assert bad_n["trade_count_exact"] is False


def test_cell_fingerprint_fields():
    cell = {"trades": {"count": 2, "expectancy_r": 0.5, "profit_factor": 1.5},
            "bars": {"bars_used": 10, "window_start": "a", "window_end": "b",
                     "bars_truncated": True}}
    fp = c5._cell_fingerprint(cell)
    assert fp["n_trades"] == 2 and fp["bars_used"] == 10 and fp["bars_truncated"] is True


# ---------------------------------------------------------------------------
# A1 regime-gate shim on a fake runner module
# ---------------------------------------------------------------------------
def _bar(c, h=None, l=None):
    return types.SimpleNamespace(close=c, high=h if h is not None else c, low=l if l is not None else c)


def _install_fake_r(monkeypatch, bars, signals):
    fake = types.SimpleNamespace()
    fake.walk_signals = lambda sid, label, diff, b: (list(signals), {"raw": True})
    captured = {}

    def fake_orig(sid, label, diff, b):
        captured["diff"] = dict(diff or {})
        return list(signals), {"raw": True}

    fake.walk_signals = fake_orig
    c5._install_regime_shim(fake)
    return fake, captured


def _flat_bars(n=260, c=100.0):
    return [_bar(c) for _ in range(n)]


def test_regime_shim_filters_side_vs_ma(monkeypatch):
    # flat series: ATR = 0 everywhere -> atr == its SMA -> expansion is False
    bars = _flat_bars(260, c=100.0)
    fake, captured = _install_fake_r(monkeypatch, bars, [])
    diff = {"regime_mode": "ma+atr", "regime_ma_period": 200,
            "regime_atr_period": 14, "regime_atr_sma_period": 20,
            "strategy_untouched_key": 7}
    # close == MA (100): neither side passes side_ok; regime_* must be stripped
    kept, meta = fake.walk_signals("kz-adx", "regimeA1", diff, bars)
    assert captured["diff"] == {"strategy_untouched_key": 7}
    assert kept == [] and meta["regime_gate"]["signals_seen"] == 0

    # side test is ATR-independent in "ma" mode: long above MA kept, below dropped
    def fake_with(sig):
        f = types.SimpleNamespace()
        f.walk_signals = lambda sid, label, diff, b: (list(sig), {})
        c5._install_regime_shim(f)
        return f

    bars_up = [_bar(100.0) for _ in range(200)] + [_bar(140.0, h=150.0, l=90.0) for _ in range(60)]
    kept, meta = fake_with([(250, 95.0, 110.0, 1)]).walk_signals(
        "kz-adx", "regimeA1-ma", {"regime_mode": "ma", "regime_ma_period": 200}, bars_up)
    assert len(kept) == 1 and meta["regime_gate"]["signals_kept"] == 1

    bars_dn = [_bar(140.0) for _ in range(200)] + [_bar(100.0, h=150.0, l=90.0) for _ in range(60)]
    kept, meta = fake_with([(250, 95.0, 110.0, 1)]).walk_signals(
        "kz-adx", "regimeA1-ma", {"regime_mode": "ma", "regime_ma_period": 200}, bars_dn)
    assert kept == [] and meta["regime_gate"]["signals_seen"] == 1
    assert meta["regime_gate"]["signals_kept"] == 0


def test_regime_shim_short_side_and_ma_only_mode(monkeypatch):
    # downtrend then short signal: short kept when close < MA in "ma" mode
    bars = [_bar(140.0) for _ in range(200)] + [_bar(90.0, h=145.0, l=85.0) for _ in range(60)]
    fake, _ = _install_fake_r(monkeypatch, bars, [])
    sig_short = [(250, 95.0, 80.0, -1)]
    # flat 140 history then drop: TR spikes then decays; force ma-only so ATR is irrelevant
    kept, meta = fake.walk_signals("kz-adx", "regimeA1-ma",
                                   {"regime_mode": "ma", "regime_ma_period": 200}, bars)
    # signals list empty -> nothing kept
    assert meta["regime_gate"]["signals_seen"] == 0
    # long signal on the same down-regime must be dropped by side test
    long_bars = bars
    fake_long = types.SimpleNamespace()
    fake_long.walk_signals = lambda sid, label, diff, b: ([(250, 95.0, 150.0, 1)], {})
    c5._install_regime_shim(fake_long)
    kept, meta = fake_long.walk_signals("dc-rsi", "regimeA1-ma",
                                        {"regime_mode": "ma", "regime_ma_period": 200}, long_bars)
    assert kept == [] and meta["regime_gate"]["signals_kept"] == 0
    # short below MA survives ma-only gate
    fake_short = types.SimpleNamespace()
    fake_short.walk_signals = lambda sid, label, diff, b: ([(250, 95.0, 80.0, -1)], {})
    c5._install_regime_shim(fake_short)
    kept, meta = fake_short.walk_signals("dc-rsi", "regimeA1-ma",
                                         {"regime_mode": "ma", "regime_ma_period": 200}, bars)
    assert len(kept) == 1 and kept[0][3] == -1 and meta["regime_gate"]["signals_kept"] == 1


def test_regime_shim_expansion_gate_blocks_flat_series(monkeypatch):
    # flat closes -> ATR == SMA(ATR) -> NOT expansion -> even side-correct long dropped
    bars = _flat_bars(260, c=100.0)
    fake = types.SimpleNamespace()
    fake.walk_signals = lambda sid, label, diff, b: ([(250, 95.0, 150.0, 1)], {})
    c5._install_regime_shim(fake)
    kept, meta = fake.walk_signals("kz-adx", "regimeA1",
                                   {"regime_mode": "ma+atr", "regime_ma_period": 200}, bars)
    # close == MA on flat series, so side test also fails; use rising close for side pass
    bars_rise = [_bar(100.0) for _ in range(200)] + [_bar(100.0 + 2 * i, h=100.0 + 3 * i, l=99.0 + i) for i in range(60)]
    fake2 = types.SimpleNamespace()
    fake2.walk_signals = lambda sid, label, diff, b: ([(259, 95.0, 150.0, 1)], {})
    c5._install_regime_shim(fake2)
    kept, meta = fake2.walk_signals("kz-adx", "regimeA1",
                                    {"regime_mode": "ma+atr", "regime_ma_period": 200}, bars_rise)
    assert meta["regime_gate"]["signals_seen"] == 1
    # rising drift with real ranges => expansion active => kept
    assert len(kept) == 1


# ---------------------------------------------------------------------------
# CSV coverage probe
# ---------------------------------------------------------------------------
def test_csv_last_date_probe(tmp_path, monkeypatch):
    d = tmp_path / "data" / "exports" / "market_bars_deep"
    d.mkdir(parents=True)
    csv = d / "XAUUSD_M15_full.csv"
    csv.write_text("Date,Open,High,Low,Close,Volume\n2026-10-26 20:30:00,1,1,1,1,1\n2026-11-10 23:45:00,2,2,2,2,2\n")
    monkeypatch.setattr(c5, "REPO_ROOT", tmp_path)
    assert c5._csv_last_date() == "2026-11-10"
