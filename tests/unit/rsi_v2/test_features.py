"""Feature-series + provenance unit tests (card 604bc6e7, RSI2-4/RSI2-16).

Proves the O(N) fast series match their library references (sampled), that
provenance tokens obey the RSI2-16 grammar exactly, and that warmups are
row-level ``blocked`` — never silent proxies.
"""

import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2.features import (  # noqa: E402
    FEATURE_KEYS,
    PROVENANCE_KEYS,
    atr_series,
    attach_features,
    di_series,
    rsi_series,
    tercile_bounds,
    vwap255_series,
)


def _bars(n=400, start=100.0, step=0.35, volume=90.0):
    """Deterministic zig-zag bars (no RNG): closes alternate +/- step."""
    out = []
    t = datetime(2024, 9, 6, tzinfo=timezone.utc)
    c = start
    for i in range(n):
        o = c
        c = c + (step if i % 2 == 0 else -step * 0.6)
        h = max(o, c) + 0.20
        lo = min(o, c) - 0.20
        out.append(types.SimpleNamespace(time=t, open=o, high=h, low=lo, close=c,
                                         volume=volume))
        t += timedelta(minutes=15)
    return out


# ---------------------------------------------------------------------------
# series equivalence: fast path == library reference (sampled)
# ---------------------------------------------------------------------------
def test_rsi_series_matches_library(bars_factory=None):
    from forex_bot.factory.templates.indicators import rsi as lib_rsi

    bars = _bars(300)
    closes = [b.close for b in bars]
    series = rsi_series(closes)
    assert series[13] is None and series[14] is not None
    idx = [30, 77, 149, 222, 299]
    for i in idx:
        assert series[i] == pytest.approx(lib_rsi(closes[:i + 1]), abs=1e-9)


def test_atr_series_matches_marketstate_semantics():
    bars = _bars(300)
    series = atr_series(bars)
    assert series[13] is None and series[14] is not None
    # MarketState.atr semantics: mean of TRs of the last 14 bars (i>0 guard)
    for i in (20, 150, 299):
        trs = []
        for j in range(i - 13, i + 1):  # 14 TRs ending at i
            prev = bars[j - 1]
            b = bars[j]
            trs.append(max(b.high - b.low,
                           abs(b.high - prev.close), abs(b.low - prev.close)))
        assert series[i] == pytest.approx(sum(trs) / 14, abs=1e-9)


def test_di_series_warmup_and_ordering():
    bars = _bars(200)
    pdi, mdi = di_series(bars)
    # DI values exist from period+1 (Wilder seed consumes the first `period`
    # TR/DM values); the ADX LEVEL's own 2*period warmup lives in _adx_series.
    assert pdi[14] is None and pdi[15] is not None
    assert mdi[15] is not None
    # DI values are percentages
    for i in (50, 120, 199):
        assert 0.0 <= pdi[i] <= 100.0 and 0.0 <= mdi[i] <= 100.0


def test_vwap255_warmup_then_present():
    bars = _bars(300, volume=50.0)
    series = vwap255_series(bars)
    assert series[254] is None and series[255] is not None
    # spot-check the definition: mean of typical price over prior 255 bars
    i = 280
    tps = [(b.high + b.low + b.close) / 3 for b in bars[i - 255:i]]
    assert series[i] == pytest.approx(sum(tps) / 255, abs=1e-9)


def test_vwap_zero_volume_is_none_not_zero():
    bars = _bars(300, volume=0.0)
    series = vwap255_series(bars)
    assert all(v is None for v in series)  # zero-volume window: honest None


# ---------------------------------------------------------------------------
# terciles: deterministic integer cuts
# ---------------------------------------------------------------------------
def test_tercile_bounds_deterministic_and_ordered():
    q1, q2 = tercile_bounds([3.0, 1.0, 6.0, 4.0, 2.0, 5.0])
    assert q1 <= q2
    assert (q1, q2) == tercile_bounds([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])  # sort-invariant
    assert tercile_bounds([]) is None


def test_tercile_ties_fall_to_lower_bucket():
    # sorted [1,1,1,2,3,3]: q1 = s[(6-1)//3] = s[1] = 1.0; q2 = s[3] = 2.0
    q1, q2 = tercile_bounds([1.0, 1.0, 1.0, 2.0, 3.0, 3.0])
    assert q1 == 1.0 and q2 == 2.0  # deterministic integer cuts


# ---------------------------------------------------------------------------
# attach_features: provenance grammar, warmup blocking, tercile buckets
# ---------------------------------------------------------------------------
def _fake_rows(n_trades, bar_idxs, sides):
    rows = []
    for k, (i0, side) in enumerate(zip(bar_idxs, sides, strict=True)):
        rows.append({"trade_id": f"c/t{k:06d}", "entry_bar_idx": i0, "side": side})
    return rows


def test_attach_features_primary_after_warmups(stageb):
    bars = _bars(400)
    rows = _fake_rows(2, [300, 350], [1, -1])
    meta = attach_features(rows, bars=bars, htf_bars=None, stageb=stageb)
    row = rows[0]
    # after full warmup every computable feature is primary
    assert row["provenance"]["session"] == "primary"
    assert row["provenance"]["day_of_week"] == "primary"
    assert row["provenance"]["entry_hour"] == "primary"
    assert row["provenance"]["atr_tercile"] == "primary"
    assert row["provenance"]["atr_vs_sma20"] == "primary"
    assert row["provenance"]["rsi_state"] == "primary"
    assert row["provenance"]["adx"] == "primary"
    assert row["provenance"]["vwap255"] == "primary"
    assert row["provenance"]["streak"] == "primary"
    # spread percentile is BLOCKED everywhere today (no per-bar series)
    assert row["provenance"]["spread_percentile"] == "blocked:no-per-bar-spread-series"
    assert row["features"]["spread_percentile"] is None
    # HTF with no H1 history is blocked — never proxied
    assert row["provenance"]["htf_alignment"] == "blocked:no-h1-history-at-entry"
    # values present + categorical vocabularies
    assert row["features"]["atr14_tercile"] in ("T1", "T2", "T3")
    assert row["features"]["atr_regime"] in ("expanding", "contracting")
    assert row["features"]["rsi14_state"] in ("oversold", "neutral", "overbought")
    assert row["features"]["adx14_direction"] in ("up", "down", "flat")
    assert row["features"]["vwap255_side"] in ("premium", "discount", "at")
    assert row["features"]["streak_length"] >= 1
    assert row["features"]["session"] in ("asian", "london", "ny_am", "ny_pm", "outside")
    # grammar + key-set invariants
    assert set(row["provenance"]) == set(PROVENANCE_KEYS)
    assert FEATURE_KEYS and all(k in row["features"] for k in FEATURE_KEYS)
    for flag in row["provenance"].values():
        assert flag == "primary" or flag.startswith("blocked") or flag.startswith("fallback:")
    # equivalence checks were measured and recorded
    assert meta["equivalence"]["rsi_series_vs_indicators_rsi"]["checked"] > 0
    assert meta["equivalence"]["adx_series_vs_stageb_adx"]["checked"] > 0
    assert meta["equivalence"]["atr_series_vs_marketstate_atr"]["checked"] > 0


def test_attach_features_warmup_rows_blocked(stageb):
    bars = _bars(400)
    rows = _fake_rows(2, [5, 100], [1, 1])  # bar 5: before every warmup
    attach_features(rows, bars=bars, htf_bars=None, stageb=stageb)
    early = rows[0]
    assert early["provenance"]["atr_tercile"].startswith("blocked")
    assert early["provenance"]["rsi_state"].startswith("blocked")
    assert early["provenance"]["adx"].startswith("blocked")
    assert early["provenance"]["vwap255"].startswith("blocked")
    assert early["provenance"]["atr_vs_sma20"].startswith("blocked")
    assert early["features"]["rsi14"] is None
    mid = rows[1]  # bar 100: past ATR/RSI/ADX warmups, before VWAP-255
    assert mid["provenance"]["rsi_state"] == "primary"
    assert mid["provenance"]["vwap255"].startswith("blocked")


def test_attach_features_htf_fallback_on_gap(stageb):
    bars = _bars(400)
    # H1 history with FULL EMA200 depth but STALE at the entry: 260 hourly
    # bars ENDING 2024-09-05 00:00; entries sit on 2024-09-09 (~99h later) ->
    # the last-KNOWN EMA state is used with a fallback citation.
    h1 = [types.SimpleNamespace(
        time=datetime(2024, 8, 25, 12, 0, tzinfo=timezone.utc) + timedelta(hours=i),
        open=99.0, high=101.0, low=98.0, close=100.0 + (0.05 if i % 2 else 0.0),
        volume=10.0) for i in range(260)]
    assert h1[-1].time == datetime(2024, 9, 5, 7, 0, tzinfo=timezone.utc)
    rows = _fake_rows(1, [300], [1])  # entry ts = 2024-09-09 03:00 UTC
    attach_features(rows, bars=bars, htf_bars=h1, stageb=stageb)
    flag = rows[0]["provenance"]["htf_alignment"]
    assert flag.startswith("fallback:last-known-h1-ema(gap=")
    assert rows[0]["features"]["htf_state"] in ("up", "down", "mixed")


def test_attach_features_htf_primary_when_fresh(stageb):
    bars = _bars(400)
    base = datetime(2024, 8, 1, tzinfo=timezone.utc)
    # fresh hourly series with > 200 bars BEFORE the entry (bar 300 = 75h in)
    h1 = []
    t = base
    for i in range(1200):
        h1.append(types.SimpleNamespace(time=t, open=99.0, high=101.0, low=98.0,
                                        close=100.0 + (0.05 if i % 2 else 0.0), volume=10.0))
        t += timedelta(hours=1)
    rows = _fake_rows(1, [300], [1])
    attach_features(rows, bars=bars, htf_bars=h1, stageb=stageb)
    assert rows[0]["provenance"]["htf_alignment"] == "primary"
    assert rows[0]["features"]["htf_alignment"] in ("aligned", "against")


def test_streak_counts_consecutive_same_side(stageb):
    bars = _bars(500)
    idxs = [300, 310, 320, 330, 340]
    sides = [1, 1, -1, -1, -1]
    rows = _fake_rows(5, idxs, sides)
    attach_features(rows, bars=bars, htf_bars=None, stageb=stageb)
    assert [r["features"]["streak_length"] for r in rows] == [1, 2, 1, 2, 3]


def test_terciles_partition_the_cell(stageb):
    """Three amplitude regimes (calm -> mid -> violent) must populate all
    three terciles under the deterministic integer cuts."""
    bars = (_bars(150, step=0.05) + _bars(150, start=100.0, step=0.5)
            + _bars(150, start=101.0, step=2.5))
    idxs = list(range(60, 440, 20))  # trades span all three regimes
    rows = _fake_rows(len(idxs), idxs, [1] * len(idxs))
    meta = attach_features(rows, bars=bars, htf_bars=None, stageb=stageb)
    buckets = [r["features"]["atr14_tercile"] for r in rows]
    assert all(b in ("T1", "T2", "T3") for b in buckets)
    assert set(buckets) == {"T1", "T2", "T3"}
    # recorded bounds are consistent with the assignments
    q1, q2 = meta["tercile_bounds"]["q1"], meta["tercile_bounds"]["q2"]
    for r in rows:
        a = r["features"]["atr14"]
        expected = "T1" if a <= q1 else ("T2" if a <= q2 else "T3")
        assert r["features"]["atr14_tercile"] == expected
