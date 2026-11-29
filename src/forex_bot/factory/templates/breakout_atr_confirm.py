"""Wave-6 family: range breakout confirmed by an expansion candle.

Card 81c75486 (factory family-diversification wave 1), council-ranked
family ``bo-atr-confirm``.  Backtest-ONLY factory code — nothing here
touches the live strategy registry or any live-trading path.

Signal shape (distinct by construction)
---------------------------------------
* ATR-confirmed breakout: the trigger is a close beyond the prior
  ``breakout_lookback``-bar extreme AND the trigger bar's own range
  (high - low) reaching at least ``expansion_multiple`` x ATR-14 — the
  candle itself must be an expansion candle.  The confirmation is the
  bar's OWN range versus ATR, not an oscillator or regime gate.
* No ADX strength floor (wave-1 ``donchian-bo`` shape), no RSI/MFI
  oscillator confirms (rsi-mom / mfi-conf shapes; dead dc-rsi), no
  bandwidth squeeze precondition (bb-squeeze / dead sq-vol), no
  session gate.
* Breakout lookback (20) is fixed geometry; the expansion multiple is
  the single tuned axis.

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
    VOLATILE,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.templates.strategies_v2 import (
    FeatureSignal,
    V2Config,
    V2StrategyBase,
)

_BREAKOUT_LOOKBACK = 20


class AtrConfirmedBreakoutStrategy(V2StrategyBase):
    """Range break that must carry an expansion candle.

    Long: close above the prior ``breakout_lookback``-bar high AND the
    bar's high-low range >= ``expansion_multiple`` x ATR-14.  Short
    mirrored.
    """

    def __init__(
        self,
        config: V2Config,
        expansion_multiple: float = 1.5,
        breakout_lookback: int = _BREAKOUT_LOOKBACK,
    ) -> None:
        self.config = config
        self.name = "bo-atr-confirm-v6"
        self.expansion_multiple = float(expansion_multiple)
        self.breakout_lookback = int(breakout_lookback)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < self.breakout_lookback + 16:
            return None
        hi, lo = self._break_range(bars, self.breakout_lookback)
        close = bars[-1].close
        bar_range = bars[-1].high - bars[-1].low
        atr = max(state.atr, 1e-9)
        required = self.expansion_multiple * atr
        features = self._features(state)
        if close > hi and bar_range >= required:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"bo-atr-confirm long: {self.breakout_lookback}-bar high break "
                f"with expansion candle {bar_range:.5g} >= {required:.5g}",
            )
        if close < lo and bar_range >= required:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"bo-atr-confirm short: {self.breakout_lookback}-bar low break "
                f"with expansion candle {bar_range:.5g} >= {required:.5g}",
            )
        return None


@dataclass(frozen=True)
class AtrConfirmedBreakoutGridTemplate(StrategyTemplate):
    """Expansion-candle breakout template (wave-6 family bo-atr-confirm)."""

    archetype_id: str = "bo_atr_confirm_grid_v6"
    description: str = (
        "Range breakout confirmed by the trigger bar's own expansion: "
        "candle range must reach a multiple of ATR-14"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15")
    regime_affinity: tuple[str, ...] = (VOLATILE, TRENDING)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.breakout_atr_confirm."
        "AtrConfirmedBreakoutStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "breakout_lookback": _BREAKOUT_LOOKBACK,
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
                "expansion_multiple",
                ParamKind.CATEGORICAL,
                choices=(1.2, 1.5, 2.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"expansion_multiple": 1.5}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return AtrConfirmedBreakoutStrategy(
            V2Config(
                symbol=pair.upper(),
                sl_atr_multiplier=float(self.geometry["sl_atr_multiplier"]),
                hard_cap_sl_pips=float(self.geometry["hard_cap_sl_pips"]),
                min_sl_pips=float(self.geometry["min_sl_pips"]),
            ),
            expansion_multiple=float(params["expansion_multiple"]),
            breakout_lookback=int(self.geometry["breakout_lookback"]),
        )


__all__ = ["AtrConfirmedBreakoutGridTemplate", "AtrConfirmedBreakoutStrategy"]
