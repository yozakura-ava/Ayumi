"""Wave-6 family: rate-of-change momentum gated by an SMA trend side.

Card 81c75486 (factory family-diversification wave 1), council-ranked
family ``mom-roc-ma``.  Backtest-ONLY factory code — nothing here
touches the live strategy registry or any live-trading path.

Signal shape (distinct by construction)
---------------------------------------
* Pure oscillator momentum: the rate of change over ``roc_period``
  bars (percent) crossing its threshold IS the trigger; the simple
  moving-average side (close above SMA for longs, below for shorts)
  is the only confirmation.
* No N-bar range break (that is rsi-mom / mfi-conf / the wave-5
  shapes), no RSI/MFI oscillator (dead-set adjacency), no killzone or
  session gate, no band or squeeze precondition.
* ROC period (12) and SMA period (50) are fixed geometry; the ROC
  threshold in percent is the single tuned axis.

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

_ROC_PERIOD = 12
_SMA_PERIOD = 50


class RocMaMomentumStrategy(V2StrategyBase):
    """ROC-percent momentum gated by the SMA trend side.

    Long: ROC over ``roc_period`` bars >= ``roc_threshold_pct`` AND close
    above the ``sma_period`` SMA.  Short mirrored (ROC <= -threshold,
    close below SMA).
    """

    def __init__(
        self,
        config: V2Config,
        roc_threshold_pct: float = 0.8,
        roc_period: int = _ROC_PERIOD,
        sma_period: int = _SMA_PERIOD,
    ) -> None:
        self.config = config
        self.name = "mom-roc-ma-v6"
        self.roc_threshold_pct = float(roc_threshold_pct)
        self.roc_period = int(roc_period)
        self.sma_period = int(sma_period)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < max(self.roc_period + 2, self.sma_period + 1):
            return None
        closes = [b.close for b in bars]
        ref = closes[-1 - self.roc_period]
        if ref <= 0:
            return None
        roc_pct = 100.0 * (closes[-1] - ref) / ref
        sma = sum(closes[-self.sma_period:]) / self.sma_period
        close = closes[-1]
        atr = max(state.atr, 1e-9)
        features = self._features(state)
        if roc_pct >= self.roc_threshold_pct and close > sma:
            return self._signal(
                state, "long", roc_pct / self.roc_threshold_pct, features,
                f"mom-roc-ma long: ROC{self.roc_period} {roc_pct:.2f}% >= "
                f"{self.roc_threshold_pct:.2f}%, close above SMA{self.sma_period}",
            )
        if roc_pct <= -self.roc_threshold_pct and close < sma:
            return self._signal(
                state, "short", -roc_pct / self.roc_threshold_pct, features,
                f"mom-roc-ma short: ROC{self.roc_period} {roc_pct:.2f}% <= "
                f"{-self.roc_threshold_pct:.2f}%, close below SMA{self.sma_period}",
            )
        return None


@dataclass(frozen=True)
class RocMaMomentumGridTemplate(StrategyTemplate):
    """ROC+SMA momentum template (wave-6 family mom-roc-ma)."""

    archetype_id: str = "mom_roc_ma_grid_v6"
    description: str = (
        "Rate-of-change momentum gated by an SMA trend side — oscillator "
        "threshold triggers, moving-average side confirms"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15")
    regime_affinity: tuple[str, ...] = (TRENDING, VOLATILE)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.momentum_roc_ma.RocMaMomentumStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "roc_period": _ROC_PERIOD,
        "sma_period": _SMA_PERIOD,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "intraday to multi-session momentum ride",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "roc_threshold_pct",
                ParamKind.CATEGORICAL,
                choices=(0.5, 0.8, 1.1),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"roc_threshold_pct": 0.8}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return RocMaMomentumStrategy(
            V2Config(
                symbol=pair.upper(),
                sl_atr_multiplier=float(self.geometry["sl_atr_multiplier"]),
                hard_cap_sl_pips=float(self.geometry["hard_cap_sl_pips"]),
                min_sl_pips=float(self.geometry["min_sl_pips"]),
            ),
            roc_threshold_pct=float(params["roc_threshold_pct"]),
            roc_period=int(self.geometry["roc_period"]),
            sma_period=int(self.geometry["sma_period"]),
        )


__all__ = ["RocMaMomentumGridTemplate", "RocMaMomentumStrategy"]
