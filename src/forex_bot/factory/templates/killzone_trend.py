"""Trend-aligned killzone momentum template (card 741308db family a).

Killzone breakout entries GATED by a synthetic-H1 trend score (EMA side
+ slope on H1-aggregated closes — M15 aggregates 4:1, H1 is its own
HTF): positions only WITH the higher-TF trend, only inside killzones
(London / NY-AM / NY-PM via ``determine_session``).  This is Owner's
directive family (a): "higher-TF trend filter gates killzone entries;
only take positions that align with longer-term trends".

Tuned axis (1 of <=3 params, 3 coarse values):
  ``htf_ema_period``  30 (fast regime) · 50 (classic) · 80 (slow structural)

Fixed geometry: SL clamp(1.5×ATR14, 10, 30) pips; TP 1R/2R/3R ⇒ TP1
clears the 10-pip (4 × 2.5-pip spread) honesty floor.  Breakout lookback
fixed at 8 bars (the proven M5 XAUUSD preset value) — not gridded this
wave: the candidate-count band (30-60, council) is the binding budget
and one honestly-binding axis per family is the wave-2 honesty stance.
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
    TrendAlignedKillzoneStrategy,
    V2Config,
)


@dataclass(frozen=True)
class KillzoneTrendGridTemplate(StrategyTemplate):
    """Trend-aligned killzone momentum (backtest-only factory family)."""

    archetype_id: str = "killzone_trend_grid_v2"
    description: str = (
        "Killzone momentum gated by synthetic-H1 EMA trend (side + slope) — "
        "trade only WITH the higher-TF trend, only inside killzones"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15")
    regime_affinity: tuple[str, ...] = (TRENDING, VOLATILE)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_v2.TrendAlignedKillzoneStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "breakout_lookback_bars": 8,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "intraday, killzone-bound",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "htf_ema_period",
                ParamKind.CATEGORICAL,
                choices=(30, 50, 80),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"htf_ema_period": 50}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return TrendAlignedKillzoneStrategy(
            V2Config(symbol=pair.upper()),
            htf_ema_period=int(params["htf_ema_period"]),
            breakout_lookback=int(self.geometry["breakout_lookback_bars"]),
        )


__all__ = ["KillzoneTrendGridTemplate"]
