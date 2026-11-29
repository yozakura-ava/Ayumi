"""Wave-6 family: z-score extreme fade gated by a quiet ATR regime.

Card 81c75486 (factory family-diversification wave 1), council-ranked
family ``mr-quiet-h1``.  Backtest-ONLY factory code — nothing here
touches the live strategy registry or any live-trading path.

Signal shape (distinct by construction)
---------------------------------------
* Quiet-regime mean reversion: the ATR-14 regime must be QUIET (current
  ATR at or below ``quiet_ratio`` x its trailing baseline mean) and the
  close's z-score versus its rolling mean must sit at or beyond the
  ``z_entry`` extreme — entry AT the extreme, catch direction against
  the deviation.
* No Bollinger band pierce-re-entry (bb-meanrev shape), no RSI context
  filter (dead bb-rsi shape), no bandwidth percentile squeeze (dead
  sq-vol shape — quietness here is an ATR-regime ratio, not a
  bandwidth rank), no session gate.
* ATR lookbacks (14/baseline 50) and the z-score window (20) are fixed
  geometry; the z-entry extreme is the single tuned axis.  Emission is
  H1-only per the council ranking.

Calibration is in-sample-only: emission references the walk-forward
window COUNT for trial-budget math and nothing else; frozen evaluation
windows live in run_config.json and are never named here.
Pip-denominated geometry resolves exclusively through
``indicators.PIP_SIZES`` (USDJPY 0.01 — lesson 412d4fa3).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from backtest.types import MarketState
from forex_bot.factory.template import (
    CHOPPY,
    QUIET,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.templates.strategies_v2 import (
    FeatureSignal,
    V2Config,
    V2StrategyBase,
)

_Z_PERIOD = 20
_ATR_PERIOD = 14
_ATR_BASELINE_PERIOD = 50
_QUIET_RATIO = 0.85


def _true_ranges(bars: list) -> list[float]:
    """True-range series (index i corresponds to bars[i], i >= 1)."""
    trs: list[float] = []
    for i in range(1, len(bars)):
        hi, lo = bars[i].high, bars[i].low
        prev_close = bars[i - 1].close
        trs.append(max(hi - lo, abs(hi - prev_close), abs(lo - prev_close)))
    return trs


class QuietMeanRevH1Strategy(V2StrategyBase):
    """Fade a z-score extreme while the ATR regime is quiet.

    Long: ATR-14 <= quiet_ratio x ATR baseline AND z <= -``z_entry``.
    Short mirrored (z >= +``z_entry``).  ``quiet_ratio`` is fixed
    geometry (0.85); the extreme is the tuned axis.
    """

    def __init__(
        self,
        config: V2Config,
        z_entry: float = 2.5,
        z_period: int = _Z_PERIOD,
        atr_baseline_period: int = _ATR_BASELINE_PERIOD,
        quiet_ratio: float = _QUIET_RATIO,
    ) -> None:
        self.config = config
        self.name = "mr-quiet-h1-v6"
        self.z_entry = float(z_entry)
        self.z_period = int(z_period)
        self.atr_baseline_period = int(atr_baseline_period)
        self.quiet_ratio = float(quiet_ratio)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < max(self.z_period + 2, self.atr_baseline_period + _ATR_PERIOD):
            return None
        trs = _true_ranges(bars)
        atr_now = sum(trs[-_ATR_PERIOD:]) / _ATR_PERIOD
        baseline = sum(trs[-self.atr_baseline_period:]) / self.atr_baseline_period
        if atr_now > self.quiet_ratio * baseline:
            return None  # regime not quiet — family stands down
        closes = [b.close for b in bars]
        window = closes[-self.z_period:]
        mean = sum(window) / self.z_period
        sd = math.sqrt(sum((c - mean) ** 2 for c in window) / self.z_period)
        if sd <= 0.0:
            return None
        z = (closes[-1] - mean) / sd
        features = self._features(state)
        if z <= -self.z_entry:
            return self._signal(
                state, "long", abs(z), features,
                f"mr-quiet-h1 long: z {z:.2f} <= -{self.z_entry:.1f} "
                f"in quiet ATR regime (now/baseline {atr_now / baseline:.2f})",
            )
        if z >= self.z_entry:
            return self._signal(
                state, "short", abs(z), features,
                f"mr-quiet-h1 short: z {z:.2f} >= +{self.z_entry:.1f} "
                f"in quiet ATR regime (now/baseline {atr_now / baseline:.2f})",
            )
        return None


@dataclass(frozen=True)
class QuietMeanRevH1GridTemplate(StrategyTemplate):
    """Quiet-regime z-fade template (wave-6 family mr-quiet-h1)."""

    archetype_id: str = "mr_quiet_h1_grid_v6"
    description: str = (
        "Mean reversion at a z-score extreme, armed only while the ATR "
        "regime is quiet (current ATR below its trailing baseline ratio)"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1",)
    regime_affinity: tuple[str, ...] = (QUIET, CHOPPY)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.meanrev_quiet_h1.QuietMeanRevH1Strategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "z_period": _Z_PERIOD,
        "atr_period": _ATR_PERIOD,
        "atr_baseline_period": _ATR_BASELINE_PERIOD,
        "quiet_ratio": _QUIET_RATIO,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "intraday reversion (quiet-regime bound)",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "z_entry",
                ParamKind.CATEGORICAL,
                choices=(2.0, 2.5, 3.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"z_entry": 2.5}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return QuietMeanRevH1Strategy(
            V2Config(
                symbol=pair.upper(),
                sl_atr_multiplier=float(self.geometry["sl_atr_multiplier"]),
                hard_cap_sl_pips=float(self.geometry["hard_cap_sl_pips"]),
                min_sl_pips=float(self.geometry["min_sl_pips"]),
            ),
            z_entry=float(params["z_entry"]),
            z_period=int(self.geometry["z_period"]),
            atr_baseline_period=int(self.geometry["atr_baseline_period"]),
            quiet_ratio=float(self.geometry["quiet_ratio"]),
        )


__all__ = ["QuietMeanRevH1GridTemplate", "QuietMeanRevH1Strategy"]
