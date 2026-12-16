"""Wave-2 factory strategies (card 741308db) — confirmation/trend-aware
signal logic with per-signal confidence-feature emission.

Backtest-ONLY factory-side strategies: nothing here touches the live
strategy registry or any live-trading path (card prohibition).  Each
strategy gates entries on a CONFIRMATION indicator (never a standalone
signal) and returns a :class:`FeatureSignal` carrying the six numeric
confidence features (rsi, mfi, bb_z, bandwidth_pct, htf_trend_score,
killzone_flag) computed by :mod:`.indicators` — the single feature
source shared with the fan-out runner.

Families (card AC1):
  * TrendAlignedKillzoneStrategy — killzone breakout gated by a
    synthetic-H1 trend score (EMA side + slope); positions only WITH trend.
  * RsiConfirmedMomentumStrategy — N-bar breakout confirmed by an RSI
    midline floor (and an overbought cap so confirmation never degenerates
    into chasing).
  * MfiConfirmedStrategy — N-bar breakout confirmed by volume-weighted
    MFI (Money Flow) in the flow direction, with an extreme cap.
  * BollingerMeanRevStrategy — fade of a band-pierce back inside the
    bands, confirmed by an RSI extreme (context filter).
  * BollingerSqueezeStrategy — bandwidth-percentile squeeze arming a
    directional breakout of the pre-squeeze range.

Geometry is FIXED per spread math (2.5-pip XAUUSD profile): SL =
clamp(1.5 × ATR14, 10, 30) pips, TP1/2/3 = 1R/2R/3R ⇒ TP1 clears the
10-pip (4 × spread) honesty floor by construction.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping

from backtest.types import MarketState, StrategySignal, TradeDirection

from forex_bot.factory.templates.indicators import (
    bandwidth_percentile_rank,
    bollinger,
    bollinger_bandwidth_series,
    compute_feature_vector,
    infer_tf_minutes,
    mfi,
    pip_size,
    rsi,
)

__all__ = [
    "BollingerMeanRevStrategy",
    "BollingerSqueezeStrategy",
    "FeatureSignal",
    "MfiConfirmedStrategy",
    "RsiConfirmedMomentumStrategy",
    "TrendAlignedKillzoneStrategy",
    "V2Config",
    "resolve_tp_rr",
]


@dataclass
class FeatureSignal(StrategySignal):
    """StrategySignal plus the six numeric confidence features."""

    features: dict[str, float] = field(default_factory=dict)


@dataclass
class V2Config:
    """Fixed geometry shared by all wave-2 factory strategies."""

    symbol: str = "XAUUSD"
    sl_atr_multiplier: float = 1.5
    hard_cap_sl_pips: float = 30.0
    min_sl_pips: float = 10.0
    # Card 12e49fc7: target = tp_rr x stop distance (take_profit_1 only;
    # take_profit_2/3 stay at 2x/3x dist).  Default 1.0 is bit-identical
    # to the pre-card geometry.
    tp_rr: float = 1.0


def resolve_tp_rr(geometry: Mapping[str, Any]) -> float:
    """Resolve the target knob from a grid geometry (card 12e49fc7).

    Precedence: the geometry's ``tp_rr`` if present, else its ``tp1_rr``
    if present, else 1.0.  A value that is not a finite number > 0 raises
    ValueError naming the field and the value.
    """
    for field_name in ("tp_rr", "tp1_rr"):
        if field_name in geometry and geometry[field_name] is not None:
            value = geometry[field_name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise ValueError(
                    f"{field_name} must be a finite number > 0, got {value!r}"
                )
            return float(value)
    return 1.0


class V2StrategyBase:
    """SL/TP/confidence + feature-emission plumbing for v2 strategies.

    ``name`` satisfies the bridge's duck-type contract (name + evaluate);
    each family sets its own identity.
    """

    config: V2Config
    name: str = "v2-strategy"

    def _signal(
        self,
        state: MarketState,
        direction: str,
        strength: float,
        features: dict[str, float],
        rationale: str,
    ) -> FeatureSignal:
        bars = state.bars
        pip = pip_size(self.config.symbol)
        atr_price = max(state.atr, 1e-9)
        sl_pips = min(
            max(atr_price * self.config.sl_atr_multiplier / pip,
                self.config.min_sl_pips),
            self.config.hard_cap_sl_pips,
        )
        dist = sl_pips * pip
        entry = bars[-1].close
        if direction == "long":
            sl = entry - dist
            tp1 = entry + self.config.tp_rr * dist
            tp2, tp3 = entry + 2 * dist, entry + 3 * dist
            td = TradeDirection.LONG
        else:
            sl = entry + dist
            tp1 = entry - self.config.tp_rr * dist
            tp2, tp3 = entry - 2 * dist, entry - 3 * dist
            td = TradeDirection.SHORT
        confidence = min(0.85, 0.55 + 0.05 * min(strength, 6.0))
        return FeatureSignal(
            direction=td,
            confidence=round(confidence, 4),
            entry_price=entry,
            stop_loss=sl,
            take_profit_1=tp1,
            take_profit_2=tp2,
            take_profit_3=tp3,
            rationale=rationale,
            features={k: float(v) for k, v in features.items()},
        )

    @staticmethod
    def _features(state: MarketState, htf_period: int = 50) -> dict[str, float]:
        return compute_feature_vector(
            state.bars,
            state.current_session,
            tf_minutes=infer_tf_minutes(state.bars),
            htf_period=htf_period,
        )

    @staticmethod
    def _break_range(bars: list, lookback: int) -> tuple[float, float]:
        """Prior ``lookback`` bars' high/low (current bar excluded)."""
        window = bars[-(lookback + 1):-1]
        return max(b.high for b in window), min(b.low for b in window)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:  # pragma: no cover
        raise NotImplementedError


class TrendAlignedKillzoneStrategy(V2StrategyBase):
    """(a) Killzone breakout gated by the synthetic-H1 trend score.

    Entry ONLY inside killzones, ONLY in the direction of the higher-TF
    trend (EMA side + slope on H1-aggregated closes); M15 data aggregates
    4:1 into synthetic H1, H1 data is its own HTF.
    """

    def __init__(
        self,
        config: V2Config,
        htf_ema_period: int = 50,
        breakout_lookback: int = 8,
    ) -> None:
        self.config = config
        self.name = "kz-trend-v2"
        self.htf_ema_period = int(htf_ema_period)
        self.breakout_lookback = int(breakout_lookback)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        features = self._features(state, htf_period=self.htf_ema_period)
        if features["killzone_flag"] != 1.0:
            return None  # killzone-bound family
        trend = features["htf_trend_score"]
        if len(bars) < self.breakout_lookback + 2:
            return None
        hi, lo = self._break_range(bars, self.breakout_lookback)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi and trend == 1:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"kz-trend long: H1 trend +{trend:.0f}, {self.breakout_lookback}-bar high break",
            )
        if close < lo and trend == -1:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"kz-trend short: H1 trend {trend:.0f}, {self.breakout_lookback}-bar low break",
            )
        return None


class RsiConfirmedMomentumStrategy(V2StrategyBase):
    """(b) N-bar breakout CONFIRMED by an RSI midline floor (RSI-14).

    Long: close breaks the prior-N high AND RSI >= floor AND RSI <= 75
    (momentum confirmed, not chased).  Short mirrored: RSI <= 100-floor
    AND RSI >= 25.  The floor axis (50/55/60) is the family's tuned axis.
    """

    def __init__(
        self,
        config: V2Config,
        rsi_long_floor: float = 55.0,
        breakout_lookback: int = 15,
        rsi_period: int = 14,
        rsi_overbought: float = 75.0,
        rsi_oversold: float = 25.0,
    ) -> None:
        self.config = config
        self.name = "rsi-mom-v2"
        self.rsi_long_floor = float(rsi_long_floor)
        self.breakout_lookback = int(breakout_lookback)
        self.rsi_period = int(rsi_period)
        self.rsi_overbought = float(rsi_overbought)
        self.rsi_oversold = float(rsi_oversold)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < self.breakout_lookback + self.rsi_period + 2:
            return None
        features = self._features(state)
        r = rsi([b.close for b in bars], self.rsi_period)
        if r is None:
            return None
        hi, lo = self._break_range(bars, self.breakout_lookback)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi and self.rsi_long_floor <= r <= self.rsi_overbought:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"rsi-mom long: {self.breakout_lookback}-bar high break, RSI {r:.1f} >= {self.rsi_long_floor:.0f}",
            )
        short_floor = 100.0 - self.rsi_long_floor
        if close < lo and short_floor >= r >= self.rsi_oversold:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"rsi-mom short: {self.breakout_lookback}-bar low break, RSI {r:.1f} <= {short_floor:.0f}",
            )
        return None


class MfiConfirmedStrategy(V2StrategyBase):
    """(c) N-bar breakout CONFIRMED by volume-weighted MFI-14.

    Long: high break AND MFI >= threshold AND MFI <= 80 (real inflow, not
    exhaustion).  Short mirrored: MFI <= 100-threshold AND >= 20.  On
    zero-volume data MFI falls back to the documented range-weighted
    pseudo-volume (see indicators.mfi).
    """

    def __init__(
        self,
        config: V2Config,
        mfi_threshold: float = 60.0,
        breakout_lookback: int = 15,
        mfi_period: int = 14,
        mfi_extreme: float = 80.0,
        mfi_extreme_low: float = 20.0,
    ) -> None:
        self.config = config
        self.name = "mfi-conf-v2"
        self.mfi_threshold = float(mfi_threshold)
        self.breakout_lookback = int(breakout_lookback)
        self.mfi_period = int(mfi_period)
        self.mfi_extreme = float(mfi_extreme)
        self.mfi_extreme_low = float(mfi_extreme_low)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < self.breakout_lookback + self.mfi_period + 2:
            return None
        features = self._features(state)
        m = mfi(bars, self.mfi_period)
        if m is None:
            return None
        hi, lo = self._break_range(bars, self.breakout_lookback)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi and self.mfi_threshold <= m <= self.mfi_extreme:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"mfi-conf long: high break, MFI {m:.1f} >= {self.mfi_threshold:.0f}",
            )
        short_threshold = 100.0 - self.mfi_threshold
        if close < lo and short_threshold >= m >= self.mfi_extreme_low:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"mfi-conf short: low break, MFI {m:.1f} <= {short_threshold:.0f}",
            )
        return None


class BollingerMeanRevStrategy(V2StrategyBase):
    """(d) Fade a Bollinger band-pierce back inside, with RSI context.

    Long: previous close BELOW the lower band, current close back ABOVE
    it, AND RSI <= 30 (oversold context).  Short mirrored (above upper,
    RSI >= 70).  The band width (2.0/2.5/3.0 sd) is the tuned axis.
    """

    def __init__(
        self,
        config: V2Config,
        bb_std: float = 2.5,
        bb_period: int = 20,
        rsi_period: int = 14,
        rsi_oversold: float = 30.0,
        rsi_overbought: float = 70.0,
    ) -> None:
        self.config = config
        self.name = "bb-meanrev-v2"
        self.bb_std = float(bb_std)
        self.bb_period = int(bb_period)
        self.rsi_period = int(rsi_period)
        self.rsi_oversold = float(rsi_oversold)
        self.rsi_overbought = float(rsi_overbought)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < self.bb_period + self.rsi_period + 3:
            return None
        features = self._features(state)
        closes = [b.close for b in bars]
        bb_now = bollinger(closes, self.bb_period, self.bb_std)
        bb_prev = bollinger(closes[:-1], self.bb_period, self.bb_std)
        r = rsi(closes, self.rsi_period)
        if bb_now is None or bb_prev is None or r is None:
            return None
        if closes[-2] < bb_prev["lower"] and closes[-1] > bb_now["lower"] and r <= self.rsi_oversold:
            return self._signal(
                state, "long", abs(bb_now["bb_z"]), features,
                f"bb-meanrev long: lower-band pierce re-entry, RSI {r:.1f} "
                f"<= {self.rsi_oversold:.0f}, bb_z {bb_now['bb_z']:.2f}",
            )
        if closes[-2] > bb_prev["upper"] and closes[-1] < bb_now["upper"] and r >= self.rsi_overbought:
            return self._signal(
                state, "short", abs(bb_now["bb_z"]), features,
                f"bb-meanrev short: upper-band pierce re-entry, RSI {r:.1f} "
                f">= {self.rsi_overbought:.0f}, bb_z {bb_now['bb_z']:.2f}",
            )
        return None


class BollingerSqueezeStrategy(V2StrategyBase):
    """(e) Bandwidth-percentile squeeze arming a range breakout.

    Squeeze: current bandwidth strictly below its ``bw_percentile``-th
    percentile over the trailing ``squeeze_lookback`` bandwidth values.
    While squeezed, a close above the prior ``breakout_lookback`` high
    fires long (below the low, short) — expansion out of compression.
    """

    def __init__(
        self,
        config: V2Config,
        bw_percentile: float = 15.0,
        squeeze_lookback: int = 100,
        breakout_lookback: int = 20,
        bb_period: int = 20,
        bb_std: float = 2.0,
    ) -> None:
        self.config = config
        self.name = "bb-squeeze-v2"
        self.bw_percentile = float(bw_percentile)
        self.squeeze_lookback = int(squeeze_lookback)
        self.breakout_lookback = int(breakout_lookback)
        self.bb_period = int(bb_period)
        self.bb_std = float(bb_std)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < self.squeeze_lookback + self.bb_period + self.breakout_lookback + 2:
            return None
        features = self._features(state)
        series = bollinger_bandwidth_series(
            bars, self.bb_period, self.bb_std, limit=self.squeeze_lookback + 2
        )
        if len(series) < self.squeeze_lookback + 1:
            return None
        # Squeeze state is the PRIOR bar's bandwidth: compression must
        # precede the expansion bar (the breakout bar itself expands the
        # bands, which would otherwise disarm the trigger).
        current_bw = series[-2]
        rank = bandwidth_percentile_rank(series[:-2], current_bw)
        if rank is None or rank >= self.bw_percentile:
            return None  # not squeezed — breakout carries no squeeze edge
        hi, lo = self._break_range(bars, self.breakout_lookback)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"bb-squeeze long: bw p{rank:.0f} <= p{self.bw_percentile:.0f}, "
                f"{self.breakout_lookback}-bar high break",
            )
        if close < lo:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"bb-squeeze short: bw p{rank:.0f} <= p{self.bw_percentile:.0f}, "
                f"{self.breakout_lookback}-bar low break",
            )
        return None
