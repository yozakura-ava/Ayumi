"""Bollinger mean-reversion template (card 741308db family d).

Fade a band-pierce back INSIDE the bands, confirmed by an RSI extreme
context filter (Owner directive family d: "Bollinger Bands ... help
distinguish good opportunities from bad ones").  Long: previous close
below the lower band, current close back above it, RSI <= 30.  Short
mirrored (upper band, RSI >= 70).

Tuned axis (1 of <=3 params, 3 coarse values):
  ``bb_std``  2.0 (tight bands, more fades) · 2.5 (standard) · 3.0 (extreme only)

BB period fixed at 20, RSI period 14, context levels 30/70 (geometry).
Geometry fixed per spread math (see strategies_v2).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from forex_bot.factory.template import (
    CHOPPY,
    QUIET,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.templates.strategies_v2 import (
    BollingerMeanRevStrategy,
    V2Config,
)


@dataclass(frozen=True)
class BollingerMeanRevGridTemplate(StrategyTemplate):
    """Bollinger band-pierce fade with RSI context (backtest-only)."""

    archetype_id: str = "bollinger_meanrev_grid_v2"
    description: str = (
        "Fade band pierces back inside the Bollinger envelope (sd axis), "
        "confirmed by an RSI extreme context filter — reversion, not trend"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15")
    regime_affinity: tuple[str, ...] = (QUIET, CHOPPY)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_v2.BollingerMeanRevStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "bb_period": 20,
        "rsi_period": 14,
        "rsi_oversold": 30.0,
        "rsi_overbought": 70.0,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "intraday, reversion-bound",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "bb_std",
                ParamKind.CATEGORICAL,
                choices=(2.0, 2.5, 3.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"bb_std": 2.5}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return BollingerMeanRevStrategy(
            V2Config(symbol=pair.upper()),
            bb_std=float(params["bb_std"]),
            bb_period=int(self.geometry["bb_period"]),
            rsi_period=int(self.geometry["rsi_period"]),
        )


__all__ = ["BollingerMeanRevGridTemplate"]
