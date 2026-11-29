"""Bollinger squeeze breakout template (card 741308db family e).

Bandwidth-percentile squeeze arms a directional breakout (Owner
directive family e: "bollinger squeeze breakout").  Squeeze: current
bandwidth strictly below its ``bw_percentile``-th percentile over the
trailing 100 bandwidth values.  While squeezed: close above the prior
20-bar high fires long; below the 20-bar low, short.  Expansion out of
compression only — non-squeeze breakouts carry no edge for this family.

Tuned axis (1 of <=3 params, 3 coarse values):
  ``bw_percentile``  10.0 (deepest squeeze only) · 15.0 (standard) · 20.0 (loose)

BB 20/2.0 for bandwidth; squeeze lookback 100; breakout lookback 20 —
all fixed geometry.  See strategies_v2 for SL/TP spread math.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from forex_bot.factory.template import (
    TRENDING,
    VOLATILE,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.templates.strategies_v2 import (
    BollingerSqueezeStrategy,
    V2Config,
)


@dataclass(frozen=True)
class BollingerSqueezeGridTemplate(StrategyTemplate):
    """Bandwidth-percentile squeeze breakout (backtest-only factory family)."""

    archetype_id: str = "bollinger_squeeze_grid_v2"
    description: str = (
        "Bandwidth-percentile squeeze arms a 20-bar range breakout — "
        "expansion out of compression, direction from the break"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15")
    regime_affinity: tuple[str, ...] = (VOLATILE, TRENDING)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_v2.BollingerSqueezeStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "squeeze_lookback": 100,
        "breakout_lookback_bars": 20,
        "bb_period": 20,
        "bb_std": 2.0,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "intraday, expansion-bound",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "bw_percentile",
                ParamKind.CATEGORICAL,
                choices=(10.0, 15.0, 20.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"bw_percentile": 15.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return BollingerSqueezeStrategy(
            V2Config(symbol=pair.upper()),
            bw_percentile=float(params["bw_percentile"]),
            squeeze_lookback=int(self.geometry["squeeze_lookback"]),
            breakout_lookback=int(self.geometry["breakout_lookback_bars"]),
            bb_period=int(self.geometry["bb_period"]),
            bb_std=float(self.geometry["bb_std"]),
        )


__all__ = ["BollingerSqueezeGridTemplate"]
