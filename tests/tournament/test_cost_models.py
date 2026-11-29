"""Cost venue table pins for the tournament harness (card 4681d023, audit D-1).

Positive-control audit D-1 (docs/reports/ayumi-positive-control-2026-11.md):
``cost_model_for("EURUSD")`` returned None because
``tournament.harness._VENUE_PIP_FACTS`` / ``FTMO_COST_DEFAULTS`` only carried
XAUUSD and GBPUSD, so any EURUSD wave ran GROSS numbers flagged
``cost_modeled=False``.  This file pins the post-fix invariant:

  1. cost_model_eurusd_returns_liora_faithful — EURUSD is priced, sourced
     from the Liora ground-rule table (spread 1.5 pips), never None.
  2. eurusd_drag_matches_analytic_at_7p_stop — per-trade drag at a flat 7-pip
     stop equals the analytic formula to 4 decimals (0.3214R).  The audit's
     measured mean drag over its 2625-trade M15 signal set was 0.3921R
     (mean SL 7.0501 pips): per-trade stops vary, and E[2.25/sl_i] over the
     real stop distribution exceeds the flat-stop ratio — that empirical
     anchor is derived from market data and therefore lives in the audit
     evidence, not in a data-free unit test.  The 4-decimal analytic pin
     here catches any transcription error in pip size, spread, slippage,
     commission, or pip value, which is what would shift the measured drag.
  3. four_fx_symbols_cost_gate_status — every Liora symbol the venue can
     price (EURUSD/GBPUSD/XAUUSD/USDJPY) is non-None; USDJPY joined via
     card 61f956c5's calibrated rate-dependent model (pip value derived
     from the prevailing rate — tournament.harness._USDJPY_CALIBRATION),
     lifting the former gated-None pin.
  4. unknown_symbol_still_gated — genuinely unknown symbols keep the None
     gate (cost_modeled=False enforcement preserved).
  5. existing_rows_unchanged — GBPUSD/XAUUSD cost values are pinned
     field-exact, so adding the EURUSD row cannot re-price them.

Run from the worktree root::

    python3 -m pytest tests/tournament/test_cost_models.py -q

All tests are self-contained — no market data, no network, no writes.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Make ``src/`` importable so the tests work whether they're invoked from
# the worktree root or from tests/tournament/ (same pattern as the other
# tests/tournament/ files).
_REPO_ROOT = Path(__file__).resolve().parents[2]
for sp in (str(_REPO_ROOT / "src"),):
    if sp not in sys.path:
        sys.path.insert(0, sp)

from tournament.harness import (  # noqa: E402
    FTMO_COST_DEFAULTS,
    CostModel,
    _USDJPY_CALIBRATION,
    _cost_fraction_for_trade,
    _liora_spread_costs,
    cost_model_for,
    usdjpy_pip_value_per_lot,
)

# Liora ground-rule constants (mirrored from forex_bot.factory.spread_costs;
# asserted against the loaded table below rather than trusted).
_LIORA_SPREADS = {"XAUUSD": 3.0, "EURUSD": 1.5, "GBPUSD": 1.5, "USDJPY": 1.2}
_LIORA_COMMISSION = 3.5  # USD per round-turn lot
_LIORA_SLIPPAGE = 0.2  # pips, per side


class TestEurusdCostRow:
    """Card 4681d023 / audit D-1: the EURUSD venue row and its invariants."""

    def test_cost_model_eurusd_returns_liora_faithful(self) -> None:
        """EURUSD is priced with Liora-faithful 1.5p semantics, never None.

        The cost trio (spread/commission/slippage) must come from the Liora
        table, not a local literal (card c0f284b8 discipline); the venue
        facts (pip_size/pip_value_per_lot) are the audit's prescribed
        EURUSD values: 0.0001 / $10.
        """
        cm = cost_model_for("EURUSD")
        assert cm is not None, "audit D-1: EURUSD must be priced, not gated"

        liora = _liora_spread_costs().default_spread_costs().get("EURUSD")
        assert liora.spread_pips == _LIORA_SPREADS["EURUSD"] == 1.5
        assert cm.spread_pips == liora.spread_pips  # single source of truth
        assert cm.slippage_pips == liora.slippage_pips == _LIORA_SLIPPAGE
        assert cm.commission_per_lot == liora.commission_per_lot_usd == _LIORA_COMMISSION
        assert cm.pip_size == 0.0001
        assert cm.pip_value_per_lot == 10.0

    def test_eurusd_drag_matches_analytic_at_7p_stop(self) -> None:
        """EURUSD per-trade drag at a flat 7-pip stop == analytic, 4 decimals.

        Analytic drag in R (harness math, FTMO sizing):
          qty_lots  = r / (sl_pips × pip_value)
          cost_R    = (spread + 2×slippage + commission/pip_value) / sl_pips
                    = (1.5 + 0.4 + 0.35) / 7  =  2.25 / 7  =  0.3214
        Verified through the harness's own ``_cost_fraction_for_trade`` so
        the pin covers the whole transcription chain (pip_size converts the
        70-point stop distance into 7 pips; pip_value sizes the lots).
        """
        cm = cost_model_for("EURUSD")
        assert cm is not None
        cf = _cost_fraction_for_trade(
            entry_price=1.1000,
            sl_price=1.0993,  # 70 points = 7 pips at pip_size 0.0001
            cost_model=cm,
            r_fraction=0.005,
            equity=1.0,
        )
        assert cf is not None, "priced EURUSD trade must size, not gate"

        analytic_r = (
            cm.spread_pips + 2.0 * cm.slippage_pips + cm.commission_per_lot / cm.pip_value_per_lot
        ) / 7.0
        assert analytic_r == pytest.approx(2.25 / 7.0, rel=1e-12)
        drag_r = cf / 0.005  # cost fraction -> fraction of risked R
        assert drag_r == pytest.approx(analytic_r, rel=1e-9)
        assert round(drag_r, 4) == 0.3214, f"flat-7p analytic drag drifted: {drag_r!r}"

        # Audit anchor (docs/reports/ayumi-positive-control-2026-11.md, D-1):
        # mean measured drag over the 2625-trade EURUSD M15 signal set was
        # 0.3921R at mean SL 7.0501 pips — mean-of-ratios over the real stop
        # distribution, hence above the flat-stop ratio.  Directional guard:
        # if the flat-stop analytic ever reaches 0.392, the round-turn cost
        # constant has more than doubled.
        assert analytic_r < 0.392, "audit 0.392R anchor: flat-stop drag must stay below it"

    def test_four_fx_symbols_cost_gate_status(self) -> None:
        """All Liora FX symbols the venue can price return non-None.

        Card 61f956c5: USDJPY joined the priced set.  The former "stays
        gated None" pin existed because the pip value is rate-dependent
        (1000 JPY per pip-per-lot) and pricing it needed an approved
        pip-value source; that source now exists — a calibration from the
        in-repo git-tracked H1 series (tournament.harness._USDJPY_CALIBRATION,
        md5-pinned), with the harness re-deriving pip value per trade from
        the entry price.  USDJPY rows are cost-modeled instead of silently
        GROSS (the F-mvf20-001 defect class).  Genuinely unknown symbols
        keep the None gate (see test_unknown_symbol_still_gated).
        """
        for symbol in ("EURUSD", "GBPUSD", "XAUUSD", "USDJPY"):
            assert cost_model_for(symbol) is not None, symbol
        usdjpy = cost_model_for("USDJPY")
        assert usdjpy is not None
        assert usdjpy.rate_dependent is True
        assert usdjpy.pip_size == 0.01
        assert usdjpy.pip_value_per_lot == pytest.approx(
            usdjpy_pip_value_per_lot(_USDJPY_CALIBRATION["rate"]), rel=1e-12
        )

    def test_unknown_symbol_still_gated(self) -> None:
        """The unknown-symbol gate is preserved: no row, None, fail-closed."""
        for symbol in ("UNKNOWN", "", "AAPL", "usdcad", "us30"):
            assert cost_model_for(symbol) is None, symbol
        # Case-insensitivity of priced symbols must not leak into new gates.
        assert cost_model_for("eurusd") is not None  # upper-cases internally

    def test_existing_rows_unchanged(self) -> None:
        """GBPUSD/XAUUSD rows are field-exact pins — the fix adds a row only.

        Byte-identical in the dataclass-equality sense: every field of every
        pre-existing CostModel must match its pre-D-1 value exactly, so the
        EURUSD row cannot re-rank or re-price existing symbols.
        """
        expected = {
            "XAUUSD": CostModel(
                spread_pips=3.0,
                commission_per_lot=3.5,
                slippage_pips=0.2,
                pip_value_per_lot=10.0,
                pip_size=0.10,
            ),
            "GBPUSD": CostModel(
                spread_pips=1.5,
                commission_per_lot=3.5,
                slippage_pips=0.2,
                pip_value_per_lot=10.0,
                pip_size=0.0001,
            ),
        }
        for symbol, want in expected.items():
            got = cost_model_for(symbol)
            assert got == want, f"{symbol} cost row changed: {got!r}"

        # The venue table grew by one row per lift: EURUSD (card 4681d023,
        # audit D-1) and USDJPY (card 61f956c5, calibrated rate-dependent).
        # No other key appeared, disappeared, or was re-priced; the
        # GBPUSD/XAUUSD field pins above are byte-exact.
        assert set(FTMO_COST_DEFAULTS) == {
            "XAUUSD",
            "GBPUSD",
            "EURUSD",
            "USDJPY",
        }
