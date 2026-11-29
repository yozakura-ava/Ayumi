"""Volatility-breakout template family — Donchian+ATR v2 anchor (grid v1).

Mines the proven volatility-breakout logic in
:mod:`forex_bot.strategies.donchian_atr_trend_v2` (DonchianATRTrendV2Strategy;
Donchian breakout + ADX/EMA/vol-expansion confirmation + ATR trailing stop;
research candidate B.1, "best on XAUUSD M15").  Two signal axes are
parameterized on a coarse grid; all geometry stays FIXED from spread math
(factory spec §3.3).

Grid axes (proven coarse values only)
-------------------------------------
``donchian_period``  20 (XAUUSD M15 tuned default) · 30 (FX confirmation preset) · 40 (slower)
``adx_threshold``    20.0 (gold default) · 25.0 (FX preset) · 30.0 (strict trend gate)

Fixed geometry (2.5-pip XAUUSD measured profile, phase 0b ``d6748b27``)
-----------------------------------------------------------------------
* Trailing stop ``2.5×ATR`` with ``hard_cap_sl_pips`` 50 (gold flash-event
  cap) — both proven values, held fixed.
* Partial exits 1R/2R/3R with 5-bar cooldown; trailing-stop families reach
  their honesty floor through the trail: realized candidates whose exit
  distances sit under the 4×spread (10-pip) floor die at the runner's
  spread gate.
* Holding period: swing-by-trail (band ≈ hours–2 days on M15, up to ~5
  sessions on H1).
* ``symbol`` wired from the bridge ``pair`` argument.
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


@dataclass(frozen=True)
class DonchianBreakoutGridTemplate(StrategyTemplate):
    """Bounded-grid Donchian volatility-breakout template (XAUUSD wave 1)."""

    archetype_id: str = "donchian_breakout_grid_v1"
    description: str = (
        "Donchian breakout + ATR trailing stop (v2 anchor) — bounded 2-axis "
        "coarse grid; geometry fixed from the 2.5-pip XAUUSD spread profile"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15", "M5")
    regime_affinity: tuple[str, ...] = (VOLATILE, TRENDING)

    #: Anchor strategy provenance (documented, not gridded).
    anchor_strategy: ClassVar[str] = (
        "forex_bot.strategies.donchian_atr_trend_v2.DonchianATRTrendV2Strategy"
    )

    #: Fixed geometry — spread math constants (see module docstring).
    geometry: ClassVar[dict[str, Any]] = {
        "atr_period": 14,
        "atr_trail_multiplier": 2.5,
        "hard_cap_sl_pips": 50.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "cooldown_bars": 5,
        "min_confidence": 0.45,
        "min_tp1_pips_floor": 10.0,  # 4 × 2.5-pip XAUUSD spread
        "expected_holding": "trail-based swing (hours–2 days M15)",
    }

    # ── StrategyTemplate primitives ──────────────────────────────────────

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        """Two coarse axes; categorical choices ARE the grid bounds."""
        return (
            ParamSpec(
                "donchian_period",
                ParamKind.CATEGORICAL,
                choices=(20, 30, 40),
            ),
            ParamSpec(
                "adx_threshold",
                ParamKind.CATEGORICAL,
                choices=(20.0, 25.0, 30.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        """Grid baseline (the XAUUSD M15 tuned preset)."""
        return {"donchian_period": 20, "adx_threshold": 20.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        # Late-bound import (card 50e4c4cc pattern).
        from forex_bot.strategies.donchian_atr_trend_v2 import (  # noqa: WPS433
            DonchianATRConfig,
            DonchianATRTrendV2Strategy,
        )

        cfg = DonchianATRConfig(
            symbol=pair.upper(),
            donchian_period=int(params["donchian_period"]),
            adx_threshold=float(params["adx_threshold"]),
            atr_trail_multiplier=self.geometry["atr_trail_multiplier"],
            hard_cap_sl_pips=self.geometry["hard_cap_sl_pips"],
            tp1_rr=self.geometry["tp1_rr"],
            tp2_rr=self.geometry["tp2_rr"],
            tp3_rr=self.geometry["tp3_rr"],
            cooldown_bars=self.geometry["cooldown_bars"],
            min_confidence=self.geometry["min_confidence"],
        )
        return DonchianATRTrendV2Strategy(cfg)


__all__ = ["DonchianBreakoutGridTemplate"]
