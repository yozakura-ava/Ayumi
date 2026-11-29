"""Wave-6 family: H1 trend-following Donchian with a slow-EMA side gate.

Card 81c75486 (factory family-diversification wave 1), council-ranked
family ``tf-donchian-h1``.  Backtest-ONLY factory code — nothing here
touches the live strategy registry or any live-trading path.

Signal shape (distinct by construction)
---------------------------------------
* Trend-following channel ride: a close beyond the prior
  ``breakout_period``-bar extreme is the trigger; the ONLY confirmation
  is the slow-EMA trend side (close above EMA for longs, below for
  shorts).
* No ADX strength gate (that is the wave-1 ``donchian-bo`` anchor's
  shape), no RSI regime floor (dead ``dc-rsi`` shape), no killzone or
  session gate, no squeeze/expansion precondition — the EMA side gate
  alone is what keeps this family's entry logic distinct.
* EMA period is fixed geometry (50); the channel length is the single
  tuned axis at H1 scale (40/55/70 — disjoint from the M15-scale
  20/30/40 axis of ``donchian-bo``).

Calibration is in-sample-only: emission references the walk-forward
window COUNT for trial-budget math and nothing else; frozen evaluation
windows live in run_config.json and are never named here.
Pip-denominated geometry resolves exclusively through
``indicators.PIP_SIZES`` (USDJPY 0.01 — lesson 412d4fa3).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from backtest.types import MarketState
from forex_bot.factory.template import (
    TRENDING,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.templates.indicators import ema_series
from forex_bot.factory.templates.strategies_v2 import (
    FeatureSignal,
    V2Config,
    V2StrategyBase,
)


class DonchianTrendH1Strategy(V2StrategyBase):
    """H1 Donchian channel ride gated by the slow-EMA trend side.

    Long: close breaks the prior ``breakout_period``-bar high AND close
    is above the ``ema_period`` EMA.  Short mirrored.  No other gate.
    """

    def __init__(
        self,
        config: V2Config,
        breakout_period: int = 55,
        ema_period: int = 50,
    ) -> None:
        self.config = config
        self.name = "tf-donchian-h1-v6"
        self.breakout_period = int(breakout_period)
        self.ema_period = int(ema_period)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < max(self.breakout_period + 2, self.ema_period + 1):
            return None
        features = self._features(state)
        closes = [b.close for b in bars]
        ema = ema_series(closes, self.ema_period)
        if not ema:
            return None
        hi, lo = self._break_range(bars, self.breakout_period)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi and close > ema[-1]:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"tf-donchian-h1 long: {self.breakout_period}-bar high break, "
                f"close above EMA{self.ema_period} (trend side)",
            )
        if close < lo and close < ema[-1]:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"tf-donchian-h1 short: {self.breakout_period}-bar low break, "
                f"close below EMA{self.ema_period} (trend side)",
            )
        return None


@dataclass(frozen=True)
class DonchianTrendH1GridTemplate(StrategyTemplate):
    """H1 trend-following Donchian template (wave-6 family tf-donchian-h1)."""

    archetype_id: str = "tf_donchian_h1_grid_v6"
    description: str = (
        "H1 Donchian channel ride with a slow-EMA trend-side gate — "
        "breakout is the trigger, EMA side the only confirmation"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1",)
    regime_affinity: tuple[str, ...] = (TRENDING,)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.donchian_trend_h1.DonchianTrendH1Strategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "ema_period": 50,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "multi-session swing (channel ride)",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "breakout_period",
                ParamKind.CATEGORICAL,
                choices=(40, 55, 70),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"breakout_period": 55}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return DonchianTrendH1Strategy(
            V2Config(
                symbol=pair.upper(),
                sl_atr_multiplier=float(self.geometry["sl_atr_multiplier"]),
                hard_cap_sl_pips=float(self.geometry["hard_cap_sl_pips"]),
                min_sl_pips=float(self.geometry["min_sl_pips"]),
            ),
            breakout_period=int(params["breakout_period"]),
            ema_period=int(self.geometry["ema_period"]),
        )


__all__ = ["DonchianTrendH1GridTemplate", "DonchianTrendH1Strategy"]
