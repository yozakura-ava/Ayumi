"""Shared fixtures for cabal_gate slice S1 tests.

Fixture *ledgers* are built explicitly and numerically so GATE-1's "exact
evidence numbers" acceptance check can assert against hand-computed values
rather than against the implementation's own output.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from cabal_gate.types import (
    BarVersion,
    EvidenceWindow,
    SignalRef,
    SignalStats,
    TemporalContract,
    Trade,
)

UTC = timezone.utc
NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)

SIGNAL = SignalRef(token="BTC/USDT", strategy="cabal_breakout", direction="long")  # noqa: S106
OTHER_SIGNAL = SignalRef(token="ETH/USDT", strategy="cabal_breakout", direction="short")  # noqa: S106


@pytest.fixture
def now() -> datetime:
    return NOW


@pytest.fixture
def signal() -> SignalRef:
    return SIGNAL


@pytest.fixture
def derived_window() -> EvidenceWindow:
    """Window W — the bar is derived here. Evaluation must happen on W+1."""
    return EvidenceWindow(
        label="W-derivation",
        start=datetime(2026, 9, 1, tzinfo=UTC),
        end=datetime(2026, 10, 1, tzinfo=UTC),
    )


@pytest.fixture
def holdout_window() -> EvidenceWindow:
    """Window W+1 — disjoint from the derivation window."""
    return EvidenceWindow(
        label="W+1-holdout",
        start=datetime(2026, 10, 1, tzinfo=UTC),
        end=datetime(2026, 11, 1, tzinfo=UTC),
    )


@pytest.fixture
def overlapping_window() -> EvidenceWindow:
    """Deliberately overlaps the derivation window (hostile holdout fixture)."""
    return EvidenceWindow(
        label="W-in-sample",
        start=datetime(2026, 9, 15, tzinfo=UTC),
        end=datetime(2026, 10, 15, tzinfo=UTC),
    )


def make_trade(
    *,
    is_win: bool,
    net_pnl: float,
    day: int = 1,
    confidence: float = 0.80,
    sig: SignalRef = None,  # type: ignore[assignment]
    window_start: datetime = None,  # type: ignore[assignment]
) -> Trade:
    """One closed trade, placed inside a window that starts 2026-10-01."""
    signal = sig or SIGNAL
    base = window_start or datetime(2026, 10, 1, tzinfo=UTC)
    return Trade(
        signal=signal,
        closed_at=base + timedelta(days=day, hours=12),
        is_win=is_win,
        net_pnl=net_pnl,
        confidence=confidence,
    )


#: A 10-trade ledger with a hand-computable result:
#:   wins at confidence >= threshold(0.70):  7 of 10 -> raw win rate 0.70
#:   fp baseline 0.10 -> adjusted win rate = 0.70 - 0.10 = 0.60
#:   equity series -> max drawdown computed in the test from these numbers.
#:   PnL: +100 -40 +120 +90 -60 +110 +95 -50 +105 +80
#:   running peaks: 100 100 180 270 270 320 415 415 470 550
#:   worst peak-to-trough = 270 -> 210 = 60, against a max peak of 550.
LEDGER_TRADES = [
    make_trade(is_win=True, net_pnl=100.0, day=1),
    make_trade(is_win=False, net_pnl=-40.0, day=2),
    make_trade(is_win=True, net_pnl=120.0, day=3),
    make_trade(is_win=True, net_pnl=90.0, day=4),
    make_trade(is_win=False, net_pnl=-60.0, day=5),
    make_trade(is_win=True, net_pnl=110.0, day=6),
    make_trade(is_win=True, net_pnl=95.0, day=7),
    make_trade(is_win=False, net_pnl=-50.0, day=8),
    make_trade(is_win=True, net_pnl=105.0, day=9),
    make_trade(is_win=True, net_pnl=80.0, day=10),
]


@pytest.fixture
def ledger_trades() -> list[Trade]:
    return list(LEDGER_TRADES)


@pytest.fixture
def good_stats() -> SignalStats:
    """A healthy, live stats block."""
    return SignalStats(
        signal=SIGNAL,
        fp_baseline=0.10,
        confidence_threshold=0.70,
        calibrated_win_rate=0.50,
        max_drawdown=0.10,
        heartbeat_age_seconds=45.0,
        heartbeat_source_present=True,
    )


@pytest.fixture
def bound_temporal() -> TemporalContract:
    """A fully bound contract — Owner's items named, grandfathering ratified.

    Values here are test fixtures standing in for Owner's decisions, not
    production defaults. The library default leaves them unbound (fail-closed).
    """
    return TemporalContract(
        evidence_window_max_age_seconds=60 * 60 * 24 * 45,
        demo_evidence_max_age_seconds=60 * 60 * 24 * 30,
        sign_off_ttl_seconds=60 * 60 * 24 * 7,
        bar_expiry_seconds=60 * 60 * 24 * 90,
        heartbeat_bound_seconds=300,
        demo_floor_min_fills=10,
        demo_floor_min_duration_seconds=60 * 60 * 24 * 14,
        demo_floor_max_slippage=0.005,
        grandfathering_ratified=True,
    )


@pytest.fixture
def unbound_temporal() -> TemporalContract:
    """Owner's items still open — the real default posture."""
    return TemporalContract()


def make_bar(
    *,
    version: str = "bar-1.0.0",
    min_trade_count: int = 10,
    min_win_rate: float = 0.45,
    max_drawdown: float = 0.25,
    derived_window: EvidenceWindow = None,  # type: ignore[assignment]
    temporal: TemporalContract = None,  # type: ignore[assignment]
    best_of_n_power: float = 1.0,
    created_at: datetime = None,  # type: ignore[assignment]
    **overrides: object,
) -> BarVersion:
    return BarVersion(
        version=version,
        min_trade_count=min_trade_count,
        min_win_rate=min_win_rate,
        max_drawdown=max_drawdown,
        derived_from="paper-ledger-2026-09",
        derived_window=derived_window
        or EvidenceWindow(
            label="W-derivation",
            start=datetime(2026, 9, 1, tzinfo=UTC),
            end=datetime(2026, 10, 1, tzinfo=UTC),
        ),
        created_at=created_at or datetime(2026, 10, 1, tzinfo=UTC),
        temporal=temporal or TemporalContract(),
        best_of_n_power=best_of_n_power,
        **overrides,  # type: ignore[arg-type]
    )


__all__ = [
    "LEDGER_TRADES",
    "NOW",
    "OTHER_SIGNAL",
    "SIGNAL",
    "UTC",
    "make_bar",
    "make_trade",
]
