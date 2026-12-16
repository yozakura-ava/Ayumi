"""Wave-5 confluence grid templates — bounded axes for the three
confluence families (killzone+ADX, Donchian+RSI, squeeze+volume).

Same contract as the wave-1/2 grid templates (:class:`StrategyTemplate`):
one honestly-binding tuned axis per family (wave-2 honesty stance),
confluence factors fixed inside the strategy.  Timeframes are M15 + M5
(owner's wave-5 focus; M5 rows are admission-gated downstream).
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
from forex_bot.factory.templates.strategies_confluence import (
    DonchianRsiRegimeStrategy,
    KillzoneAdxConfluenceStrategy,
    SqueezeVolumeConfluenceStrategy,
)


@dataclass(frozen=True)
class KillzoneAdxGridTemplate(StrategyTemplate):
    """Killzone breakout + ADX filter (2-factor confluence, wave 5)."""

    archetype_id: str = "killzone_adx_grid_v5"
    description: str = (
        "Killzone range-breakout confirmed by an ADX trend-strength "
        "floor — session timing AND trend strength must agree"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("M15", "M5")
    regime_affinity: tuple[str, ...] = (TRENDING, VOLATILE)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_confluence."
        "KillzoneAdxConfluenceStrategy"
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
        "expected_holding": "killzone-bound intraday",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "adx_threshold",
                ParamKind.CATEGORICAL,
                choices=(20.0, 23.0, 26.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"adx_threshold": 23.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return KillzoneAdxConfluenceStrategy(
            _v2config(pair, self.geometry),
            adx_threshold=float(params["adx_threshold"]),
            breakout_lookback=int(self.geometry["breakout_lookback_bars"]),
            adx_period=int(self.geometry["adx_period"]),
        )


@dataclass(frozen=True)
class DonchianRsiGridTemplate(StrategyTemplate):
    """Donchian channel breakout + RSI regime floor (wave 5)."""

    archetype_id: str = "donchian_rsi_grid_v5"
    description: str = (
        "Donchian channel breakout gated by an RSI regime floor — "
        "channel break AND regime agreement"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("M15", "M5")
    regime_affinity: tuple[str, ...] = (TRENDING,)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_confluence."
        "DonchianRsiRegimeStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "rsi_period": 14,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "expected_holding": "intraday to swing, channel-bound",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "donchian_period",
                ParamKind.CATEGORICAL,
                choices=(20, 26, 32),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"donchian_period": 26}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return DonchianRsiRegimeStrategy(
            _v2config(pair, self.geometry),
            donchian_period=int(params["donchian_period"]),
            rsi_regime_floor=52.0,
            rsi_period=int(self.geometry["rsi_period"]),
        )


@dataclass(frozen=True)
class SqueezeVolumeGridTemplate(StrategyTemplate):
    """Squeeze breakout + MFI volume-flow confirmation (3-factor wave 5)."""

    archetype_id: str = "squeeze_volume_grid_v5"
    description: str = (
        "Bandwidth squeeze arming a range breakout confirmed by MFI "
        "volume flow in the trade direction — compression + expansion + flow"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("M15", "M5")
    regime_affinity: tuple[str, ...] = (VOLATILE, TRENDING)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_confluence."
        "SqueezeVolumeConfluenceStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "bw_percentile": 15.0,
        "squeeze_lookback": 100,
        "breakout_lookback_bars": 20,
        "bb_period": 20,
        "bb_std": 2.0,
        "mfi_period": 14,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "expected_holding": "intraday, expansion-bound",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "mfi_floor",
                ParamKind.CATEGORICAL,
                choices=(50.0, 55.0, 60.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"mfi_floor": 55.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return SqueezeVolumeConfluenceStrategy(
            _v2config(pair, self.geometry),
            bw_percentile=float(self.geometry["bw_percentile"]),
            mfi_floor=float(params["mfi_floor"]),
            squeeze_lookback=int(self.geometry["squeeze_lookback"]),
            breakout_lookback=int(self.geometry["breakout_lookback_bars"]),
            bb_period=int(self.geometry["bb_period"]),
            bb_std=float(self.geometry["bb_std"]),
            mfi_period=int(self.geometry["mfi_period"]),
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
    "DonchianRsiGridTemplate",
    "KillzoneAdxGridTemplate",
    "SqueezeVolumeGridTemplate",
]
