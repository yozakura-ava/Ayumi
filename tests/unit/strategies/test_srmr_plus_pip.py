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
from datetime import datetime
from pathlib import Path
from unittest import mock

from core.types import Bar, MarketState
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


if __name__ == "__main__":
    unittest.main()
