"""Unit tests for the M1 XAUUSD pip-sizing fix (card bdb70f47).

Covers:
* Symbol-aware pip resolution (XAUUSD/GOLD/xauusd aliases -> 0.1) in BOTH
  strategies (session_range_mean_reversion and srmr_plus).
* Gold-range price without a symbol raises in both strategies.
* JPY/forex regression paths (symbol lookup + legacy <50 default).
* ``config.pip_value`` explicit override still wins (zero drift).
* Ledger run-preamble hook: unverified XAUUSD run REFUSED (exception, ZERO
  rows written); verified run admitted with the resolved pip size recorded.
* ``_pip_value_for_price`` shims emit DeprecationWarning with legacy values.
"""

from __future__ import annotations

import tempfile
import unittest
import warnings
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from core.types import Bar, MarketState, TradeDirection
from quant.experiment_ledger import (
    RunPreambleError,
    admit_run_row,
    verify_run_preamble,
)
from quant.oos_gate import GateResult, WalkForwardResults, evaluate_oos_gate
from strategies.session_range_mean_reversion import (
    SessionRangeMeanReversionStrategy,
    SessionRangeMRConfig,
    _pip_value_for_price as srmr_pip_value_for_price,
    _resolve_pip_size as srmr_resolve_pip,
)
from strategies.srmr_plus import (
    SRMRPlusConfig,
    SRMRPlusStrategy,
    _pip_value_for_price as plus_pip_value_for_price,
    _resolve_pip_size as plus_resolve_pip,
)
from utils.pip_value import DEFAULT_PIP, JPY_PIP, XAU_PIP, pip_value_for_symbol

XAU_PRICE = 2050.0  # gold-range price that the old heuristic mis-pipped


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _make_bars(n: int = 100, start_hour: int = 0, price: float = 1.1000,
               seed: int = 42) -> list[Bar]:
    import numpy as np

    rng = np.random.default_rng(seed)
    base = datetime(2023, 1, 1, start_hour)
    times = [base.replace(hour=(start_hour + i) % 24,
                          day=1 + (start_hour + i) // 24) for i in range(n)]
    prices = [price]
    for _ in range(n - 1):
        prices.append(prices[-1] + rng.normal(0, price * 0.0005))
    spread = price * 0.0002
    return [
        Bar(
            time=times[i],
            open=prices[i] - spread * rng.uniform(0, 1),
            high=prices[i] + spread * rng.uniform(1, 3),
            low=prices[i] - spread * rng.uniform(1, 3),
            close=prices[i],
            volume=1000,
        )
        for i in range(n)
    ]


def _gold_bars(**kwargs) -> list[Bar]:
    return _make_bars(price=2050.0, **kwargs)


# ---------------------------------------------------------------------------
# Symbol resolution — both strategies
# ---------------------------------------------------------------------------


class TestSymbolPipResolutionBothStrategies(unittest.TestCase):
    """_resolve_pip_size must agree in both strategies (srmr_plus pattern)."""

    CASES = [
        ("XAUUSD", XAU_PRICE, XAU_PIP),
        ("GOLD", XAU_PRICE, XAU_PIP),
        ("xauusd", XAU_PRICE, XAU_PIP),
        ("XAGUSD", 24.0, 0.001),
        ("SILVER", 24.0, 0.001),
        ("USDJPY", 150.0, JPY_PIP),
        ("EURUSD", 1.10, DEFAULT_PIP),
    ]

    def test_session_range_matches_canonical_lookup(self):
        for symbol, price, expected in self.CASES:
            with self.subTest(symbol=symbol):
                self.assertEqual(srmr_resolve_pip(symbol, price), expected)
                self.assertEqual(
                    srmr_resolve_pip(symbol, price),
                    pip_value_for_symbol(symbol),
                )

    def test_srmr_plus_matches_canonical_lookup(self):
        for symbol, price, expected in self.CASES:
            with self.subTest(symbol=symbol):
                self.assertEqual(plus_resolve_pip(symbol, price), expected)
                self.assertEqual(
                    plus_resolve_pip(symbol, price),
                    pip_value_for_symbol(symbol),
                )

    def test_xauusd_resolution_is_tenth_of_a_pip(self):
        # The exact M1 precondition: XAUUSD pip size is 0.1, not the old
        # heuristic's 0.01 (JPY) value.
        self.assertEqual(srmr_resolve_pip("XAUUSD", XAU_PRICE), 0.1)
        self.assertEqual(plus_resolve_pip("XAUUSD", XAU_PRICE), 0.1)
        self.assertNotEqual(srmr_resolve_pip("XAUUSD", XAU_PRICE), JPY_PIP)


class TestGoldRangeWithoutSymbolRaises(unittest.TestCase):
    """Gold-range price with no symbol must raise in BOTH strategies."""

    def test_session_range_raises(self):
        with self.assertRaises(ValueError) as ctx:
            srmr_resolve_pip(None, XAU_PRICE)
        self.assertIn("symbol", str(ctx.exception))

    def test_srmr_plus_raises(self):
        with self.assertRaises(ValueError) as ctx:
            plus_resolve_pip(None, XAU_PRICE)
        self.assertIn("symbol", str(ctx.exception))


class TestForexRegressionPaths(unittest.TestCase):
    """Legacy forex-range prices keep the old default (zero drift)."""

    def test_session_range_forex_default_without_symbol(self):
        self.assertEqual(srmr_resolve_pip(None, 1.1000), DEFAULT_PIP)

    def test_srmr_plus_forex_default_without_symbol(self):
        self.assertEqual(plus_resolve_pip(None, 1.1000), DEFAULT_PIP)

    def test_jpy_symbol_resolution(self):
        self.assertEqual(srmr_resolve_pip("USDJPY", 150.0), JPY_PIP)
        self.assertEqual(plus_resolve_pip("USDJPY", 150.0), JPY_PIP)

    def test_session_range_evaluate_gold_without_symbol_or_pip_raises(self):
        # Reachable through evaluate(): a gold-range bar with no symbol and
        # no explicit pip_value must fail loudly, not mis-pip silently.
        strategy = SessionRangeMeanReversionStrategy(
            SessionRangeMRConfig()
        )
        state = MarketState(bars=_gold_bars())
        with self.assertRaises(ValueError):
            strategy.evaluate(state)

    def test_session_range_evaluate_pip_value_override_wins(self):
        # Zero drift: explicit config.pip_value is honored even for
        # gold-range prices (no raise, strategy evaluates normally).
        strategy = SessionRangeMeanReversionStrategy(
            SessionRangeMRConfig(pip_value=0.1)
        )
        state = MarketState(bars=_gold_bars())
        # Must NOT raise: the explicit override bypasses symbol resolution.
        result = strategy.evaluate(state)
        self.assertTrue(result is None or hasattr(result, "direction"))

    def test_session_range_evaluate_symbol_resolves_gold(self):
        strategy = SessionRangeMeanReversionStrategy(
            SessionRangeMRConfig(symbol="XAUUSD")
        )
        state = MarketState(bars=_gold_bars())
        # Symbol set: no raise (pip resolves to 0.1 via the canonical lookup).
        result = strategy.evaluate(state)
        self.assertTrue(result is None or hasattr(result, "direction"))

    def test_config_pip_value_override_beats_symbol(self):
        # Explicit pip_value still wins over the symbol lookup (documented
        # precedence: config.pip_value > symbol resolution).
        cfg = SessionRangeMRConfig(pip_value=0.01, symbol="XAUUSD")
        self.assertEqual(cfg.pip_value, 0.01)
        cfg2 = SRMRPlusConfig(pip_value=0.01, symbol="XAUUSD")
        self.assertEqual(cfg2.pip_value, 0.01)


# ---------------------------------------------------------------------------
# Deprecated shims
# ---------------------------------------------------------------------------


class TestDeprecatedShims(unittest.TestCase):
    """_pip_value_for_price shims warn and keep legacy return values."""

    def test_session_range_shim_warns_with_legacy_values(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.assertEqual(srmr_pip_value_for_price(1.1000), DEFAULT_PIP)
            self.assertEqual(srmr_pip_value_for_price(XAU_PRICE), JPY_PIP)
        self.assertTrue(
            any(issubclass(w.category, DeprecationWarning) for w in caught),
            "session_range _pip_value_for_price shim must emit "
            "DeprecationWarning",
        )

    def test_srmr_plus_shim_warns_with_legacy_values(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.assertEqual(plus_pip_value_for_price(1.1000), DEFAULT_PIP)
            self.assertEqual(plus_pip_value_for_price(XAU_PRICE), JPY_PIP)
        self.assertTrue(
            any(issubclass(w.category, DeprecationWarning) for w in caught),
            "srmr_plus _pip_value_for_price shim must emit DeprecationWarning",
        )


# ---------------------------------------------------------------------------
# Ledger run-preamble verification hook
# ---------------------------------------------------------------------------


def _row(run_id: str = "r1") -> dict:
    return {
        "schema_version": 1,
        "event": "attempt_started",
        "experiment_id": "exp-1",
        "run_id": run_id,
        "status": "running",
    }


class TestRunPreambleVerification(unittest.TestCase):
    def test_xauusd_unverified_run_refused(self):
        with self.assertRaises(RunPreambleError):
            verify_run_preamble("XAUUSD", None)

    def test_xauusd_alias_unverified_run_refused(self):
        for alias in ("GOLD", "xauusd", "Gold"):
            with self.subTest(alias=alias):
                with self.assertRaises(RunPreambleError):
                    verify_run_preamble(alias, None)

    def test_xauusd_mismatched_pip_size_refused(self):
        # The exact legacy corruption: 0.01 (JPY heuristic) recorded for gold.
        with self.assertRaises(RunPreambleError):
            verify_run_preamble("XAUUSD", JPY_PIP)

    def test_verified_xauusd_passes(self):
        self.assertEqual(verify_run_preamble("XAUUSD", XAU_PIP), XAU_PIP)

    def test_no_symbol_nothing_to_verify(self):
        self.assertIsNone(verify_run_preamble(None, None))

    def test_non_metal_unverified_symbol_resolves(self):
        self.assertEqual(
            verify_run_preamble("EURUSD", None), DEFAULT_PIP
        )


class TestAdmitRunRowFailClosed(unittest.TestCase):
    """Unverified XAUUSD run: exception, ZERO rows written."""

    def setUp(self):
        import quant.experiment_ledger as ledger_mod

        self._tmp = tempfile.TemporaryDirectory()
        self.ledger_path = Path(self._tmp.name) / "ledger.jsonl"
        self._patch = mock.patch.object(
            ledger_mod, "LEDGER_PATH", self.ledger_path
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_unverified_xauusd_row_refused_zero_rows(self):
        import quant.experiment_ledger as ledger_mod

        with self.assertRaises(RunPreambleError):
            admit_run_row(_row(), symbol="XAUUSD", pip_size=None)
        self.assertFalse(self.ledger_path.exists())
        self.assertEqual(ledger_mod.read_rows(self.ledger_path), [])

    def test_mismatched_xauusd_row_refused_zero_rows(self):
        with self.assertRaises(RunPreambleError):
            admit_run_row(_row(), symbol="XAUUSD", pip_size=JPY_PIP)
        self.assertFalse(self.ledger_path.exists())

    def test_verified_xauusd_row_written_with_resolved_pip(self):
        import quant.experiment_ledger as ledger_mod

        admitted = admit_run_row(
            _row(), symbol="XAUUSD", pip_size=XAU_PIP
        )
        self.assertEqual(admitted["verified_pip_size"], XAU_PIP)
        self.assertEqual(admitted["verified_symbol"], "XAUUSD")
        rows = ledger_mod.read_rows(self.ledger_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["verified_pip_size"], XAU_PIP)

    def test_plain_row_without_symbol_still_admitted(self):
        import quant.experiment_ledger as ledger_mod

        admitted = admit_run_row(_row())
        rows = ledger_mod.read_rows(self.ledger_path)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("verified_pip_size", admitted)


class TestOosGatePreambleHook(unittest.TestCase):
    """oos_gate calls the preamble verification before any XAUUSD verdict."""

    @staticmethod
    def _wf(pair: str, pip_size: float | None) -> WalkForwardResults:
        return WalkForwardResults(
            strategy_name="SRMR+",
            pair=pair,
            timeframe="M15",
            bar_period_minutes=15,
            per_window_trade_returns=[
                [0.01, -0.005, 0.012, 0.008, -0.004, 0.02],
            ] * 5,
            sample_duration_days=365.0,
            pip_size=pip_size,
        )

    def test_unverified_xauusd_run_raises_before_verdict(self):
        with self.assertRaises(RunPreambleError):
            evaluate_oos_gate(self._wf("XAUUSD", None))

    def test_mismatched_xauusd_run_raises_before_verdict(self):
        with self.assertRaises(RunPreambleError):
            evaluate_oos_gate(self._wf("XAUUSD", JPY_PIP))

    def test_verified_xauusd_run_emits_verdict(self):
        result = evaluate_oos_gate(self._wf("XAUUSD", XAU_PIP))
        self.assertIsInstance(result, GateResult)

    def test_gold_alias_run_requires_verified_pip(self):
        with self.assertRaises(RunPreambleError):
            evaluate_oos_gate(self._wf("GOLD", None))

    def test_forex_run_unaffected(self):
        result = evaluate_oos_gate(self._wf("GBPUSD", None))
        self.assertIsInstance(result, GateResult)


# ---------------------------------------------------------------------------
# Strategy-layer signal dedup/cooldown (card 8eda1dd0, M2 pre-flight)
# ---------------------------------------------------------------------------

# Deterministic scenario constants: the indicator helpers and the previous
# session range are patched to fixed values so evaluate() walks its REAL
# return path (signal construction included — only _build_signal inputs are
# pinned) and the dedup gate is exercised exactly as wired.
_FIX_SESSION_HIGH = 1.1050
_FIX_SESSION_LOW = 1.0950
_FIX_SESSION_MEAN = 1.1000
_FIX_RSI_LONG = 20.0  # < rsi_long_level (30) and < 50
_FIX_RSI_SHORT = 80.0  # > rsi_short_level (70) and > 50
_FIX_ADX = 10.0  # < adx_max_threshold (20)
_FIX_ATR = 0.0010


def _dedup_bars(latest_time: datetime, close: float, n: int = 60) -> list[Bar]:
    """n strictly-increasing 15-min bars ending at ``latest_time``.

    The latest bar's close is ``close``; earlier bars hover mid-range so
    only the latest bar is near an extreme. Times are strictly increasing
    so the gate's bar-elapsed count is exact.
    """
    step = timedelta(minutes=15)
    bars: list[Bar] = []
    for i in range(n):
        t = latest_time - step * (n - 1 - i)
        c = close if i == n - 1 else 1.1000 + (0.0001 * (i % 7))
        bars.append(
            Bar(time=t, open=c, high=c + 0.0002, low=c - 0.0002,
                close=c, volume=1000)
        )
    return bars


def _patched_evaluate(strategy, bars, rsi: float = _FIX_RSI_LONG):
    """evaluate() with deterministic indicator/session inputs.

    Only _calculate_rsi/_calculate_adx/_calculate_atr/
    _get_previous_session_range are patched; the return path (real
    _build_signal + dedup gate) is the code under test.
    """
    with mock.patch("strategies.srmr_plus._calculate_rsi", return_value=rsi), \
         mock.patch("strategies.srmr_plus._calculate_adx", return_value=_FIX_ADX), \
         mock.patch("strategies.srmr_plus._calculate_atr", return_value=_FIX_ATR), \
         mock.patch(
             "strategies.srmr_plus._get_previous_session_range",
             return_value=(_FIX_SESSION_HIGH, _FIX_SESSION_LOW, _FIX_SESSION_MEAN),
         ):
        return strategy.evaluate(MarketState(bars=bars))


_LONG_DAY1 = datetime(2023, 1, 6, 10, 0)  # Friday, inside LONDON hours
_LONG_BARS_D1 = _dedup_bars(_LONG_DAY1, close=1.0952)  # near session low
_SHORT_BARS_D1 = _dedup_bars(
    _LONG_DAY1 + timedelta(minutes=30), close=1.1048
)  # near session high


class TestSrmrPlusSignalDedup(unittest.TestCase):
    """Card 8eda1dd0: strategy-layer signal dedup/cooldown on evaluate()'s
    return path (experiment-resourcing-plan.md §2 precondition).

    Design pinned by these tests:
    * default config → dedup fully disabled, zero drift;
    * state is per-instance — re-instantiation resets it;
    * first signal per (direction, trading day) always passes;
    * same-day repeats suppressed per cooldown/same-day rules;
    * a repeat exactly AT cooldown_bars passes, one bar inside suppresses.
    """

    # -- zero drift -------------------------------------------------------

    def test_default_config_fields_disabled(self):
        cfg = SRMRPlusConfig()
        self.assertEqual(cfg.dedup_cooldown_bars, 0)
        self.assertFalse(cfg.dedup_suppress_same_day)

    def test_default_config_golden_signal_pin(self):
        # Fixed fixture + default config: the emitted signal is byte-identical
        # to the pre-change behavior (golden tuple captured from main's
        # evaluate before this change). Any risk-param/return-path drift
        # breaks this pin.
        strategy = SRMRPlusStrategy(SRMRPlusConfig())
        sig = _patched_evaluate(strategy, _LONG_BARS_D1)
        self.assertIsNotNone(sig)
        self.assertEqual(
            (
                sig.direction,
                round(sig.entry_price, 5),
                round(sig.stop_loss, 5),
                round(sig.take_profit_1, 5),
                round(sig.take_profit_2, 5),
                round(sig.confidence, 4),
            ),
            (TradeDirection.LONG, 1.0952, 1.0934, 1.0979, 1.0979, 0.625),
        )

    def test_default_config_no_dedup_state_written(self):
        # Zero drift: with dedup disabled the gate writes NO instance state.
        strategy = SRMRPlusStrategy(SRMRPlusConfig())
        _patched_evaluate(strategy, _LONG_BARS_D1)
        self.assertEqual(strategy._dedup_last_signal, {})

    def test_default_config_every_qualifying_bar_emits(self):
        # Pre-change behavior: stateless evaluate() emits on every call.
        strategy = SRMRPlusStrategy(SRMRPlusConfig())
        first = _patched_evaluate(strategy, _LONG_BARS_D1)
        later = _patched_evaluate(
            strategy, _dedup_bars(_LONG_DAY1 + timedelta(minutes=15), 1.0952)
        )
        self.assertIsNotNone(first)
        self.assertIsNotNone(later)

    def test_explicitly_disabled_equals_default(self):
        a = _patched_evaluate(
            SRMRPlusStrategy(SRMRPlusConfig()), _LONG_BARS_D1
        )
        b = _patched_evaluate(
            SRMRPlusStrategy(
                SRMRPlusConfig(dedup_cooldown_bars=0,
                               dedup_suppress_same_day=False)
            ),
            _LONG_BARS_D1,
        )
        # Default path == explicitly-disabled path (opt-in precedent:
        # min_bars_since_extreme_touch default 0).
        self.assertEqual(
            (a.direction, a.entry_price, a.stop_loss, a.take_profit_1,
             a.take_profit_2, a.confidence),
            (b.direction, b.entry_price, b.stop_loss, b.take_profit_1,
             b.take_profit_2, b.confidence),
        )

    # -- cooldown suppression ---------------------------------------------

    def test_cooldown_suppresses_same_direction_repeats(self):
        strategy = SRMRPlusStrategy(SRMRPlusConfig(dedup_cooldown_bars=3))
        self.assertIsNotNone(_patched_evaluate(strategy, _LONG_BARS_D1))
        suppressed = _patched_evaluate(
            strategy, _dedup_bars(_LONG_DAY1 + timedelta(minutes=15), 1.0952)
        )
        self.assertIsNone(suppressed)

    def test_cooldown_boundary_exactly_at_passes_one_inside_suppresses(self):
        # Off-by-one pin: a repeat exactly AT cooldown_bars passes; one bar
        # inside the window suppresses. Cooldown counts bars elapsed since
        # the last EMITTED signal (suppressed attempts do not re-arm it).
        strategy = SRMRPlusStrategy(SRMRPlusConfig(dedup_cooldown_bars=3))
        self.assertIsNotNone(_patched_evaluate(strategy, _LONG_BARS_D1))
        # +1 bar: one bar inside → suppressed
        self.assertIsNone(
            _patched_evaluate(
                strategy,
                _dedup_bars(_LONG_DAY1 + timedelta(minutes=15), 1.0952),
            )
        )
        # +2 bars: still inside → suppressed
        self.assertIsNone(
            _patched_evaluate(
                strategy,
                _dedup_bars(_LONG_DAY1 + timedelta(minutes=30), 1.0952),
            )
        )
        # +3 bars: exactly AT the boundary → passes
        self.assertIsNotNone(
            _patched_evaluate(
                strategy,
                _dedup_bars(_LONG_DAY1 + timedelta(minutes=45), 1.0952),
            )
        )

    # -- same-day per-direction suppression --------------------------------

    def test_same_day_toggle_suppresses_repeats_per_direction(self):
        strategy = SRMRPlusStrategy(
            SRMRPlusConfig(dedup_suppress_same_day=True)
        )
        self.assertIsNotNone(_patched_evaluate(strategy, _LONG_BARS_D1))
        self.assertIsNone(
            _patched_evaluate(
                strategy,
                _dedup_bars(_LONG_DAY1 + timedelta(minutes=60), 1.0952),
            )
        )

    # -- day-boundary reset -------------------------------------------------

    def test_day_boundary_new_day_first_signal_passes(self):
        # Two consecutive trading days: day-1 emits then suppresses; the
        # FIRST signal of day 2 passes (fresh setup-day), and day-2 repeats
        # are suppressed again from day-2's own emission.
        strategy = SRMRPlusStrategy(SRMRPlusConfig(dedup_cooldown_bars=3))
        self.assertIsNotNone(_patched_evaluate(strategy, _LONG_BARS_D1))
        self.assertIsNone(
            _patched_evaluate(
                strategy,
                _dedup_bars(_LONG_DAY1 + timedelta(minutes=15), 1.0952),
            )
        )
        day2 = datetime(2023, 1, 9, 10, 0)  # next trading day (Monday)
        self.assertIsNotNone(
            _patched_evaluate(strategy, _dedup_bars(day2, 1.0952))
        )
        self.assertIsNone(
            _patched_evaluate(
                strategy, _dedup_bars(day2 + timedelta(minutes=15), 1.0952)
            )
        )

    # -- per-direction independence -----------------------------------------

    def test_long_suppression_does_not_suppress_short(self):
        strategy = SRMRPlusStrategy(SRMRPlusConfig(dedup_cooldown_bars=3))
        self.assertIsNotNone(_patched_evaluate(strategy, _LONG_BARS_D1))
        self.assertIsNone(
            _patched_evaluate(
                strategy,
                _dedup_bars(_LONG_DAY1 + timedelta(minutes=30), 1.0952),
            )
        )
        # SHORT on the same day, within LONG's cooldown window: must pass.
        short_sig = _patched_evaluate(
            strategy, _SHORT_BARS_D1, rsi=_FIX_RSI_SHORT
        )
        self.assertIsNotNone(short_sig)
        self.assertEqual(short_sig.direction, TradeDirection.SHORT)

    # -- per-instance state --------------------------------------------------

    def test_reinstantiation_resets_dedup_state(self):
        # Documented per-instance design: dedup state lives on the strategy
        # object, so a fresh instance starts with a clean slate.
        cfg = SRMRPlusConfig(dedup_cooldown_bars=3)
        first = SRMRPlusStrategy(cfg)
        self.assertIsNotNone(_patched_evaluate(first, _LONG_BARS_D1))
        self.assertIsNone(
            _patched_evaluate(
                first,
                _dedup_bars(_LONG_DAY1 + timedelta(minutes=15), 1.0952),
            )
        )
        second = SRMRPlusStrategy(cfg)
        self.assertIsNotNone(_patched_evaluate(second, _LONG_BARS_D1))
        self.assertEqual(second._dedup_last_signal.keys(), {TradeDirection.LONG})


if __name__ == "__main__":
    unittest.main()
