"""Wave-6 family: London opening-range breakout (session-field gated).

Card 81c75486 (factory family-diversification wave 1), council-ranked
family ``session-london-bo``.  Backtest-ONLY factory code — nothing here
touches the live strategy registry or any live-trading path.

Signal shape (distinct by construction)
---------------------------------------
* Session-anchored opening range: the gate is ``MarketState.current_session``
  == LONDON — the field the tournament harness populates per bar from
  ``backtest.types.determine_session`` (card 73cd78cd).  No local UTC
  wall-clock window is computed anywhere in this module.
* The opening range is the first ``opening_range_bars`` bars of the
  CONTIGUOUS LONDON bar run ending at the current bar; a close beyond
  the range high/low (range complete, current bar outside the range)
  is the trigger.  Session-local anchor — NOT the prior Asian range
  with a break+retest entry (dead ``lbo`` shape: LondonBreakoutRetest).
  Stateless evaluation follows the factory convention: every post-range
  bar re-arms the break.
* Emission is M15-only: the 4-hour London bucket is too thin on H1 for
  a meaningful opening range.

Calibration is in-sample-only: emission references the walk-forward
window COUNT for trial-budget math and nothing else; frozen evaluation
windows live in run_config.json and are never named here.
Pip-denominated geometry resolves exclusively through
``indicators.PIP_SIZES`` (USDJPY 0.01 — lesson 412d4fa3).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from backtest.types import MarketState, SessionType, determine_session
from forex_bot.factory.template import (
    TRENDING,
    VOLATILE,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.templates.indicators import infer_tf_minutes
from forex_bot.factory.templates.strategies_v2 import (
    FeatureSignal,
    V2Config,
    V2StrategyBase,
)

#: Contiguity guard when walking a session run backwards: a gap larger
#: than 4x the median bar spacing (weekend roll, data hole) ends the run.
_GAP_LIMIT_FACTOR = 4


def contiguous_session_run(bars: list, session_types: frozenset) -> list:
    """Newest-first run of bars belonging to ``session_types``.

    Walks back from the last bar while ``backtest.types.determine_session``
    (the same hour buckets the harness populates ``MarketState.current_session``
    from) stays inside ``session_types`` AND bar spacing stays contiguous.
    Capped at 200 bars to bound per-evaluate cost.
    """
    if not bars:
        return []
    gap_limit_min = _GAP_LIMIT_FACTOR * infer_tf_minutes(bars)
    run = [bars[-1]]
    for i in range(len(bars) - 2, -1, -1):
        prev = bars[i]
        cur = run[-1]
        if determine_session(prev.time) not in session_types:
            break
        delta_min = (cur.time - prev.time).total_seconds() / 60.0
        if delta_min <= 0 or delta_min > gap_limit_min:
            break
        run.append(prev)
        if len(run) >= 200:
            break
    return run


class LondonOpeningRangeBreakoutStrategy(V2StrategyBase):
    """Break of the London session opening range (current_session gate).

    Opens the range from the first ``opening_range_bars`` bars of the
    contiguous LONDON run; long on a close above the range high, short
    on a close below the range low.  No signal while the range is still
    forming or outside the LONDON session field.
    """

    SESSIONS: frozenset = frozenset({SessionType.LONDON})

    def __init__(self, config: V2Config, opening_range_bars: int = 4) -> None:
        self.config = config
        self.name = "session-london-bo-v6"
        self.opening_range_bars = int(opening_range_bars)

    def evaluate(self, state: MarketState) -> FeatureSignal | None:
        # Session gate reads the FIELD (harness-populated), never a clock.
        if state.current_session != SessionType.LONDON:
            return None
        bars = state.bars
        n = self.opening_range_bars
        if len(bars) < n + 2:
            return None
        run = contiguous_session_run(bars, self.SESSIONS)
        if len(run) <= n:
            return None  # opening range still forming (current bar inside it)
        opening = run[-n:]  # newest-first list: last n entries are the OLDEST bars
        or_high = max(b.high for b in opening)
        or_low = min(b.low for b in opening)
        close = bars[-1].close
        atr = max(state.atr, 1e-9)
        features = self._features(state)
        if close > or_high:
            return self._signal(
                state, "long", (close - or_high) / atr, features,
                f"london-bo long: {n}-bar London opening-range high break",
            )
        if close < or_low:
            return self._signal(
                state, "short", (or_low - close) / atr, features,
                f"london-bo short: {n}-bar London opening-range low break",
            )
        return None


@dataclass(frozen=True)
class LondonOpeningRangeGridTemplate(StrategyTemplate):
    """London opening-range breakout template (wave-6 session-london-bo)."""

    archetype_id: str = "session_london_bo_grid_v6"
    description: str = (
        "London session opening-range breakout — session gate reads "
        "MarketState.current_session; range breaks arm direction"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("M15",)
    regime_affinity: tuple[str, ...] = (TRENDING, VOLATILE)

    anchor_strategy: ClassVar[str] = (
        "forex_bot.factory.templates.session_breakout_london."
        "LondonOpeningRangeBreakoutStrategy"
    )

    geometry: ClassVar[dict[str, Any]] = {
        "sl_atr_multiplier": 1.5,
        "hard_cap_sl_pips": 30.0,
        "min_sl_pips": 10.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,
        "expected_holding": "session-bound intraday",
    }

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec(
                "opening_range_bars",
                ParamKind.CATEGORICAL,
                choices=(3, 4, 6),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        return {"opening_range_bars": 4}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return LondonOpeningRangeBreakoutStrategy(
            V2Config(
                symbol=pair.upper(),
                sl_atr_multiplier=float(self.geometry["sl_atr_multiplier"]),
                hard_cap_sl_pips=float(self.geometry["hard_cap_sl_pips"]),
                min_sl_pips=float(self.geometry["min_sl_pips"]),
            ),
            opening_range_bars=int(params["opening_range_bars"]),
        )


__all__ = [
    "LondonOpeningRangeBreakoutStrategy",
    "LondonOpeningRangeGridTemplate",
    "contiguous_session_run",
]
