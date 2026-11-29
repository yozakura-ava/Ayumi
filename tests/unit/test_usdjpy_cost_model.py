"""USDJPY rate-dependent pip-value cost model (card 61f956c5).

F-mvf20-001: USDJPY had NO cost model — ``cost_model_for("USDJPY")``
returned None by design and the screening pipeline silently fell back to
GROSS numbers reported as costed.  The fix is a calibrated, rate-dependent
pip value:

  * pip value derives FROM the prevailing USDJPY rate (never a constant);
  * the static table default is calibrated from an in-repo git-tracked
    rate series (fail-closed: no series ⇒ stop and escalate, never invent
    a rate);
  * harness cost rows consume it end-to-end (M2 tests in this file).

Self-contained: no market data is read at test runtime, no network, no
writes.  The calibration SOURCE existence/md5 is pinned so the snapshot
cannot silently drift away from the data it claims to derive from.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tournament.harness import (
    USDJPY_PIP_VALUE_JPY_PER_LOT,
    CostModel,
    _USDJPY_CALIBRATION,
    _cost_fraction_for_trade,
    _simulate_trades,
    cost_model_for,
    usdjpy_pip_value_per_lot,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


class TestUsdjpyPipValueFromRate:
    """Rate dependence: pip value derives FROM the rate, never a constant."""

    def test_two_distinct_rate_levels_exact(self) -> None:
        """>=2 distinct rate levels produce distinct, exact pip values."""
        at_150 = usdjpy_pip_value_per_lot(150.0)
        at_160 = usdjpy_pip_value_per_lot(160.0)
        assert at_150 == pytest.approx(1000.0 / 150.0)
        assert at_160 == pytest.approx(1000.0 / 160.0)
        assert at_150 != at_160, "pip value must move with the rate"

    def test_monotone_sane_across_levels(self) -> None:
        """Higher rate ⇒ strictly smaller USD pip value, all sane FX magnitudes."""
        levels = [140.0, 150.0, 155.283, 159.291, 165.0]
        vals = [usdjpy_pip_value_per_lot(r) for r in levels]
        assert all(v > 0.0 for v in vals)
        assert all(a > b for a, b in zip(vals, vals[1:])), (
            f"pip value must be strictly decreasing in rate: {vals!r}"
        )
        assert all(5.0 < v < 8.0 for v in vals), f"out of sane FX band: {vals!r}"

    def test_numerator_is_1000_jpy_per_pip_lot(self) -> None:
        """0.01 JPY pip × 100,000-USD standard lot = 1000 JPY per pip-lot."""
        assert USDJPY_PIP_VALUE_JPY_PER_LOT == 1000.0

    def test_fail_closed_on_non_positive_rate(self) -> None:
        """A non-positive rate is rejected, never mapped to a pip value."""
        for bad in (0.0, -1.0, -154.0):
            with pytest.raises(ValueError):
                usdjpy_pip_value_per_lot(bad)


class TestCalibrationProvenance:
    """The static default is calibrated from a tracked series, not invented."""

    def test_calibration_record_complete(self) -> None:
        required = {
            "card",
            "derived_utc",
            "source",
            "source_md5",
            "method",
            "window_utc",
            "n_bars",
            "rate",
            "pip_value_per_lot",
        }
        assert required <= set(_USDJPY_CALIBRATION), (
            f"calibration provenance incomplete, missing: "
            f"{sorted(required - set(_USDJPY_CALIBRATION))}"
        )

    def test_calibration_source_is_tracked_in_repo_with_pinned_md5(self) -> None:
        """Fail-closed against the 'no in-repo rate series' edge case."""
        src = _REPO_ROOT / _USDJPY_CALIBRATION["source"]
        assert src.is_file(), f"calibration source missing in-repo: {src}"
        digest = hashlib.md5(src.read_bytes()).hexdigest()
        assert digest == _USDJPY_CALIBRATION["source_md5"], (
            f"calibration source drifted: md5 {digest} != pinned "
            f"{_USDJPY_CALIBRATION['source_md5']}"
        )

    def test_rate_and_pip_value_mutually_consistent(self) -> None:
        rate = _USDJPY_CALIBRATION["rate"]
        assert 100.0 < rate < 170.0, f"pinned rate out of sane USDJPY band: {rate!r}"
        assert _USDJPY_CALIBRATION["pip_value_per_lot"] == pytest.approx(
            USDJPY_PIP_VALUE_JPY_PER_LOT / rate, rel=1e-12
        )
        assert usdjpy_pip_value_per_lot(rate) == pytest.approx(
            _USDJPY_CALIBRATION["pip_value_per_lot"], rel=1e-12
        )


class TestCostModelRateDependentField:
    """Default False keeps every pre-existing row byte-identical."""

    def test_default_off(self) -> None:
        cm = CostModel(
            spread_pips=1.5,
            commission_per_lot=3.5,
            slippage_pips=0.2,
            pip_value_per_lot=10.0,
            pip_size=0.0001,
        )
        assert cm.rate_dependent is False

    def test_rate_dependent_opt_in(self) -> None:
        cm = CostModel(
            spread_pips=1.2,
            commission_per_lot=3.5,
            slippage_pips=0.2,
            pip_value_per_lot=6.277818583598571,
            pip_size=0.01,
            rate_dependent=True,
        )
        assert cm.rate_dependent is True


def _flat_bars(price: float, n: int = 10):
    """Minimal synthetic bar frame at a constant price (no data files)."""
    from pandas import DataFrame

    return DataFrame(
        {
            "open": [price] * n,
            "high": [price] * n,
            "low": [price] * n,
            "close": [price] * n,
        }
    )


class TestCostTableEntry:
    """The harness cost table carries the calibrated USDJPY row (M2 wiring)."""

    def test_usdjpy_resolves_non_none(self) -> None:
        """F-mvf20-001 core fix: cost_model_for('USDJPY') is no longer None."""
        assert cost_model_for("USDJPY") is not None

    def test_entry_is_liora_faithful_with_calibrated_pip_value(self) -> None:
        cm = cost_model_for("USDJPY")
        assert cm is not None
        assert cm.spread_pips == 1.2  # Liora ground-rule spread
        assert cm.commission_per_lot == 3.5
        assert cm.slippage_pips == 0.2
        assert cm.pip_size == 0.01
        assert cm.rate_dependent is True
        assert cm.pip_value_per_lot == pytest.approx(
            usdjpy_pip_value_per_lot(_USDJPY_CALIBRATION["rate"]), rel=1e-12
        )

    def test_case_insensitive_lookup(self) -> None:
        assert cost_model_for("usdjpy") is not None

    def test_unknown_symbols_still_gated(self) -> None:
        """The None gate survives for genuinely unmodeled symbols."""
        for symbol in ("UNKNOWN", "", "AAPL", "usdcad"):
            assert cost_model_for(symbol) is None, symbol


class TestHarnessEndToEnd:
    """Harness cost rows consume the rate-dependent USDJPY model end-to-end."""

    SL_PIPS = 50.0  # 154.50 stop on a 155.00 entry at pip_size 0.01

    def _analytic_cost_fraction(self, entry_rate: float) -> float:
        """(r/sl_pips) x (spread + 2xslippage + commission/pip_value(rate)).

        Substitutes qty_lots = r/(sl_pips x pv) into the harness cost
        formula; commission is USD-fixed so its R-drag term grows with the
        rate as pip value shrinks.
        """
        pv = USDJPY_PIP_VALUE_JPY_PER_LOT / entry_rate
        return (0.005 / self.SL_PIPS) * (1.2 + 2.0 * 0.2 + 3.5 / pv)

    def test_stub_trades_are_cost_modeled_end_to_end(self) -> None:
        cm = cost_model_for("USDJPY")
        assert cm is not None
        trades = _simulate_trades(
            _flat_bars(155.0),
            [(2, 154.5, 156.0, 1)],  # (bar, sl, tp, dir); entry = bar close
            starting_equity=1.0,
            risk_per_trade=0.005,
            cost_model=cm,
        )
        assert len(trades) == 1
        row = trades[0]
        assert row["cost_modeled"] is True, "USDJPY rows must never run GROSS again"
        assert row["cost_fraction"] > 0.0
        direct = _cost_fraction_for_trade(
            entry_price=155.0,
            sl_price=154.5,
            cost_model=cm,
            r_fraction=0.005,
            equity=1.0,
        )
        assert direct is not None
        assert row["cost_fraction"] == pytest.approx(direct, rel=1e-12)

    def test_rate_dependence_two_levels_analytic(self) -> None:
        """Same SL distance at entries 150 vs 160: costs differ and are analytic.

        Pip value falls as the rate rises, so the USD-fixed commission is a
        larger R-drag — cost fraction strictly INCREASES with the rate.
        A static pip value would price both trades identically.
        """
        cm = cost_model_for("USDJPY")
        assert cm is not None
        cf_150 = _cost_fraction_for_trade(
            entry_price=150.0, sl_price=149.5, cost_model=cm,
            r_fraction=0.005, equity=1.0,
        )
        cf_160 = _cost_fraction_for_trade(
            entry_price=160.0, sl_price=159.5, cost_model=cm,
            r_fraction=0.005, equity=1.0,
        )
        assert cf_150 is not None and cf_160 is not None
        assert cf_150 == pytest.approx(self._analytic_cost_fraction(150.0), rel=1e-9)
        assert cf_160 == pytest.approx(self._analytic_cost_fraction(160.0), rel=1e-9)
        assert cf_150 != cf_160
        assert cf_150 < cf_160, "commission R-drag grows as pip value shrinks"

    def test_non_positive_entry_stays_unsized_fail_closed(self) -> None:
        cm = cost_model_for("USDJPY")
        assert cm is not None
        assert (
            _cost_fraction_for_trade(
                entry_price=0.0, sl_price=-0.5, cost_model=cm,
                r_fraction=0.005, equity=1.0,
            )
            is None
        ), "non-positive prevailing rate must leave the trade unsized"


class TestGateIntegration:
    """The screening gate's delegation sees the calibrated model (F-mvf20-001)."""

    def test_gate_delegation_resolves_usdjpy(self) -> None:
        from forex_bot.quant.screening_gate import (
            cost_model_for as gate_cost_model_for,
        )

        cm = gate_cost_model_for("USDJPY")
        assert cm is not None
        assert getattr(cm, "rate_dependent", False) is True

    def test_require_cost_model_no_longer_hardfails_usdjpy(self) -> None:
        from forex_bot.quant.screening_gate import require_cost_model

        assert require_cost_model("USDJPY") is not None
