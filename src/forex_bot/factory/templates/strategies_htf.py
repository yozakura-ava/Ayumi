"""HTF-alignment confluence strategies — wave-7 generation batch
(card 48006252, family F-mvf18-001 + F-mvf19-001).

Backtest-ONLY factory-side strategies (same prohibition as
strategies_confluence: nothing here touches the live registry or any
live-trading path).  Each adds an HTF-trend ALIGNMENT gate on top of a
validated wave-5 confluence baseline, per the screening finding that on
XAUUSD M15 aligned entries beat counter-trend entries by ~+0.15..0.21R
across both kz-adx and dc-rsi baselines and both halves of the data
(F-mvf18-001, temporal stability F-mvf19-001).

Alignment gate: ``indicators.htf_trend_score`` (EMA side + slope on
H1-aggregated closes; +1 above a rising EMA, -1 below a falling EMA, 0
warmup/neutral → stand down) must equal the breakout direction.  The
``htf_ema_period`` axis (30/50/80) is the family's tuned axis; the
baseline factors (ADX floor / RSI regime floor) stay FIXED at their
wave-5 defaults — one honestly-binding new axis per family plus the
baseline axis, mirroring the wave-5 grid honesty stance.
"""

from __future__ import annotations

from forex_bot.factory.templates.indicators import adx, rsi
from forex_bot.factory.templates.strategies_v2 import (
    FeatureSignal,
    V2Config,
    V2StrategyBase,
)

__all__ = [
    "DonchianRsiHtfAlignedStrategy",
    "KillzoneAdxHtfAlignedStrategy",
]


class KillzoneAdxHtfAlignedStrategy(V2StrategyBase):
    """Killzone+ADX breakout (kz-adx baseline) AND HTF-trend alignment.

    Entry ONLY inside killzones, ONLY on a close beyond the prior
    ``breakout_lookback`` range, ONLY when ADX-14 >= ``adx_threshold``,
    and ONLY in the direction of the synthetic-H1 trend score built from
    ``htf_ema_period`` (long needs +1, short needs -1).
    """

    def __init__(
        self,
        config: V2Config,
        adx_threshold: float = 23.0,
        breakout_lookback: int = 8,
        adx_period: int = 14,
        htf_ema_period: int = 50,
    ) -> None:
        self.config = config
        self.name = "kz-adx-htf-v7"
        self.adx_threshold = float(adx_threshold)
        self.breakout_lookback = int(breakout_lookback)
        self.adx_period = int(adx_period)
        self.htf_ema_period = int(htf_ema_period)

    def evaluate(self, state) -> FeatureSignal | None:
        bars = state.bars
        min_len = max(
            self.breakout_lookback,
            self.adx_period * 2 + 2,
            (60 // max(1, _tf_minutes(bars))) * (self.htf_ema_period + 2),
        ) + 2
        if len(bars) < min_len:
            return None
        features = self._features(state, htf_period=self.htf_ema_period)
        if features["killzone_flag"] != 1.0:
            return None
        trend = features["htf_trend_score"]
        if trend == 0:
            return None
        a = adx(bars, self.adx_period)
        if a is None or a < self.adx_threshold:
            return None
        hi, lo = self._break_range(bars, self.breakout_lookback)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi and trend == 1:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"kz-adx-htf long: killzone, {self.breakout_lookback}-bar high break, "
                f"ADX {a:.1f} >= {self.adx_threshold:.0f}, H1 EMA{self.htf_ema_period} aligned +",
            )
        if close < lo and trend == -1:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"kz-adx-htf short: killzone, {self.breakout_lookback}-bar low break, "
                f"ADX {a:.1f} >= {self.adx_threshold:.0f}, H1 EMA{self.htf_ema_period} aligned -",
            )
        return None


class DonchianRsiHtfAlignedStrategy(V2StrategyBase):
    """Donchian+RSI-regime breakout (dc-rsi baseline) AND HTF alignment.

    Long: close breaks the prior ``donchian_period``-bar high, RSI-14 in
    the bull regime band, AND the synthetic-H1 trend score (built from
    ``htf_ema_period``) is +1.  Short mirrored.
    """

    def __init__(
        self,
        config: V2Config,
        donchian_period: int = 26,
        rsi_regime_floor: float = 52.0,
        rsi_period: int = 14,
        htf_ema_period: int = 50,
    ) -> None:
        self.config = config
        self.name = "dc-rsi-htf-v7"
        self.donchian_period = int(donchian_period)
        self.rsi_regime_floor = float(rsi_regime_floor)
        self.rsi_period = int(rsi_period)
        self.htf_ema_period = int(htf_ema_period)

    def evaluate(self, state) -> FeatureSignal | None:
        bars = state.bars
        min_len = max(
            self.donchian_period + self.rsi_period + 3,
            (60 // max(1, _tf_minutes(bars))) * (self.htf_ema_period + 2),
        )
        if len(bars) < min_len:
            return None
        features = self._features(state, htf_period=self.htf_ema_period)
        trend = features["htf_trend_score"]
        if trend == 0:
            return None
        r = rsi([b.close for b in bars], self.rsi_period)
        if r is None:
            return None
        hi, lo = self._break_range(bars, self.donchian_period)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi and trend == 1 and self.rsi_regime_floor <= r <= 80.0:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"dc-rsi-htf long: {self.donchian_period}-bar Donchian high break, "
                f"RSI {r:.1f} >= {self.rsi_regime_floor:.0f}, H1 EMA{self.htf_ema_period} aligned +",
            )
        short_floor = 100.0 - self.rsi_regime_floor
        if close < lo and trend == -1 and short_floor >= r >= 20.0:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"dc-rsi-htf short: {self.donchian_period}-bar Donchian low break, "
                f"RSI {r:.1f} <= {short_floor:.0f}, H1 EMA{self.htf_ema_period} aligned -",
            )
        return None


def _tf_minutes(bars) -> int:
    from forex_bot.factory.templates.indicators import infer_tf_minutes

    try:
        return infer_tf_minutes(bars)
    except Exception:  # noqa: BLE001 — degenerate bar list; caller length-gates anyway
        return 15
