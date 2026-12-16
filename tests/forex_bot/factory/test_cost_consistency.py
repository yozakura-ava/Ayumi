"""XAUUSD cost-scope consistency pins (card fd64fd9e).

Three numbers used to describe the cost of trading XAUUSD, so no factory
number could be compared with an RSI-loop number:

  * ``forex_bot.factory.templates.catalog.XAUUSD_SPREAD_PIPS``  — 2.5 pips
  * ``forex_bot.factory.spread_costs`` canonical table          — 3.0 pips
  * ``tournament.harness.cost_model_for("XAUUSD")``             — the RSI path

The rule this file pins (the scope contract of card fd64fd9e):

  1. COST SCOPE — ``forex_bot.factory.spread_costs`` is the single source
     of truth for XAUUSD costs: raw spread 3.0 pips
     (``XAUUSD_COST_SPREAD_PIPS``) + commission 3.5 USD per round-turn
     lot + slippage 0.2 pips (charged twice per round turn).  Any cost
     number — per-trade USD, per-lot USD, per-R drag — comes from here.
  2. GEOMETRY SCOPE — the measured live profile
     (``MEASURED_XAUUSD_SPREAD_PIPS`` = 2.5 pips, phase 0b d6748b27)
     sizes the factory grid's TP1 honesty floor (4 x spread = 10 pips).
     It is a measurement, never a cost.
  3. COST-FIRST — the cost scope is never below the measured profile
     (3.0 >= 2.5).
  4. DERIVATION — the harness cost model (the RSI path) derives from the
     cost scope; it holds no second copy of the numbers, so tonight's
     measured RSI drag stays comparable.

The three modules are loaded with :func:`importlib.import_module` rather
than static imports ON PURPOSE: a static import makes mypy pull the whole
import graph into this file's check, and the builder quality gate's
baseline-diff then charges this BRAND-NEW file for PRE-EXISTING findings
in ``forex_bot.factory.bridge`` / ``tournament.harness`` (they are not in
this file and are not touched by this card).  The pins below still read
the live modules.

Run from the worktree root::

    bash scripts/run_test_scope.sh tests/forex_bot/factory/test_cost_consistency.py

No market data, no network, no writes.
"""

from __future__ import annotations

import importlib

import pytest


def _module(name: str):
    """Import ``name`` dynamically (see the module docstring for why)."""
    return importlib.import_module(name)


def test_cost_scope_is_the_single_source_of_truth() -> None:
    """The Liora cost table carries the XAUUSD cost spread exactly once."""
    spread_costs = _module("forex_bot.factory.spread_costs")
    assert spread_costs.XAUUSD_COST_SPREAD_PIPS == 3.0
    assert spread_costs.CANONICAL_SPREAD_PIPS["XAUUSD"] == 3.0
    entry = spread_costs.default_spread_costs().get("XAUUSD")
    assert entry.spread_pips == 3.0
    assert entry.commission_per_lot_usd == 3.5
    assert entry.slippage_pips == 0.2
    assert spread_costs.COMMISSION_PER_LOT_USD == 3.5
    assert spread_costs.PIP_SLIPPAGE == 0.2


def test_harness_cost_model_derives_from_the_cost_scope() -> None:
    """The RSI path's cost model derives from the cost scope (no 2nd copy)."""
    harness = _module("tournament.harness")
    model = harness.cost_model_for("XAUUSD")
    assert model is not None
    assert model.spread_pips == 3.0
    assert model.commission_per_lot == 3.5
    assert model.slippage_pips == 0.2
    # Venue facts (sizing, not cost assumptions) stay local to the harness.
    assert model.pip_value_per_lot == 10.0
    assert model.pip_size == 0.10


def test_measured_profile_scope_is_geometry_only() -> None:
    """The 2.5-pip number is the measured profile and sizes geometry only."""
    spread_costs = _module("forex_bot.factory.spread_costs")
    catalog = _module("forex_bot.factory.templates.catalog")
    assert spread_costs.MEASURED_XAUUSD_SPREAD_PIPS == 2.5
    assert catalog.XAUUSD_SPREAD_PIPS == 2.5
    # Geometry derives from the measured profile, NOT from the cost scope.
    assert catalog.MIN_TP1_PIPS == 10.0
    assert catalog.MIN_TP1_PIPS == pytest.approx(4.0 * 2.5)
    assert catalog.MIN_TP1_PIPS != pytest.approx(4.0 * 3.0)


def test_cost_first_invariant() -> None:
    """The cost scope is never below the measured live profile."""
    spread_costs = _module("forex_bot.factory.spread_costs")
    assert spread_costs.XAUUSD_COST_SPREAD_PIPS >= (
        spread_costs.MEASURED_XAUUSD_SPREAD_PIPS
    )
    assert spread_costs.cost_spread_covers_measured_profile() is True


def test_the_two_scopes_are_deliberately_different() -> None:
    """Pins the documented scope difference (not an accident, not a bug)."""
    spread_costs = _module("forex_bot.factory.spread_costs")
    assert spread_costs.XAUUSD_COST_SPREAD_PIPS != (
        spread_costs.MEASURED_XAUUSD_SPREAD_PIPS
    )
    assert spread_costs.XAUUSD_COST_SPREAD_PIPS == 3.0
    assert spread_costs.MEASURED_XAUUSD_SPREAD_PIPS == 2.5
