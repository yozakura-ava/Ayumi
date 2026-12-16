"""Wave-7 HTF-alignment grid templates — bounded axes for the two
HTF-aligned confluence families (kz-adx-htf, dc-rsi-htf).

Card 48006252 generation batch: the ONLY surviving edge family
(XAUUSD M15 HTF-alignment, F-mvf18-001 + F-mvf19-001) turned into
runnable factory families on top of the wave-5 confluence baselines.
M15 ONLY (the finding is M15-specific; F-mvf19-003 shows the VWAP lane
does not even carry to M5).  Two axes per family: the wave-5 baseline
axis (ADX floor / Donchian period, held at the same coarse values) and
the new HTF EMA period axis (30/50/80) — the alignment factor's
tunable horizon.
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
from forex_bot.factory.templates.strategies_htf import (
    DonchianRsiHtfAlignedStrategy,
    KillzoneAdxHtfAlignedStrategy,
)


@dataclass(frozen=True)
class KillzoneAdxHtfGridTemplate(StrategyTemplate):
    """Killzone+ADX breakout gated by HTF-trend alignment (wave 7)."""

    archetype_id: str = "killzone_adx_htf_grid_v7"
    description: str = (
        "Killzone range-breakout confirmed by an ADX trend-strength floor "
        "AND higher-timeframe (synthetic-H1 EMA) trend alignment"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("M15",)
    regime_affinity: tuple[str, ...] = (TRENDING, VOLATILE)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_htf."
        "KillzoneAdxHtfAlignedStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "breakout_lookback_bars": 8,
        "adx_period": 14,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "expected_holding": "killzone-bound intraday, HTF-aligned",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "adx_threshold",
                ParamKind.CATEGORICAL,
                choices=(20.0, 23.0, 26.0),
            ),
            ParamSpec(
                "htf_ema_period",
                ParamKind.CATEGORICAL,
                choices=(30, 50, 80),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"adx_threshold": 23.0, "htf_ema_period": 50}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return KillzoneAdxHtfAlignedStrategy(
            _v2config(pair, self.geometry),
            adx_threshold=float(params["adx_threshold"]),
            breakout_lookback=int(self.geometry["breakout_lookback_bars"]),
            adx_period=int(self.geometry["adx_period"]),
            htf_ema_period=int(params["htf_ema_period"]),
        )


@dataclass(frozen=True)
class DonchianRsiHtfGridTemplate(StrategyTemplate):
    """Donchian+RSI-regime breakout gated by HTF-trend alignment (wave 7)."""

    archetype_id: str = "donchian_rsi_htf_grid_v7"
    description: str = (
        "Donchian channel breakout gated by an RSI regime floor AND "
        "higher-timeframe (synthetic-H1 EMA) trend alignment"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("M15",)
    regime_affinity: tuple[str, ...] = (TRENDING,)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_htf."
        "DonchianRsiHtfAlignedStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "rsi_period": 14,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "expected_holding": "intraday to swing, channel-bound, HTF-aligned",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "donchian_period",
                ParamKind.CATEGORICAL,
                choices=(20, 26, 32),
            ),
            ParamSpec(
                "htf_ema_period",
                ParamKind.CATEGORICAL,
                choices=(30, 50, 80),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"donchian_period": 26, "htf_ema_period": 50}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return DonchianRsiHtfAlignedStrategy(
            _v2config(pair, self.geometry),
            donchian_period=int(params["donchian_period"]),
            rsi_regime_floor=52.0,
            rsi_period=int(self.geometry["rsi_period"]),
            htf_ema_period=int(params["htf_ema_period"]),
        )


def _v2config(pair: str, geometry: Mapping[str, Any]) -> Any:
    from forex_bot.factory.templates.strategies_v2 import V2Config, resolve_tp_rr

    return V2Config(
        symbol=pair.upper(),
        sl_atr_multiplier=float(geometry["sl_atr_multiplier"]),
        hard_cap_sl_pips=float(geometry["hard_cap_sl_pips"]),
        min_sl_pips=float(geometry["min_sl_pips"]),
        tp_rr=resolve_tp_rr(geometry),
    )


__all__ = [
    "DonchianRsiHtfGridTemplate",
    "KillzoneAdxHtfGridTemplate",
]
