"""Live-fallback risk-bound proof for ``ForwardTestEngine._calculate_live_volume``.

Rin review MATERIAL-1 (card 06cfc9e4, PR #15 rework): the fallback sizing
branch (broker symbol lookup fails) must never risk more than
``balance * risk_per_trade_pct`` (modulo the min-lot clamp) and never more
than ``max_lot_size`` lots. These tests force each demo-roster symbol down
all three fallback modes (resolve exception / unresolved id / missing
symbol entry) and assert the bound, plus one lookup-success case proving
broker metadata still wins when available.

Pure-Python stubs; no broker calls.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adapters.ctrader.forward_test_engine import CTraderTradeSignal, ForwardTestEngine
from adapters.ctrader.models import SymbolInfo, TradeDirection, get_symbol_info
from adapters.ctrader.order_manager import PositionSizeConfig

BALANCE = 10_000.0
RISK_PCT = 0.005
RISK_AMOUNT = BALANCE * RISK_PCT  # 50.0
TOL = 1e-9

# Demo roster: (symbol, entry, stop) -> 20-pip SL under canonical metadata
# for every symbol.
_ROSTER = {
    "EURUSD": (1.0850, 1.0830),
    "GBPUSD": (1.2700, 1.2680),
    "USDJPY": (150.00, 149.80),
    "XAUUSD": (2000.0, 1998.0),
}


class _RaisingFeed:
    """resolve_symbol_id raises — the exception fallback branch."""

    symbols: dict = {}

    def resolve_symbol_id(self, symbol: str) -> int:
        raise RuntimeError("feed down")


class _UnresolvedFeed:
    """resolve_symbol_id returns None — unknown-symbol fallback branch."""

    symbols: dict = {}

    def resolve_symbol_id(self, symbol: str):
        return None


class _MissingEntryFeed:
    """Resolves to an id the symbol map does not contain."""

    symbols: dict = {}

    def resolve_symbol_id(self, symbol: str):
        return 4242


class _ResolvedFeed:
    """Broker metadata available (lookup-success path)."""

    def __init__(self, sym_id: int, info: SymbolInfo) -> None:
        self._sym_id = sym_id
        self.symbols = {sym_id: info}

    def resolve_symbol_id(self, symbol: str) -> int:
        return self._sym_id


def _make_engine(feed) -> ForwardTestEngine:
    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._paper_trader = None
    engine._position_config = PositionSizeConfig()
    engine._market_feed = feed
    engine._config = SimpleNamespace(starting_balance=BALANCE)
    return engine


def _make_signal(symbol: str) -> CTraderTradeSignal:
    entry, stop = _ROSTER[symbol]
    return CTraderTradeSignal(
        symbol=symbol,
        direction=TradeDirection.LONG,
        entry_price=entry,
        stop_loss=stop,
        take_profit_1=entry + 3 * (entry - stop),
        take_profit_2=entry + 5 * (entry - stop),
        take_profit_3=entry + 8 * (entry - stop),
        volume=0.0,
        confidence=0.9,
        rationale="test",
    )


def _fallback_modes():
    return {
        "resolve_exception": _RaisingFeed(),
        "unresolved_id": _UnresolvedFeed(),
        "missing_symbol_entry": _MissingEntryFeed(),
    }


@pytest.mark.parametrize("symbol", sorted(_ROSTER))
@pytest.mark.parametrize("mode", sorted(_fallback_modes()))
def test_fallback_risk_bound(symbol: str, mode: str) -> None:
    """Forced down the fallback branch, sizing stays inside the risk budget."""
    engine = _make_engine(_fallback_modes()[mode])
    cfg = engine._position_config
    lots = engine._calculate_live_volume(_make_signal(symbol))

    assert lots > 0.0
    assert lots <= cfg.max_lot_size

    # Recompute the bound with the pip value the engine's resolver actually
    # used (card f460505e Rin F1: bound from the resolver, not from metadata
    # the fallback may not have taken).
    from utils.pip_value import resolve_pip_value_per_lot  # noqa: E402

    info = get_symbol_info(symbol)
    sl_pips = abs(_ROSTER[symbol][0] - _ROSTER[symbol][1]) / info.pip_size
    _pv = resolve_pip_value_per_lot(
        symbol,
        venue_value=None,
        venue_lot_size=None,
        price=_ROSTER[symbol][0],
        computed_static=info.pip_value_per_lot,
    )
    dollar_per_pip = _pv.pip_value_per_lot
    risk_spent = lots * sl_pips * dollar_per_pip

    if lots >= cfg.max_lot_size - TOL:
        # Clamp bound: the unclamped formula wanted >= max lots, i.e. the
        # naive risk exceeded budget and the hard ceiling is what saved us.
        assert lots == pytest.approx(cfg.max_lot_size)
    else:
        assert risk_spent <= RISK_AMOUNT * (1.0 + TOL)


def test_fallback_clamp_binds_to_exact_max() -> None:
    """A tiny SL makes the naive size huge; the result must be exactly max_lot_size."""
    engine = _make_engine(_RaisingFeed())
    cfg = engine._position_config
    entry, _ = _ROSTER["EURUSD"]
    sig = _make_signal("EURUSD")
    sig.stop_loss = entry - 2e-5  # 0.2 pips -> naive lots ≈ 25
    lots = engine._calculate_live_volume(sig)
    assert lots == pytest.approx(cfg.max_lot_size)


@pytest.mark.parametrize("symbol", sorted(_ROSTER))
def test_lookup_success_path_uses_broker_metadata(symbol: str) -> None:
    """When the broker symbol resolves, its metadata overrides the fallback."""
    broker_info = SymbolInfo(pip_size=0.05, pip_value_per_lot=20.0)
    engine = _make_engine(_ResolvedFeed(31, broker_info))
    cfg = engine._position_config
    lots = engine._calculate_live_volume(_make_signal(symbol))

    assert lots > 0.0
    assert lots <= cfg.max_lot_size

    info = get_symbol_info(symbol)
    sl_broker_pips = abs(_ROSTER[symbol][0] - _ROSTER[symbol][1]) / broker_info.pip_size
    expected = RISK_AMOUNT / (sl_broker_pips * broker_info.pip_value_per_lot)
    if expected < cfg.max_lot_size:
        assert lots == pytest.approx(max(cfg.min_lot_size, expected))
        risk_spent = lots * sl_broker_pips * broker_info.pip_value_per_lot
        assert risk_spent <= RISK_AMOUNT * (1.0 + TOL)
    else:
        assert lots == pytest.approx(cfg.max_lot_size)


# ── Card f460505e: USDJPY pip value must track the live rate ──────────────
# The frozen 6.5 constant is now only a last-resort fallback; the sizing
# path resolves venue-derived pip value (1000 / rate per lot).


@pytest.mark.parametrize("rate", [110.0, 150.0, 159.5])
def test_usdjpy_rate_derived_sizing_tracks_live_rate(rate: float) -> None:
    """10-pip SL at a 10k balance risks 50 within 0.5% at every rate."""
    feed = _RaisingFeed()  # force the fallback branch (no broker metadata)
    engine = _make_engine(feed)
    engine._position_config = PositionSizeConfig(max_lot_size=100.0)
    sig = _make_signal("USDJPY")
    sig.entry_price = rate
    sig.stop_loss = rate - 0.10  # 10 pips at pip_size 0.01
    lots = engine._calculate_live_volume(sig)

    # venue-derived pip value = 100000 * 0.01 / rate = 1000 / rate
    pip_value = 1000.0 / rate
    expected_lots = RISK_AMOUNT / (10.0 * pip_value)
    assert lots == pytest.approx(expected_lots, rel=0.005)

    risk = lots * 10.0 * pip_value
    assert risk == pytest.approx(RISK_AMOUNT, rel=0.005)


def test_usdjpy_sizing_no_longer_uses_frozen_constant() -> None:
    """At 159.5 the frozen 6.5 constant would under-size; rate-derived wins."""
    engine = _make_engine(_RaisingFeed())
    engine._position_config = PositionSizeConfig(max_lot_size=100.0)
    sig = _make_signal("USDJPY")
    sig.entry_price = 159.5
    sig.stop_loss = 159.40
    lots = engine._calculate_live_volume(sig)
    frozen_constant_lots = RISK_AMOUNT / (10.0 * 6.5)  # 0.769... the old bug
    assert lots != pytest.approx(frozen_constant_lots, rel=0.005)
    assert lots == pytest.approx(RISK_AMOUNT / (10.0 * (1000.0 / 159.5)), rel=0.005)


def test_usdjpy_missing_symbol_entry_still_rate_derived() -> None:
    """Broker resolves the id but the symbol map lacks the entry."""
    engine = _make_engine(_MissingEntryFeed())
    engine._position_config = PositionSizeConfig(max_lot_size=100.0)
    sig = _make_signal("USDJPY")
    sig.entry_price = 150.0
    sig.stop_loss = 149.90
    lots = engine._calculate_live_volume(sig)
    assert lots == pytest.approx(RISK_AMOUNT / (10.0 * (1000.0 / 150.0)), rel=0.005)


def test_xauusd_fallback_never_fabricates_fx_lot() -> None:
    """Rin F1 regression: no venue lot -> metals fall to computed_static
    ($10/pip/lot), never the FX 100k fabrication (old bug: 10000/lot ->
    min-lot clamp, 25x undersized)."""
    engine = _make_engine(_RaisingFeed())
    engine._position_config = PositionSizeConfig(max_lot_size=100.0)
    lots = engine._calculate_live_volume(_make_signal("XAUUSD"))
    # XAUUSD roster SL = 2.0 price = 20 pips at pip_size 0.1; $10/pip/lot.
    assert lots == pytest.approx(RISK_AMOUNT / (20.0 * 10.0), rel=0.005)
    risk = lots * 20.0 * 10.0
    assert risk == pytest.approx(RISK_AMOUNT, rel=0.005)
