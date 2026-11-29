"""Momentum / session-killzone template family — Killzone anchor (grid v1).

Mines the proven killzone-momentum logic in
:mod:`forex_bot.strategies.killzone_momentum` (KillzoneMomentumStrategy;
DST-aware killzones, retest-plus-rejection entry, research §A.4 tuning
incl. the ``m5_xauusd`` preset).  Two signal axes are parameterized on a
coarse grid; all geometry stays FIXED from spread math (factory spec §3.3).

Grid axes (proven coarse values only)
-------------------------------------
``breakout_lookback_bars``   6 (pre-tune default) · 8 (M5 XAUUSD preset) · 12 (H1 default)

``min_session_range_pips`` is NO LONGER GRIDDED (wave-2 hardening, card
``7be928ff``): wave-1 hygiene (card ``3d75cfd8``) measured zero
metric-vector variation across its values in 2 of 3 TF cells (the H1
effect was interaction-only with the lookback axis) — dropped as a
partial no-op to stop wasting trial budget.  It stays FROZEN at the
production default 8.0 pips (the ``KillzoneMomentumConfig`` default)
inside :meth:`build_strategy`.

Fixed geometry (2.5-pip XAUUSD measured profile, phase 0b ``d6748b27``)
-----------------------------------------------------------------------
* ``adx_threshold`` fixed at 20.0 (the proven XAUUSD M5 gate) for every TF
  so geometry stays TF-independent; the 15.0 FX-H1 value is deliberately
  not used on gold.
* Stops: ``min(1.5×ATR, 35 pips)`` with the 5-pip engine floor; targets
  1R/2R/3R ⇒ TP2 ≥ 2R clears the 4×spread (10-pip) honesty floor whenever
  SL ≥ 5 pips, and TP1 clears it whenever SL ≥ 10 pips.  Realized
  candidates below the floor die at the runner's spread gate.
* Holding period: killzone-bound intraday (entry only inside London/NY/
  overlap killzones; band ≈ 15 min–8 h on M15/M5).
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
class KillzoneMomentumGridTemplate(StrategyTemplate):
    """Bounded-grid killzone momentum template (XAUUSD wave 1)."""

    archetype_id: str = "killzone_momentum_grid_v1"
    description: str = (
        "Killzone session momentum (retest + rejection entry) — bounded "
        "2-axis coarse grid; geometry fixed from the 2.5-pip XAUUSD profile"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15", "M5")
    regime_affinity: tuple[str, ...] = (TRENDING, VOLATILE)

    #: Anchor strategy provenance (documented, not gridded).
    anchor_strategy: ClassVar[str] = (
        "forex_bot.strategies.killzone_momentum.KillzoneMomentumStrategy"
    )

    #: Fixed geometry — spread math constants (see module docstring).
    geometry: ClassVar[dict[str, Any]] = {
        "adx_threshold": 20.0,
        "atr_breakout_multiplier": 0.3,
        "atr_sl_multiplier": 1.5,
        "hard_cap_sl_pips": 35.0,
        "retest_tolerance_atr": 1.0,
        "tp1_rr": 1.0,
        "tp2_rr": 2.0,
        "tp3_rr": 3.0,
        "min_tp1_pips_floor": 10.0,  # 4 × 2.5-pip XAUUSD spread
        "expected_holding": "killzone-bound intraday (≈15 min–8 h)",
    }

    # ── StrategyTemplate primitives ──────────────────────────────────────

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        """One gridded axis; categorical choices ARE the grid bounds.

        ``min_session_range_pips`` was dropped from the grid by the
        wave-1 axis-effectiveness finding (card 7be928ff) — see the
        module docstring.
        """
        return (
            ParamSpec(
                "breakout_lookback_bars",
                ParamKind.CATEGORICAL,
                choices=(6, 8, 12),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        """Grid baseline (M5 XAUUSD preset lookback)."""
        return {"breakout_lookback_bars": 8}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        # Late-bound import (card 50e4c4cc pattern).
        from forex_bot.strategies.killzone_momentum import (  # noqa: WPS433
            KillzoneMomentumConfig,
            KillzoneMomentumStrategy,
        )

        cfg = KillzoneMomentumConfig(
            symbol=pair.upper(),
            breakout_lookback_bars=int(params["breakout_lookback_bars"]),
            # Axis-effectiveness frozen default (card 7be928ff): partial
            # no-op grid axis ``srng`` dropped; the gate stays at the
            # production 8.0.
            min_session_range_pips=float(params.get("min_session_range_pips", 8.0)),
            adx_threshold=self.geometry["adx_threshold"],
            atr_breakout_multiplier=self.geometry["atr_breakout_multiplier"],
            atr_sl_multiplier=self.geometry["atr_sl_multiplier"],
            hard_cap_sl_pips=self.geometry["hard_cap_sl_pips"],
            retest_tolerance_atr=self.geometry["retest_tolerance_atr"],
            tp1_rr=self.geometry["tp1_rr"],
            tp2_rr=self.geometry["tp2_rr"],
            tp3_rr=self.geometry["tp3_rr"],
        )
        return KillzoneMomentumStrategy(cfg)


__all__ = ["KillzoneMomentumGridTemplate"]
