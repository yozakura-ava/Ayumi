"""Mean-reversion template family — SRMR+ anchor (grid v1).

Mines the proven session-range mean-reversion logic in
:mod:`forex_bot.strategies.srmr_plus` (SRMRPlusStrategy / SRMRPlusConfig;
Optuna-tuned XAUUSD config per ``src/forex_bot/config/strategies.yaml``,
research §A.5).  The template parameterizes exactly TWO signal axes on a
coarse grid and keeps all geometry FIXED from spread math — no new signal
logic is invented (factory spec §3.3).

Grid axes (proven coarse values only)
-------------------------------------
``entry_near_extreme_pips``  5.0 (tighter exhaustion) · 8.0 (tuned default) · 12.0 (looser)

``session_range_min_pips`` is NO LONGER GRIDDED (wave-2 hardening, card
``7be928ff``): wave-1 hygiene (card ``3d75cfd8``) measured zero
metric-vector variation across all three of its values in all three TF
cells — a fully no-op axis, rejected by the axis-effectiveness rule.
It stays FROZEN at the production default 10.0 pips (the
``SRMRPlusConfig`` default) inside :meth:`build_strategy`.

Fixed geometry (2.5-pip XAUUSD measured profile, phase 0b ``d6748b27``)
-----------------------------------------------------------------------
* RSI gates 30/70 and ``adx_max_threshold`` 20.0 — tuned values, held fixed.
* ``tp1_rr = 1.5`` (raised from 1.0 specifically to pass the pipeline's
  min-risk-reward gate).  With the SRMR+ stop model (``min(1.5×ATR, 18
  pips)``, 5-pip engine floor) TP1 lands ≥ 10 pips in the median regime —
  the 4×spread honesty floor (4 × 2.5 pips); realized candidates below the
  floor die at the runner's spread gate.
* Holding period: intraday by construction (session-range logic exits
  positions within the trading session; band ≈ 1–8 bars on M15, up to
  a session on H1).
* ``symbol`` is wired from the bridge ``pair`` argument — the template
  honors per-symbol pip resolution (SFA-2 gap closed at template level).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from forex_bot.factory.template import (
    CHOPPY,
    QUIET,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)


@dataclass(frozen=True)
class SrmrPlusGridTemplate(StrategyTemplate):
    """Bounded-grid SRMR+ mean-reversion template (XAUUSD wave 1)."""

    archetype_id: str = "srmr_plus_grid_v1"
    description: str = (
        "Session-range mean reversion (SRMR+ anchor) — bounded 2-axis coarse "
        "grid; geometry fixed from the 2.5-pip XAUUSD spread profile"
    )
    default_pairs: tuple[str, ...] = ("XAUUSD",)
    default_timeframes: tuple[str, ...] = ("H1", "M15", "M5")
    regime_affinity: tuple[str, ...] = (QUIET, CHOPPY)

    #: Anchor strategy provenance (documented, not gridded).
    anchor_strategy: ClassVar[str] = "forex_bot.strategies.srmr_plus.SRMRPlusStrategy"

    #: Fixed geometry — spread math constants (see module docstring).
    geometry: ClassVar[dict[str, Any]] = {
        "rsi_long_level": 30.0,
        "rsi_short_level": 70.0,
        "adx_max_threshold": 20.0,
        "hard_cap_sl_pips": 18.0,
        "tp1_rr": 1.5,
        "tp2_rr": 1.5,
        "atr_period": 14,
        "min_tp1_pips_floor": 10.0,  # 4 × 2.5-pip XAUUSD spread
        "expected_holding": "intraday session-bounded",
    }

    # ── StrategyTemplate primitives ──────────────────────────────────────

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        """One gridded axis; categorical choices ARE the grid bounds.

        ``session_range_min_pips`` was dropped from the grid by the
        wave-1 axis-effectiveness finding (card 7be928ff) — see the
        module docstring.
        """
        return (
            ParamSpec(
                "entry_near_extreme_pips",
                ParamKind.CATEGORICAL,
                choices=(5.0, 8.0, 12.0),
            ),
        )

    def default_params(self) -> dict[str, Any]:
        """Grid baseline (the tuned production value)."""
        return {"entry_near_extreme_pips": 8.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        # Late-bound import (card 50e4c4cc pattern): keeps
        # ``import forex_bot.factory`` cheap and shim-independent.
        from forex_bot.strategies.srmr_plus import (  # noqa: WPS433
            SRMRPlusConfig,
            SRMRPlusStrategy,
        )

        cfg = SRMRPlusConfig(
            symbol=pair.upper(),
            # Axis-effectiveness frozen default (card 7be928ff): no-op grid
            # axis ``srmr`` dropped; the gate stays at the production 10.0.
            session_range_min_pips=float(params.get("session_range_min_pips", 10.0)),
            entry_near_extreme_pips=float(params["entry_near_extreme_pips"]),
            rsi_long_level=self.geometry["rsi_long_level"],
            rsi_short_level=self.geometry["rsi_short_level"],
            adx_max_threshold=self.geometry["adx_max_threshold"],
            hard_cap_sl_pips=self.geometry["hard_cap_sl_pips"],
            tp1_rr=self.geometry["tp1_rr"],
            tp2_rr=self.geometry["tp2_rr"],
        )
        return SRMRPlusStrategy(cfg)


__all__ = ["SrmrPlusGridTemplate"]
