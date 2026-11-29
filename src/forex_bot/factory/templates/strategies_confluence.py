"""Wave-5 confluence strategies — 2-3 factor combinations (owner directive).

Backtest-ONLY factory-side strategies (same prohibition as strategies_v2:
nothing here touches the live registry or any live-trading path).  Each
strategy combines a PRIMARY trigger with CONFIRMATION factors:

Families:
  * KillzoneAdxConfluenceStrategy   — killzone N-bar breakout confirmed
    by an ADX trend-strength floor (killzone + ADX filter).
  * DonchianRsiRegimeStrategy       — Donchian channel breakout gated by
    an RSI regime floor (Donchian + RSI regime).
  * SqueezeVolumeConfluenceStrategy — bandwidth-percentile squeeze
    breakout confirmed by MFI flow in the direction (squeeze + volume).

Every signal emits the six standard confidence features (same
:mod:`.indicators` source as wave-2) plus the family's factor readings
in the rationale.  Geometry is FIXED per the 2.5-pip XAUUSD spread
profile: SL = clamp(1.5 × ATR14, 10, 30) pips, TP 1R/2R/3R.
"""

from __future__ import annotations

from forex_bot.factory.templates.indicators import (
    adx,
    bandwidth_percentile_rank,
    bollinger_bandwidth_series,
    mfi,
    rsi,
)
from forex_bot.factory.templates.strategies_v2 import (
    FeatureSignal,
    V2Config,
    V2StrategyBase,
)

__all__ = [
    "DonchianRsiRegimeStrategy",
    "KillzoneAdxConfluenceStrategy",
    "SqueezeVolumeConfluenceStrategy",
]


class KillzoneAdxConfluenceStrategy(V2StrategyBase):
    """Killzone breakout AND'd with an ADX trend-strength floor.

    Entry ONLY inside killzones (killzone_flag), ONLY on a close beyond
    the prior ``breakout_lookback`` range, ONLY when ADX-14 >=
    ``adx_threshold`` (trend has strength — filters chop-zone fakeouts).
    """

    def __init__(
        self,
        config: V2Config,
        adx_threshold: float = 22.0,
        breakout_lookback: int = 8,
        adx_period: int = 14,
    ) -> None:
        self.config = config
        self.name = "kz-adx-v5"
        self.adx_threshold = float(adx_threshold)
        self.breakout_lookback = int(breakout_lookback)
        self.adx_period = int(adx_period)

    def evaluate(self, state) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < max(self.breakout_lookback, self.adx_period * 2 + 2) + 2:
            return None
        features = self._features(state)
        if features["killzone_flag"] != 1.0:
            return None
        a = adx(bars, self.adx_period)
        if a is None or a < self.adx_threshold:
            return None
        hi, lo = self._break_range(bars, self.breakout_lookback)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"kz-adx long: killzone, {self.breakout_lookback}-bar high break, "
                f"ADX {a:.1f} >= {self.adx_threshold:.0f}",
            )
        if close < lo:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"kz-adx short: killzone, {self.breakout_lookback}-bar low break, "
                f"ADX {a:.1f} >= {self.adx_threshold:.0f}",
            )
        return None


class DonchianRsiRegimeStrategy(V2StrategyBase):
    """Donchian channel breakout gated by an RSI regime floor.

    Long: close breaks the prior ``donchian_period``-bar high AND
    RSI-14 >= ``rsi_regime_floor`` (bull regime) AND RSI <= 80.  Short
    mirrored with floor (100 - floor) and RSI >= 20.  The Donchian mid
    line is NOT a stop — geometry stays the fixed 1.5×ATR clamp.
    """

    def __init__(
        self,
        config: V2Config,
        donchian_period: int = 24,
        rsi_regime_floor: float = 52.0,
        rsi_period: int = 14,
    ) -> None:
        self.config = config
        self.name = "dc-rsi-v5"
        self.donchian_period = int(donchian_period)
        self.rsi_regime_floor = float(rsi_regime_floor)
        self.rsi_period = int(rsi_period)

    def evaluate(self, state) -> FeatureSignal | None:
        bars = state.bars
        if len(bars) < self.donchian_period + self.rsi_period + 3:
            return None
        features = self._features(state)
        r = rsi([b.close for b in bars], self.rsi_period)
        if r is None:
            return None
        hi, lo = self._break_range(bars, self.donchian_period)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi and self.rsi_regime_floor <= r <= 80.0:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"dc-rsi long: {self.donchian_period}-bar Donchian high break, "
                f"RSI {r:.1f} >= {self.rsi_regime_floor:.0f}",
            )
        short_floor = 100.0 - self.rsi_regime_floor
        if close < lo and short_floor >= r >= 20.0:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"dc-rsi short: {self.donchian_period}-bar Donchian low break, "
                f"RSI {r:.1f} <= {short_floor:.0f}",
            )
        return None


class SqueezeVolumeConfluenceStrategy(V2StrategyBase):
    """Squeeze breakout confirmed by MFI flow direction (squeeze+volume).

    Squeeze arm identical to BollingerSqueezeStrategy (prior-bar
    bandwidth below its ``bw_percentile``-th percentile).  Breakout
    direction must ALSO carry volume flow: long needs MFI-14 >=
    ``mfi_floor``, short needs MFI <= 100 - ``mfi_floor``.
    """

    def __init__(
        self,
        config: V2Config,
        bw_percentile: float = 15.0,
        mfi_floor: float = 55.0,
        squeeze_lookback: int = 100,
        breakout_lookback: int = 20,
        bb_period: int = 20,
        bb_std: float = 2.0,
        mfi_period: int = 14,
    ) -> None:
        self.config = config
        self.name = "sq-vol-v5"
        self.bw_percentile = float(bw_percentile)
        self.mfi_floor = float(mfi_floor)
        self.squeeze_lookback = int(squeeze_lookback)
        self.breakout_lookback = int(breakout_lookback)
        self.bb_period = int(bb_period)
        self.bb_std = float(bb_std)
        self.mfi_period = int(mfi_period)

    def evaluate(self, state) -> FeatureSignal | None:
        bars = state.bars
        min_len = max(
            self.squeeze_lookback + self.bb_period + 2,
            self.breakout_lookback + self.mfi_period + 2,
        )
        if len(bars) < min_len:
            return None
        features = self._features(state)
        series = bollinger_bandwidth_series(
            bars, self.bb_period, self.bb_std, limit=self.squeeze_lookback + 2
        )
        if len(series) < self.squeeze_lookback + 1:
            return None
        current_bw = series[-2]
        rank = bandwidth_percentile_rank(series[:-2], current_bw)
        if rank is None or rank >= self.bw_percentile:
            return None
        m = mfi(bars, self.mfi_period)
        if m is None:
            return None
        hi, lo = self._break_range(bars, self.breakout_lookback)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        if close > hi and m >= self.mfi_floor:
            return self._signal(
                state, "long", (close - hi) / atr, features,
                f"sq-vol long: bw p{rank:.0f} <= p{self.bw_percentile:.0f}, "
                f"{self.breakout_lookback}-bar high break, MFI {m:.1f} >= {self.mfi_floor:.0f}",
            )
        if close < lo and m <= 100.0 - self.mfi_floor:
            return self._signal(
                state, "short", (lo - close) / atr, features,
                f"sq-vol short: bw p{rank:.0f} <= p{self.bw_percentile:.0f}, "
                f"{self.breakout_lookback}-bar low break, MFI {m:.1f} <= {100.0 - self.mfi_floor:.0f}",
            )
        return None
