"""MFI-confirmed entry template (card 741308db family c).

N-bar breakout entries CONFIRMED by volume-weighted Money Flow Index
(MFI-14) — flow direction with an extreme cap (Owner directive family
c: volume-weighted confirmation).  Long: high break AND MFI >= threshold
AND MFI <= 80; short mirrored (<= 100−threshold, >= 20).

Tuned axis (1 of <=3 params, 3 coarse values):
  ``mfi_threshold``  55.0 (loose) · 60.0 (standard) · 65.0 (strict)

Zero-volume data note: XAUUSD exports sometimes carry no volume column
content; MFI then falls back to the documented range-weighted
pseudo-volume (|close − open|; see indicators.mfi) so the family stays
evaluable — recorded honestly in the family rationale and testable both
ways.  Breakout lookback fixed at 15 bars; MFI period fixed at 14.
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
    MfiConfirmedStrategy,
    V2Config,
)


@dataclass(frozen=True)
class MfiConfirmationGridTemplate(StrategyTemplate):
    """MFI-confirmed breakout (backtest-only factory family)."""

    archetype_id: str = "mfi_confirmation_grid_v2"
    description: str = (
        "Breakout entries confirmed by volume-weighted MFI-14 flow "
        "(threshold axis) with an exhaustion cap; range-weighted "
        "pseudo-volume fallback on zero-volume data (documented)"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15")
    regime_affinity: tuple[str, ...] = (TRENDING, VOLATILE)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.strategies_v2.MfiConfirmedStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "breakout_lookback_bars": 15,
        "mfi_period": 14,
        "mfi_extreme": 80.0,
        "mfi_extreme_low": 20.0,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "intraday, flow-bound",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "mfi_threshold",
                ParamKind.CATEGORICAL,
                choices=(55.0, 60.0, 65.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"mfi_threshold": 60.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return MfiConfirmedStrategy(
            V2Config(symbol=pair.upper()),
            mfi_threshold=float(params["mfi_threshold"]),
            breakout_lookback=int(self.geometry["breakout_lookback_bars"]),
            mfi_period=int(self.geometry["mfi_period"]),
        )


__all__ = ["MfiConfirmationGridTemplate"]
