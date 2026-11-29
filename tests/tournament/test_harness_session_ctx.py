"""Card 73cd78cd — harness passes session-aware MarketState to strategies.

Before this card's fix, tournament/harness._extract_signals_from_strategy
built MarketState(bars=bars_window) without current_session, so
MarketState.current_session stayed SessionType.OUTSIDE and every
session-gated strategy family (killzone / confluence killzone_flag)
returned None for every bar — harness signal counts were 0 across the
board (Rin re-review of card 4864096b).

The fix derives the session from the current bar's timestamp using the
live-engine session mapping (backtest.types.determine_session, same
hour buckets as engine.base.determine_session used by the live engine
at engine/engine.py:88,150 — engine behaviour unchanged).

These tests assert the harness path produces NON-ZERO signals for
killzone families, and — as the discriminating control — that the
identical price series laid out on OUTSIDE-session timestamps produces
zero signals, which is exactly the behaviour the fix is responsible
for.
"""

from __future__ import annotations

import datetime as dt

import pandas as pd

from forex_bot.factory.templates.strategies_confluence import (
    KillzoneAdxConfluenceStrategy,
)
from forex_bot.factory.templates.strategies_v2 import V2Config
from tournament.harness import _extract_signals_from_strategy

TZ = dt.timezone.utc
_BASE_DAY = 3  # 2026-11-03 (a Tuesday; DST-aware killzone hours = winter set)


def _bar(open_, close, time):
    return {
        "open": open_,
        "high": max(open_, close) + 0.18,
        "low": min(open_, close) - 0.14,
        "close": close,
        "time_utc": time,
        "spread_pips": 2.5,
        "volume": 100,
    }


def _trend_df(place_bar):
    """~44 H1 XAUUSD bars: flat churn then a strong uptrend.

    place_bar(t0, i) decides which wall-clock timestamp each bar
    carries; the identical price series is reused for the killzone and
    OUTSIDE-session control variants.
    """
    rows = []
    t0 = dt.datetime(2026, 11, _BASE_DAY, 0, 0, tzinfo=TZ)
    price = 2400.0
    for i in range(20):  # churn — ADX-neutral base
        step = 0.12 if i % 2 == 0 else -0.10
        rows.append(_bar(price, price + step, place_bar(t0, i)))
        price += step
    for i in range(20, 44):  # strong trend: ADX >= 22, 8-bar breaks
        step = 0.35
        rows.append(_bar(price, price + step, place_bar(t0, i)))
        price += step
    return pd.DataFrame(rows)


def _kz_hours(t0, i):
    """Every bar lands on a killzone hour (NY_AM 13-15 / NY_PM 16-19 UTC
    under the winter DST-aware set, mirrored by determine_session)."""
    return t0 + dt.timedelta(days=i // 24, hours=13 + (i % 24))


def _outside_hours(t0, i):
    """Every bar lands on an OUTSIDE-session hour (20-23 UTC)."""
    return t0 + dt.timedelta(days=i // 4, hours=20 + (i % 4))


class _KzAdxProbe(KillzoneAdxConfluenceStrategy):
    """Config-defaulted probe wrapper — harness constructs strategies with
    no args; the factory family requires an explicit V2Config."""

    def __init__(self):
        super().__init__(config=V2Config())


_PROBE_TARGET = (
    "tests.tournament.test_harness_session_ctx:_KzAdxProbe"
)


def test_harness_killzone_confluence_family_produces_signals(monkeypatch):
    """Session-gated confluence family fires through the harness when
    bars sit in killzone hours — zero before the current_session fix."""
    import tournament.harness as harness

    # Test-only registry injection: factory-grid strategies are not in
    # the shipped STRATEGY_CLASS_MAP; the probe id never ships.
    monkeypatch.setitem(harness.STRATEGY_CLASS_MAP, "kz_adx_confluence_probe", _PROBE_TARGET)

    df = _trend_df(_kz_hours)
    signals = _extract_signals_from_strategy("kz_adx_confluence_probe", df)
    assert len(signals) > 0, (
        "killzone confluence family produced zero signals through the "
        "harness — MarketState.current_session is not being populated"
    )


def test_harness_same_prices_outside_session_produce_zero(monkeypatch):
    """Control: the identical price series on OUTSIDE-session hours must
    stay at zero — proves the non-zero result above comes from the
    session context, not from the price shape alone."""
    import tournament.harness as harness

    monkeypatch.setitem(harness.STRATEGY_CLASS_MAP, "kz_adx_confluence_probe", _PROBE_TARGET)

    df = _trend_df(_outside_hours)
    signals = _extract_signals_from_strategy("kz_adx_confluence_probe", df)
    assert len(signals) == 0


def test_harness_killzone_momentum_registered_family_produces_signals():
    """Registered killzone family (killzone_momentum) fires end-to-end
    through the real harness bar loop on engineered London-killzone bars."""

    def bar(open_, high, low, close, time):
        return {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "time_utc": time,
            "spread_pips": 2.5,
            "volume": 100,
        }

    def ts(day, hour):
        return dt.datetime(2026, 11, day, hour, 0, tzinfo=TZ)

    rows = []
    # Nov 3: quiet drift (EMA warm-up)
    p = 2398.0
    for h in range(24):
        p += 0.03
        rows.append(bar(p - 0.04, p + 0.10, p - 0.08, p + 0.02, ts(3, h)))
    # Nov 4: Asian range 2400.0-2401.2 (15 pips >= min_session_range_pips)
    for i, c in enumerate([2400.0, 2400.6, 2401.2, 2400.3, 2400.8, 2401.1, 2400.2]):
        rows.append(bar(c - 0.1, c + 0.15, c - 0.15, c, ts(4, i)))
    p = 2401.0
    for h in range(7, 24):
        p += 0.05
        rows.append(bar(p - 0.05, p + 0.18, p - 0.10, p + 0.03, ts(4, h)))
    # Nov 5: Asian drift, then London kz (08-10 winter): breakout + retest
    for h in range(0, 7):
        p += 0.03
        rows.append(bar(p - 0.04, p + 0.12, p - 0.08, p + 0.02, ts(5, h)))
    bo_open, bo_close = p + 0.04, p + 0.45
    rows.append(bar(bo_open, bo_close + 0.35, bo_open - 0.10, bo_close, ts(5, 8)))
    rt = 2401.35 + 0.5 * 0.281  # prior Asian high + half ATR — retest window
    rows.append(bar(rt, rt + 0.26, rt - 0.14, rt + 0.15, ts(5, 9)))

    signals = _extract_signals_from_strategy("killzone_momentum", pd.DataFrame(rows))
    assert len(signals) > 0, (
        "registered killzone_momentum family produced zero signals through "
        "the harness on London-killzone bars"
    )
