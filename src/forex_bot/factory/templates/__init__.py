"""Strategy Factory templates.

SFA-3 shipped the registry-backed pass-through template; sprint
2026-10-26 strategy-production phase 1 (card 6fd20ef4) adds the
**grid-v1 template library** — three parameterized families mined from
proven archetypes.  Wave 2 (cards 7be928ff + 741308db) hardens the grid
and adds the **template-library v2** confirmation/trend-aware families,
each emitting the six numeric confidence features per signal:

* :class:`SrmrPlusGridTemplate` — session-range mean reversion (SRMR+ anchor)
* :class:`KillzoneMomentumGridTemplate` — session-killzone momentum
* :class:`DonchianBreakoutGridTemplate` — Donchian+ATR volatility breakout
* :class:`KillzoneTrendGridTemplate` — HTF-trend-gated killzone momentum (v2)
* :class:`RsiMomentumGridTemplate` — RSI-14-confirmed breakout momentum (v2)
* :class:`MfiConfirmationGridTemplate` — volume-weighted MFI confirmation (v2)
* :class:`BollingerMeanRevGridTemplate` — band-pierce fade with RSI context (v2)
* :class:`BollingerSqueezeGridTemplate` — bandwidth-percentile squeeze breakout (v2)
* :func:`build_candidate_catalog` — the exact bounded candidate list
  (grid v3: 56 XAUUSD candidates; v1 families on H1/M15/M5 with M5
  admission-gated per card a0165343; v2 families on H1/M15 only)
* :func:`default_template_registry` — registry pre-loaded with all eight
  families
"""
from __future__ import annotations

from forex_bot.factory.templates.bollinger_meanrev import BollingerMeanRevGridTemplate
from forex_bot.factory.templates.bollinger_squeeze import BollingerSqueezeGridTemplate
from forex_bot.factory.templates.catalog import (
    CandidateSpec,
    build_candidate_catalog,
    default_template_registry,
)
from forex_bot.factory.templates.killzone_trend import KillzoneTrendGridTemplate
from forex_bot.factory.templates.mean_reversion import SrmrPlusGridTemplate
from forex_bot.factory.templates.mfi_confirmation import MfiConfirmationGridTemplate
from forex_bot.factory.templates.momentum_killzone import KillzoneMomentumGridTemplate
from forex_bot.factory.templates.registry_template import RegistryBackedTemplate
from forex_bot.factory.templates.rsi_momentum import RsiMomentumGridTemplate
from forex_bot.factory.templates.volatility_breakout import DonchianBreakoutGridTemplate

__all__ = [
    "BollingerMeanRevGridTemplate",
    "BollingerSqueezeGridTemplate",
    "CandidateSpec",
    "DonchianBreakoutGridTemplate",
    "KillzoneMomentumGridTemplate",
    "KillzoneTrendGridTemplate",
    "MfiConfirmationGridTemplate",
    "RegistryBackedTemplate",
    "RsiMomentumGridTemplate",
    "SrmrPlusGridTemplate",
    "build_candidate_catalog",
    "default_template_registry",
]
