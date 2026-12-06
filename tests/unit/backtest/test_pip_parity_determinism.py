"""Card 58e49730-a3ed-4adc-9bfd-1261c911f1b2 — parity + determinism.

Step A (69d44a16, merged 6bf2710b) plumbed ``symbol`` to the engine P&L
point.  Step B (21d36232, merged 6cb15a3e) swept the remaining inline
heuristics to the canonical lookup.  This card (C) proves the chain:

1. **Parity (golden values frozen)** — for EURUSD, USDJPY @ 150, XAUUSD
   and BTCUSD, a 20-pip move at 1 standard lot yields the SAME P&L
   through ``MultiStrategyBacktestEngine`` (the engine the revalidation
   harness uses) and the simple engine, and both equal
   ``compute_pip_value`` (``backtest.pip_value``) within tolerance.
2. **JPY cross-rate parity** — the engine's quote-denominated JPY P&L
   converted at the pinned 150 rate matches ``compute_pip_value`` in USD
   (the monetary path's rate table is pinned/deterministic).
3. **Determinism** — the same frozen EURUSD (USD-quoted FX) walk-forward
   fixture re-run yields a byte-identical sha256 digest of the trade
   records (pattern: same-content-twice -> identical sha, as in
   ``tests/unit/quant/test_style_lens_cycle.py``).

Pure-Python and deterministic; no broker calls, no live paths.

Golden values (canonical pip bases, ``utils/pip_value.py`` +
``backtest/pip_value.py`` contract sizes):

=================  ========  ======  ===========  ================  =========
symbol             entry     pip     1 lot       20-pip move       P&L
=================  ========  ======  ===========  ================  =========
EURUSD             1.1000    0.0001  100 000 EUR  0.0020            200.0 USD
USDJPY             150.00    0.01    100 000 USD  0.20              2 0000 JPY
XAUUSD             2000.0    0.1     100 oz       2.0               200.0 USD
BTCUSD             40 000    1.0     1 BTC        20.0              20.0 USD
=================  ========  ======  ===========  ================  =========
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SRC_FOREX_BOT = REPO / "src" / "forex_bot"
if str(SRC_FOREX_BOT) not in sys.path:
    sys.path.insert(0, str(SRC_FOREX_BOT))

from backtest.engine import Bar  # noqa: E402
from backtest.fill_model import SlippageConfig  # noqa: E402
from backtest.pip_value import (  # noqa: E402
    compute_pip_value,
    contract_size_for_symbol,
)
from backtest.simple_engine import SimpleBacktestEngine, SimulatedTrade as SimpleTrade  # noqa: E402
from backtest.types import BacktestConfig  # noqa: E402
from backtest.walk_forward_runner import run_strategy_walk_forward  # noqa: E402
from core.types import ExitReason, SimulatedTrade, TradeDirection  # noqa: E402
from backtest.multi_strategy_engine import MultiStrategyBacktestEngine  # noqa: E402
from utils.pip_value import pip_value_for_symbol  # noqa: E402

# Canonical pip sizes (utils/pip_value.py).
EUR_PIP = 0.0001
JPY_PIP = 0.01
XAU_PIP = 0.1
BTC_PIP = 1.0

MOVE_PIPS = 20.0
USDJPY_RATE = 150.0  # the frozen USDJPY rate this card pins parity at

#: (symbol, entry, pip_size, quote_ccy, expected_pnl_quote_ccy)
PARITY_CASES = [
    ("EURUSD", 1.1000, EUR_PIP, "USD", 200.0),
    ("USDJPY", 150.00, JPY_PIP, "JPY", 20_000.0),
    ("XAUUSD", 2000.0, XAU_PIP, "USD", 200.0),
    ("BTCUSD", 40_000.0, BTC_PIP, "USD", 20.0),
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _NoopStrategy:
    name = "noop_58e49730"

    def evaluate(self, state):  # noqa: ANN001
        return None


def _multi_engine(symbol: str) -> MultiStrategyBacktestEngine:
    config = BacktestConfig()
    config.symbol = symbol
    config.pair = symbol
    config.starting_balance = 100_000.0
    config.spread_pips = 0.0
    config.slippage_pips = 0.0
    config.commission_per_lot = 0.0
    config.swap_per_lot_per_day = 0.0
    return MultiStrategyBacktestEngine(config, [_NoopStrategy()])


def _simple_engine(symbol: str) -> SimpleBacktestEngine:
    config = BacktestConfig()
    config.pair = symbol
    config.symbol = symbol
    config.starting_balance = 100_000.0
    config.spread_pips = 0.0
    config.slippage_pips = 0.0
    config.commission_per_lot = 0.0
    config.swap_per_lot_per_day = 0.0
    config.round_trip_spread = False
    return SimpleBacktestEngine(config)


def _core_trade(symbol: str, entry: float, lot_units: float) -> SimulatedTrade:
    return SimulatedTrade(
        entry_bar_index=0,
        direction=TradeDirection.LONG,
        entry_price=entry,
        stop_loss=entry - 1.0,
        take_profit_1=entry + 1.0,
        take_profit_2=entry + 2.0,
        take_profit_3=entry + 3.0,
        lot_size=lot_units,
        symbol=symbol,
        entry_time=datetime(2024, 1, 2, 12, 0, tzinfo=timezone.utc),
    )


def _simple_trade(entry: float, lot_units: float) -> SimpleTrade:
    at = datetime(2024, 1, 2, 12, 0, tzinfo=timezone.utc)
    return SimpleTrade(
        entry_bar_index=0,
        exit_bar_index=0,
        direction=TradeDirection.LONG,
        entry_price=entry,
        stop_loss=entry - 1.0,
        take_profit_1=entry + 1.0,
        take_profit_2=entry + 2.0,
        take_profit_3=entry + 3.0,
        exit_price=entry,
        lot_size=lot_units,
        risk_amount=100.0,
        pips=0.0,
        profit_loss=0.0,
        outcome=None,
        exit_reason=ExitReason.STOP_LOSS,
        entry_time=at,
        exit_time=at,
        confidence_score=0.9,
        confluence_count=1,
        rationale="card 58e49730 parity probe",
    )


def _exit_time() -> datetime:
    return datetime(2024, 1, 2, 13, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 1. Parity — golden values frozen
# ---------------------------------------------------------------------------


class TestParity:
    @pytest.mark.parametrize(
        ("symbol", "entry", "pip", "quote_ccy", "expected_pnl"),
        PARITY_CASES,
        ids=[c[0] for c in PARITY_CASES],
    )
    def test_multi_engine_pnl_matches_golden(
        self, symbol: str, entry: float, pip: float, quote_ccy: str, expected_pnl: float
    ) -> None:
        engine = _multi_engine(symbol)
        lot_units = contract_size_for_symbol(symbol)  # 1 standard lot in units
        trade = _core_trade(symbol, entry, lot_units)
        engine._close_trade(
            trade, 1, _exit_time(), entry + MOVE_PIPS * pip, ExitReason.TAKE_PROFIT_1
        )
        assert trade.pips == pytest.approx(MOVE_PIPS, rel=1e-12)
        assert trade.profit_loss == pytest.approx(expected_pnl, rel=1e-12)

    @pytest.mark.parametrize(
        ("symbol", "entry", "pip", "quote_ccy", "expected_pnl"),
        PARITY_CASES,
        ids=[c[0] for c in PARITY_CASES],
    )
    def test_simple_engine_pnl_matches_golden(
        self, symbol: str, entry: float, pip: float, quote_ccy: str, expected_pnl: float
    ) -> None:
        engine = _simple_engine(symbol)
        lot_units = contract_size_for_symbol(symbol)
        trade = _simple_trade(entry, lot_units)
        engine._close_trade(
            trade, 1, _exit_time(), entry + MOVE_PIPS * pip, ExitReason.TAKE_PROFIT_1
        )
        assert trade.pips == pytest.approx(MOVE_PIPS, rel=1e-12)
        assert trade.profit_loss == pytest.approx(expected_pnl, rel=1e-12)

    @pytest.mark.parametrize(
        ("symbol", "entry", "pip", "quote_ccy", "expected_pnl"),
        PARITY_CASES,
        ids=[c[0] for c in PARITY_CASES],
    )
    def test_engines_equal_compute_pip_value(
        self, symbol: str, entry: float, pip: float, quote_ccy: str, expected_pnl: float
    ) -> None:
        # The monetary path: 20 pips x pip-value-per-lot, in the QUOTE
        # currency (the engines' P&L is quote-denominated).
        per_pip = compute_pip_value(symbol, quote_ccy, 1.0)
        assert per_pip * MOVE_PIPS == pytest.approx(expected_pnl, rel=1e-12)

        # And the two engines agree with each other bit-for-bit on the
        # golden number.
        multi = _multi_engine(symbol)
        lot_units = contract_size_for_symbol(symbol)
        mt = _core_trade(symbol, entry, lot_units)
        multi._close_trade(
            mt, 1, _exit_time(), entry + MOVE_PIPS * pip, ExitReason.TAKE_PROFIT_1
        )
        simple = _simple_engine(symbol)
        st = _simple_trade(entry, lot_units)
        simple._close_trade(
            st, 1, _exit_time(), entry + MOVE_PIPS * pip, ExitReason.TAKE_PROFIT_1
        )
        assert mt.profit_loss == pytest.approx(st.profit_loss, rel=1e-12)
        assert mt.pips == pytest.approx(st.pips, rel=1e-12)

    def test_usdjpy_cross_rate_parity_to_usd(self) -> None:
        """Engine JPY-quote P&L converted at 150 == compute_pip_value in USD."""
        symbol, entry, pip = "USDJPY", 150.0, JPY_PIP
        engine = _multi_engine(symbol)
        lot_units = contract_size_for_symbol(symbol)
        trade = _core_trade(symbol, entry, lot_units)
        engine._close_trade(
            trade, 1, _exit_time(), entry + MOVE_PIPS * pip, ExitReason.TAKE_PROFIT_1
        )
        jpy_pnl = trade.profit_loss
        assert jpy_pnl == pytest.approx(20_000.0, rel=1e-12)

        usd_via_rate = jpy_pnl / USDJPY_RATE
        usd_monetary = compute_pip_value("USDJPY", "USD", 1.0) * MOVE_PIPS
        # DEFAULT_RATES pins JPY->USD at 0.00667 (~1/149.925); 0.2 % covers it.
        assert usd_via_rate == pytest.approx(usd_monetary, rel=2e-3)

    def test_golden_pip_sizes_are_canonical(self) -> None:
        # The parity cases are only meaningful on the canonical pip bases.
        assert pip_value_for_symbol("EURUSD") == EUR_PIP
        assert pip_value_for_symbol("USDJPY") == JPY_PIP
        assert pip_value_for_symbol("XAUUSD") == XAU_PIP
        assert pip_value_for_symbol("BTCUSD") == BTC_PIP
        assert contract_size_for_symbol("EURUSD") == 100_000.0
        assert contract_size_for_symbol("USDJPY") == 100_000.0
        assert contract_size_for_symbol("XAUUSD") == 100.0
        assert contract_size_for_symbol("BTCUSD") == 1.0


# ---------------------------------------------------------------------------
# 2. Determinism — same frozen fixture, byte-identical digest
# ---------------------------------------------------------------------------


class _AlwaysLongEUR:
    name = "always_long_eurusd_58e49730"

    def evaluate(self, state):  # noqa: ANN001
        from core.types import StrategySignal, TradeDirection

        return StrategySignal(
            direction=TradeDirection.LONG,
            confidence=0.9,
            entry_price=1.1000,
            stop_loss=1.0980,
            take_profit_1=1.1020,
            take_profit_2=1.1025,
            take_profit_3=1.1030,
            rationale="card 58e49730 determinism fixture",
        )


def _eurusd_bars(n: int = 2000) -> list[Bar]:
    start = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
    return [
        Bar(
            time=start + timedelta(hours=i),
            open=1.1000,
            high=1.1020 if i > 0 else 1.1000,
            low=1.0980 if i > 0 else 1.1000,
            close=1.1000,
            volume=1000.0,
        )
        for i in range(n)
    ]


def _run_fixture() -> tuple[str, int]:
    result = run_strategy_walk_forward(
        bars=_eurusd_bars(),
        strategy_factory=_AlwaysLongEUR,
        pair="EURUSD",
        n_windows=3,
        initial_balance=10_000.0,
        spread_pips=0.0,
        commission_per_lot=0.0,
    )
    records = getattr(result, "_trade_records", None)
    assert records, "determinism fixture must produce trade records"
    payload = json.dumps(records, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest(), len(records)


class TestDeterminism:
    def test_frozen_fixture_re_runs_byte_identical(self) -> None:
        digest_a, count_a = _run_fixture()
        digest_b, count_b = _run_fixture()
        assert count_a == count_b > 0
        assert digest_a == digest_b, (
            "same frozen EURUSD walk-forward fixture must re-run byte-identical "
            f"(sha256 {digest_a} != {digest_b})"
        )

    def test_fixture_digest_is_meaningful(self) -> None:
        digest, count = _run_fixture()
        assert count > 0
        assert digest != hashlib.sha256(b"").hexdigest()
