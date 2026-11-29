"""Wave-6 family: fade of an ATR-multiple extension beyond the NY
opening range (session-field gated).

Card 81c75486 (factory family-diversification wave 1), council-ranked
family ``session-ny-fade``.  Backtest-ONLY factory code — nothing here
touches the live strategy registry or any live-trading path.

Signal shape (distinct by construction)
---------------------------------------
* Opening-range FADE: the gate is ``MarketState.current_session`` in
  {NY_AM, NY_PM} — the field the harness populates per bar (card
  73cd78cd).  No local UTC clock window is computed anywhere here.
* The opening range is the first ``opening_range_bars`` bars of the
  contiguous NY run; a close EXTENDED beyond the range by at least
  ``fade_atr_multiple`` x ATR-14 is faded back toward the range
  (short above, long below) — the opposite response to an opening-range
  breakout (wave-6 ``session-london-bo`` enters WITH the break, no
  extension requirement), and nothing like the dead ``lbo`` shape
  (Asian-range break + retest on a fixed clock window).
* Stateless evaluation follows the factory convention: every post-range
  bar re-arms the fade.  Emission is M15-only (NY bucket too thin on H1).

Calibration is in-sample-only: emission references the walk-forward
window COUNT for trial-budget math and nothing else; frozen evaluation
windows live in run_config.json and are never named here.
Pip-denominated geometry resolves exclusively through
``indicators.PIP_SIZES`` (USDJPY 0.01 — lesson 412d4fa3).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from backtest.types import MarketState, SessionType
from forex_bot.factory.template import (
    CHOPPY,
    QUIET,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.templates.session_breakout_london import (
    contiguous_session_run,
)
from forex_bot.factory.templates.strategies_v2 import (
    FeatureSignal,
    V2Config,
    V2StrategyBase,
)


class NyOpeningRangeFadeStrategy(V2StrategyBase):
    """Fade an ATR-multiple extension beyond the NY opening range.

    Short: close >= range high + ``fade_atr_multiple`` x ATR.  Long
    mirrored.  Only while the session field is NY_AM/NY_PM and the
    range is complete.
    """

    SESSIONS: frozenset = frozenset({SessionType.NY_AM, SessionType.NY_PM})

    def __init__(self, config: V2Config, fade_atr_multiple: float = 1.0,
                 opening_range_bars: int = 3) -> None:
        self.config = config
        self.name = "session-ny-fade-v6"
        self.fade_atr_multiple = float(fade_atr_multiple)
        self.opening_range_bars = int(opening_range_bars)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        # Session gate reads the FIELD (harness-populated), never a clock.
        if state.current_session not in self.SESSIONS:
            return None
        bars = state.bars
        n = self.opening_range_bars
        if len(bars) < n + 2:
            return None
        run = contiguous_session_run(bars, self.SESSIONS)
        if len(run) <= n:
            return None  # opening range still forming
        opening = run[-n:]  # newest-first list: last n entries are the OLDEST bars
        or_high = max(b.high for b in opening)
        or_low = min(b.low for b in opening)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        band = self.fade_atr_multiple * atr
        features = self._features(state)
        if close >= or_high + band:
            return self._signal(
                state, "short", (close - or_high) / atr, features,
                f"ny-fade short: extension {close - or_high:.5g} >= "
                f"{self.fade_atr_multiple:.2f} x ATR above NY opening range high",
            )
        if close <= or_low - band:
            return self._signal(
                state, "long", (or_low - close) / atr, features,
                f"ny-fade long: extension {or_low - close:.5g} >= "
                f"{self.fade_atr_multiple:.2f} x ATR below NY opening range low",
            )
        return None


@dataclass(frozen=True)
class NyOpeningRangeFadeGridTemplate(StrategyTemplate):
    """NY opening-range fade template (wave-6 family session-ny-fade)."""

    archetype_id: str = "session_ny_fade_grid_v6"
    description: str = (
        "Fade an ATR-multiple extension beyond the New York opening "
        "range — session gate reads MarketState.current_session"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("M15",)
    regime_affinity: tuple[str, ...] = (QUIET, CHOPPY)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.session_fade_ny.NyOpeningRangeFadeStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "opening_range_bars": 3,
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "session-bound intraday reversion",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "fade_atr_multiple",
                ParamKind.CATEGORICAL,
                choices=(0.5, 1.0, 1.5),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"fade_atr_multiple": 1.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return NyOpeningRangeFadeStrategy(
            V2Config(
                symbol=pair.upper(),
                sl_atr_multiplier=float(self.geometry["sl_atr_multiplier"]),
                hard_cap_sl_pips=float(self.geometry["hard_cap_sl_pips"]),
                min_sl_pips=float(self.geometry["min_sl_pips"]),
            ),
            fade_atr_multiple=float(params["fade_atr_multiple"]),
            opening_range_bars=int(self.geometry["opening_range_bars"]),
        )


__all__ = ["NyOpeningRangeFadeGridTemplate", "NyOpeningRangeFadeStrategy"]
