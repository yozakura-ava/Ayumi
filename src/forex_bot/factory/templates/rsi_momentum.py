"""RSI-confirmed momentum template (card 741308db family b).

N-bar breakout entries CONFIRMED by RSI-14 on the right side of a
midline floor — confirmation, not a standalone signal (Owner directive
family b: "using rsi ... to help distinguish good opportunities from
bad ones").  Longs need RSI >= floor AND <= 75 (confirmed momentum, not
chased exhaustion); shorts mirrored with a symmetric ceiling.

Tuned axis (1 of <=3 params, 3 coarse values):
  ``rsi_long_floor``  50.0 (loose) · 55.0 (standard) · 60.0 (strict)

Short side derives symmetrically: ceiling = 100 − floor.  Breakout
lookback fixed at 15 bars; RSI period fixed at 14 (the card's named
indicator).  Geometry fixed per spread math (see strategies_v2).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from forex_bot.factory.template import (
    TRENDING,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.templates.strategies_v2 import (
    RsiConfirmedMomentumStrategy,
    V2Config,
)


@dataclass(frozen=True)
class RsiMomentumGridTemplate(StrategyTemplate):
    """RSI-confirmed momentum (backtest-only factory family)."""

    archetype_id: str = "rsi_momentum_grid_v2"
    description: str = (
        "Breakout momentum with RSI-14 midline-floor confirmation — RSI "
        "confirms, never signals alone; overbought cap blocks chases"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15")
    regime_affinity: tuple[str, ...] = (TRENDING,)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_v2.RsiConfirmedMomentumStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "breakout_lookback_bars": 15,
        "rsi_period": 14,
        "rsi_overbought": 75.0,
        "rsi_oversold": 25.0,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "intraday, momentum-bound",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "rsi_long_floor",
                ParamKind.CATEGORICAL,
                choices=(50.0, 55.0, 60.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"rsi_long_floor": 55.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return RsiConfirmedMomentumStrategy(
            V2Config(symbol=pair.upper()),
            rsi_long_floor=float(params["rsi_long_floor"]),
            breakout_lookback=int(self.geometry["breakout_lookback_bars"]),
            rsi_period=int(self.geometry["rsi_period"]),
        )


__all__ = ["RsiMomentumGridTemplate"]
