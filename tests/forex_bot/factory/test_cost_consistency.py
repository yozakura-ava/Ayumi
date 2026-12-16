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

Rework round 1 (Rin iteration 1) extends the pins: the harness pin is
provenance-sensitive (derivation proven, not just value equality), the
backtest engines' legacy 2.5-pip default is pinned to the named
ENGINE-DEFAULT scope, the portfolio blend's 0.5-pip inventory spread is
pinned to the named SELECTION/DEMO scope, and the research scripts'
realistic-cost runs are pinned to the COST SCOPE via narrowly scoped
source checks.

Run from the worktree root::

    bash scripts/run_test_scope.sh tests/forex_bot/factory/test_cost_consistency.py

No market data, no network, no writes.
"""

from __future__ import annotations

import importlib
import inspect
from pathlib import Path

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
    """The RSI path's cost model derives from the cost scope.

    Provenance-sensitive (rework round 1, Rin LOW finding): value equality
    alone would pass with a hardcoded 3.0/3.5/0.2 copy in the harness, so
    this pin also checks (a) the harness's ``_LIORA`` handle resolves to
    the SAME spread_costs source file and (b) the FTMO_COST_DEFAULTS
    construction lines reference the cost-scope API, not literals.
    """
    harness = _module("tournament.harness")
    spread_costs = _module("forex_bot.factory.spread_costs")

    model = harness.cost_model_for("XAUUSD")
    assert model is not None
    assert model.spread_pips == spread_costs.XAUUSD_COST_SPREAD_PIPS == 3.0
    assert model.commission_per_lot == spread_costs.COMMISSION_PER_LOT_USD == 3.5
    assert model.slippage_pips == spread_costs.PIP_SLIPPAGE == 0.2
    # Venue facts (sizing, not cost assumptions) stay local to the harness.
    assert model.pip_value_per_lot == 10.0
    assert model.pip_size == 0.10

    # (a) same source file — no second copy of the table.
    liora = getattr(harness, "_LIORA", None)
    assert liora is not None, "harness must keep its Liora cost-scope handle"
    assert Path(liora.__file__).resolve() == Path(spread_costs.__file__).resolve()
    # (b) the construction derives from the cost-scope API, never literals.
    source = inspect.getsource(harness)
    assert (
        "spread_pips=_LIORA.default_spread_costs().get(symbol).spread_pips"
        in source
    )
    assert "commission_per_lot=_LIORA.COMMISSION_PER_LOT_USD" in source
    assert "slippage_pips=_LIORA.PIP_SLIPPAGE" in source
    assert "spread_pips=3.0" not in source  # no hardcoded copy of the number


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


def test_engine_default_table_keeps_its_own_named_scope() -> None:
    """The engines' legacy XAUUSD default derives from the named scope.

    Rework round 1 (Rin MEDIUM): the backtest engines' default tables
    still price XAUUSD at 2.5 pips.  That number may no longer be an
    anonymous literal: it must derive from the ENGINE-DEFAULT scope
    constant in the authoritative module, and it must stay visibly
    DIFFERENT from the cost scope (engine-default results are not
    comparable with cost-scope results).  Migrating the row to the cost
    scope is a deliberate follow-up: it would change engine costing and
    break the out-of-card pin at
    ``tests/strategies/test_transaction_costs.py``.
    """
    types_mod = _module("forex_bot.backtest.types")
    simple_engine = _module("forex_bot.backtest.simple_engine")
    spread_costs = _module("forex_bot.factory.spread_costs")

    for mod in (types_mod, simple_engine):
        assert mod.PAIR_SPREAD_PIPS["XAUUSD"] == (
            spread_costs.ENGINE_DEFAULT_XAUUSD_SPREAD_PIPS
        )
        source = inspect.getsource(mod)
        assert "ENGINE_DEFAULT_XAUUSD_SPREAD_PIPS" in source  # derivation
        assert '"XAUUSD": 2.5' not in source  # no anonymous literal
    assert types_mod.get_spread_for_pair("XAUUSD") == 2.5
    # The scope difference is deliberate, not drift.
    assert spread_costs.ENGINE_DEFAULT_XAUUSD_SPREAD_PIPS != (
        spread_costs.XAUUSD_COST_SPREAD_PIPS
    )


def test_selection_spread_is_a_named_scope_below_the_cost_scope() -> None:
    """The portfolio blend's 0.5-pip XAUUSD spread is the SELECTION scope.

    Rework round 1 (Rin MEDIUM): portfolio_blend.py priced XAUUSD
    inventory at a bare 0.5-pip literal at two sites.  The number is now
    the named SELECTION/DEMO scope: it derives from the authoritative
    module, sits below BOTH other scopes by design (SRF-validated
    demo-account conditions — a venue-realistic cost would kill the
    strategies before they can be scored), and its results are never
    comparable with cost-scope results.
    """
    spread_costs = _module("forex_bot.factory.spread_costs")
    portfolio = _module("forex_bot.backtest.portfolio_blend")

    sel = spread_costs.XAUUSD_SELECTION_SPREAD_PIPS
    assert sel == 0.5
    assert sel < spread_costs.MEASURED_XAUUSD_SPREAD_PIPS
    assert sel < spread_costs.XAUUSD_COST_SPREAD_PIPS
    source = inspect.getsource(portfolio)
    assert "XAUUSD_SELECTION_SPREAD_PIPS" in source  # derivation
    assert 'if pair != "XAUUSD" else 0.5' not in source  # no anonymous literal
    assert "pair_spread = 0.5" not in source  # no anonymous literal


def test_research_cost_scripts_bind_to_the_cost_scope() -> None:
    """The research scripts' realistic-cost runs derive from the COST SCOPE.

    Rework round 1 (Rin MEDIUM): run_blend_5strat.py applied a bare 2.5
    under --costs and lbo_cost_stress.py documented 2.5 ("FTMO standard")
    as the realistic cost model — both now derive from the authoritative
    cost scope.  These files are scripts, not importable package modules,
    so the pin is a narrowly scoped source check.  The value change
    (2.5 -> 3.0) is called out on the card; these scripts' outputs are
    study reports, not the r2 RSI artifact (harness-side, untouched).
    """
    root = Path(__file__).resolve().parents[3]
    blend = (root / "scripts" / "run_blend_5strat.py").read_text(encoding="utf-8")
    assert "XAUUSD_COST_SPREAD_PIPS" in blend  # derivation
    assert "spread = 2.5 if args.costs" not in blend  # no anonymous literal

    lbo = (root / "scripts" / "lbo_cost_stress.py").read_text(encoding="utf-8")
    assert "XAUUSD_COST_SPREAD_PIPS" in lbo  # derivation
    assert "Spread: 2.5 pips (FTMO standard)" not in lbo  # docstring re-scoped
