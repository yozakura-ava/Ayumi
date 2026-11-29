"""Wave-6 family: fast-EMA pullback resumption gated by the HTF trend.

Card 81c75486 (factory family-diversification wave 1), council-ranked
family ``pullback-htf``.  Backtest-ONLY factory code — nothing here
touches the live strategy registry or any live-trading path.

Signal shape (distinct by construction)
---------------------------------------
* Trend-pullback-resumption: ``pullback_bars`` CONSECUTIVE closes on the
  wrong side of the fast EMA (below for longs, above for shorts) inside
  an aligned higher-timeframe trend, then a resumption close back on
  the trend side of the fast EMA.
* The higher-timeframe trend gate reuses the shared synthetic-H1 score
  (``indicators.htf_trend_score``: EMA side + slope on H1-aggregated
  closes — the kz-trend family's factor) but the TRIGGER is a
  consecutive-close pullback run — no range break (rsi-mom / mfi-conf
  shapes), no oscillator threshold (mom-roc-ma), no session gate.
* Fast EMA (20) and the HTF EMA period (50) are fixed geometry; the
  required pullback run length is the single tuned axis.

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
from forex_bot.factory.templates.indicators import (
    ema_series,
    htf_trend_score,
    infer_tf_minutes,
)
from forex_bot.factory.templates.strategies_v2 import (
    FeatureSignal,
    V2Config,
    V2StrategyBase,
)

_EMA_FAST_PERIOD = 20
_HTF_EMA_PERIOD = 50


def _ema_at(ema: list[float], bar_index: int, period: int) -> float:
    """EMA value aligned to ``bar_index`` (``ema_series`` seeds at period-1)."""
    return ema[bar_index - period + 1]


class HtfPullbackStrategy(V2StrategyBase):
    """Pullback-run resumption inside a synthetic-H1 trend.

    Long: HTF trend score +1, the previous ``pullback_bars`` closes ALL
    below the fast EMA, current close back above it.  Short mirrored.
    """

    def __init__(
        self,
        config: V2Config,
        pullback_bars: int = 3,
        ema_fast_period: int = _EMA_FAST_PERIOD,
        htf_ema_period: int = _HTF_EMA_PERIOD,
    ) -> None:
        self.config = config
        self.name = "pullback-htf-v6"
        self.pullback_bars = int(pullback_bars)
        self.ema_fast_period = int(ema_fast_period)
        self.htf_ema_period = int(htf_ema_period)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        k = self.pullback_bars
        if len(bars) < max(k + 2, self.ema_fast_period + 2):
            return None
        features = self._features(state, htf_period=self.htf_ema_period)
        trend = htf_trend_score(bars, infer_tf_minutes(bars), self.htf_ema_period)
        if trend == 0:
            return None  # no aligned HTF trend — family stands down
        closes = [b.close for b in bars]
        ema = ema_series(closes, self.ema_fast_period)
        last = len(closes) - 1
        if len(ema) < last - self.ema_fast_period + 2:
            return None
        run_idx = range(last - k, last)  # the k bars immediately before current
        atr = max(state.atr, 1e-9)
        resumption_ref = _ema_at(ema, last, self.ema_fast_period)
        if trend == 1 and closes[-1] > resumption_ref:
            if all(closes[t] < _ema_at(ema, t, self.ema_fast_period) for t in run_idx):
                return self._signal(
                    state, "long", (closes[-1] - resumption_ref) / atr, features,
                    f"pullback-htf long: {k}-bar close run below "
                    f"EMA{self.ema_fast_period} resumed above it, HTF trend +",
                )
        if trend == -1 and closes[-1] < resumption_ref:
            if all(closes[t] > _ema_at(ema, t, self.ema_fast_period) for t in run_idx):
                return self._signal(
                    state, "short", (resumption_ref - closes[-1]) / atr, features,
                    f"pullback-htf short: {k}-bar close run above "
                    f"EMA{self.ema_fast_period} resumed below it, HTF trend -",
                )
        return None


@dataclass(frozen=True)
class HtfPullbackGridTemplate(StrategyTemplate):
    """HTF-trend pullback template (wave-6 family pullback-htf)."""

    archetype_id: str = "pullback_htf_grid_v6"
    description: str = (
        "Higher-timeframe trend pullback: consecutive closes beyond the "
        "fast EMA resume trend-side, gated by the synthetic-H1 trend score"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15")
    regime_affinity: tuple[str, ...] = (TRENDING,)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.pullback_htf.HtfPullbackStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "ema_fast_period": _EMA_FAST_PERIOD,
        "htf_ema_period": _HTF_EMA_PERIOD,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "intraday to multi-session trend continuation",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "pullback_bars",
                ParamKind.CATEGORICAL,
                choices=(2, 3, 4),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"pullback_bars": 3}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return HtfPullbackStrategy(
            V2Config(
                symbol=pair.upper(),
                sl_atr_multiplier=float(self.geometry["sl_atr_multiplier"]),
                hard_cap_sl_pips=float(self.geometry["hard_cap_sl_pips"]),
                min_sl_pips=float(self.geometry["min_sl_pips"]),
            ),
            pullback_bars=int(params["pullback_bars"]),
            ema_fast_period=int(self.geometry["ema_fast_period"]),
            htf_ema_period=int(self.geometry["htf_ema_period"]),
        )


__all__ = ["HtfPullbackGridTemplate", "HtfPullbackStrategy"]
