"""Wave-6 family: failed-break reversion at the previous day's range.

Card 81c75486 (factory family-diversification wave 1), council-ranked
family ``mr-prev-day-range``.  Backtest-ONLY factory code — nothing
here touches the live strategy registry or any live-trading path.

Signal shape (distinct by construction)
---------------------------------------
* Calendar-anchored reversion: the reference levels are the PREVIOUS
  UTC day's high/low (not a rolling window, not bands, not session
  ranges).  A close piercing the prior-day low that FAILS (the next
  close back above the level plus a pips buffer) is the long trigger;
  mirrored at the prior-day high for shorts.
* The pips buffer resolves through ``indicators.pip_size`` /
  ``PIP_SIZES`` (USDJPY 0.01, XAUUSD 0.1 — lesson 412d4fa3); no
  hardcoded 0.0001 default anywhere.
* Distinct from bb-meanrev (band pierce re-entry + RSI context) and the
  dead bb-rsi shape — the anchor is the prior calendar day's extreme
  and the confirm is a pips-buffered recapture, no band/oscillator
  anywhere.
* The buffer is the single tuned axis; a minimum prior-day bar count
  (12) guards degenerate partial days.

Calibration is in-sample-only: emission references the walk-forward
window COUNT for trial-budget math and nothing else; frozen evaluation
windows live in run_config.json and are never named here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, ClassVar, Mapping

from backtest.types import MarketState
from forex_bot.factory.template import (
    CHOPPY,
    QUIET,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.templates.indicators import pip_size
from forex_bot.factory.templates.strategies_v2 import (
    FeatureSignal,
    V2Config,
    V2StrategyBase,
)

_MIN_PREV_DAY_BARS = 12
_MAX_PREV_DAY_BARS = 400


class PrevDayRangeMeanRevStrategy(V2StrategyBase):
    """Failed pierce of the previous UTC day's range, pips-buffered.

    Long: previous close below the prior-day low AND current close back
    above ``prior-day low + revert_buffer_pips x pip``.  Short mirrored
    at the prior-day high.
    """

    def __init__(
        self,
        config: V2Config,
        revert_buffer_pips: float = 8.0,
        min_prev_day_bars: int = _MIN_PREV_DAY_BARS,
    ) -> None:
        self.config = config
        self.name = "mr-prev-day-range-v6"
        self.revert_buffer_pips = float(revert_buffer_pips)
        self.min_prev_day_bars = int(min_prev_day_bars)

    def _previous_day_extremes(self, bars: list) -> tuple[float, float] | None:
        """(prior-day high, prior-day low) over the last UTC day's bars."""
        last_day = bars[-1].time.date()
        prev_day = last_day - timedelta(days=1)
        i = len(bars) - 1
        while i >= 0 and bars[i].time.date() >= last_day:
            i -= 1
        pd_bars: list = []
        while i >= 0 and bars[i].time.date() == prev_day and len(pd_bars) < _MAX_PREV_DAY_BARS:
            pd_bars.append(bars[i])
            i -= 1
        if len(pd_bars) < self.min_prev_day_bars:
            return None
        return max(b.high for b in pd_bars), min(b.low for b in pd_bars)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < 20:
            return None
        extremes = self._previous_day_extremes(bars)
        if extremes is None:
            return None
        pd_high, pd_low = extremes
        buffer = self.revert_buffer_pips * pip_size(self.config.symbol)
        closes = [b.close for b in bars]
        atr = max(state.atr, 1e-9)
        features = self._features(state)
        if closes[-2] < pd_low and closes[-1] > pd_low + buffer:
            return self._signal(
                state, "long", (closes[-1] - pd_low) / atr, features,
                f"mr-prev-day-range long: prior-day low pierce failed, close "
                f"recaptured above it + {self.revert_buffer_pips:.1f} pips",
            )
        if closes[-2] > pd_high and closes[-1] < pd_high - buffer:
            return self._signal(
                state, "short", (pd_high - closes[-1]) / atr, features,
                f"mr-prev-day-range short: prior-day high pierce failed, close "
                f"recaptured below it - {self.revert_buffer_pips:.1f} pips",
            )
        return None


@dataclass(frozen=True)
class PrevDayRangeMeanRevGridTemplate(StrategyTemplate):
    """Prior-day-range reversion template (wave-6 mr-prev-day-range)."""

    archetype_id: str = "mr_prev_day_range_grid_v6"
    description: str = (
        "Mean reversion on a failed pierce of the previous UTC day's "
        "range extreme, confirmed by a pips-buffered recapture"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15")
    regime_affinity: tuple[str, ...] = (QUIET, CHOPPY)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.meanrev_prev_day_range."
        "PrevDayRangeMeanRevStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "min_prev_day_bars": _MIN_PREV_DAY_BARS,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "intraday reversion (day-anchored)",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "revert_buffer_pips",
                ParamKind.CATEGORICAL,
                choices=(5.0, 8.0, 12.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"revert_buffer_pips": 8.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return PrevDayRangeMeanRevStrategy(
            V2Config(
                symbol=pair.upper(),
                sl_atr_multiplier=float(self.geometry["sl_atr_multiplier"]),
                hard_cap_sl_pips=float(self.geometry["hard_cap_sl_pips"]),
                min_sl_pips=float(self.geometry["min_sl_pips"]),
            ),
            revert_buffer_pips=float(params["revert_buffer_pips"]),
            min_prev_day_bars=int(self.geometry["min_prev_day_bars"]),
        )


__all__ = ["PrevDayRangeMeanRevGridTemplate", "PrevDayRangeMeanRevStrategy"]
