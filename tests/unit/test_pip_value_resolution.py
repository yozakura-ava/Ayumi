"""Card e08cbbda — venue-first pip-value-per-lot resolution tests.

Covers: venue-present disagreement (venue wins + divergence log),
venue-missing (venue-derived fallback), venue-invalid (fallback),
static-metadata fallback, last-resort default, and the computed
USDJPY formula (1000/rate convention).
"""

from __future__ import annotations

import logging
import math

import pytest

from utils.pip_value import (
    DEFAULT_PIP_VALUE_PER_LOT,
    PipValueResolution,
    compute_pip_value_per_lot,
    resolve_pip_value_per_lot,
)


# ── compute_pip_value_per_lot ──────────────────────────────────────────


def test_compute_usdjpy_matches_1000_over_rate():
    # 0.01 pip * 100_000 lot / 154.0 = 6.493506...
    assert compute_pip_value_per_lot("USDJPY", 154.0) == pytest.approx(1000.0 / 154.0)


def test_compute_usd_quoted_pair_is_flat():
    assert compute_pip_value_per_lot("EURUSD", 1.0800) == pytest.approx(10.0)


def test_compute_invalid_price_returns_none():
    assert compute_pip_value_per_lot("USDJPY", None) is None
    assert compute_pip_value_per_lot("USDJPY", 0.0) is None
    assert compute_pip_value_per_lot("USDJPY", float("nan")) is None


def test_compute_bad_lot_size_returns_none():
    assert compute_pip_value_per_lot("USDJPY", 154.0, lot_size=0) is None
    assert compute_pip_value_per_lot("USDJPY", 154.0, lot_size=-1) is None


def test_compute_gold_uses_xau_pip():
    # Card f460505e Rin F1: XAUUSD is 6-char but NOT FX — the 100k FX lot
    # must NOT be fabricated (the old pin 0.1 * 100_000 = 10000/lot was the
    # metals mis-sizing bug). No venue lot -> None; explicit lot -> 10.0.
    assert compute_pip_value_per_lot("XAUUSD", 2000.0) is None
    assert compute_pip_value_per_lot("XAUUSD", 2000.0, lot_size=100) == pytest.approx(10.0)


# ── resolve_pip_value_per_lot ──────────────────────────────────────────


def test_venue_wins_on_disagreement(caplog):
    with caplog.at_level(logging.WARNING):
        res = resolve_pip_value_per_lot(
            "USDJPY", venue_value=6.0, computed_static=6.5, price=154.0
        )
    assert isinstance(res, PipValueResolution)
    assert res.pip_value_per_lot == pytest.approx(6.0)
    assert res.source == "venue"
    assert res.diverged is True
    assert res.fallback_fired is False
    assert any("PIP_VALUE_DIVERGENCE" in r.getMessage() for r in caplog.records)


def test_venue_close_to_computed_no_divergence(caplog):
    with caplog.at_level(logging.WARNING):
        res = resolve_pip_value_per_lot(
            "USDJPY", venue_value=6.55, computed_static=6.5
        )
    assert res.source == "venue"
    assert res.diverged is False
    assert not any("PIP_VALUE_DIVERGENCE" in r.getMessage() for r in caplog.records)


def test_venue_missing_falls_back_to_venue_derived(caplog):
    with caplog.at_level(logging.WARNING):
        res = resolve_pip_value_per_lot(
            "USDJPY",
            venue_value=None,
            venue_pip_size=0.01,
            venue_lot_size=100_000,
            price=154.0,
            computed_static=6.5,
        )
    assert res.pip_value_per_lot == pytest.approx(1000.0 / 154.0)
    assert res.source == "venue_derived"
    assert res.fallback_fired is True
    assert any("PIP_VALUE_FALLBACK" in r.getMessage() for r in caplog.records)


def test_venue_invalid_values_fall_back():
    for bad in (0.0, -6.5, float("nan"), float("inf"), "6.5", True):
        res = resolve_pip_value_per_lot(
            "USDJPY", venue_value=bad, venue_pip_size=0.01, price=154.0
        )
        assert res.source != "venue"
        assert res.fallback_fired is True


def test_no_venue_no_price_uses_computed_static(caplog):
    with caplog.at_level(logging.WARNING):
        res = resolve_pip_value_per_lot("USDJPY", computed_static=6.5)
    assert res.pip_value_per_lot == pytest.approx(6.5)
    assert res.source == "computed_static"
    assert res.fallback_fired is True
    assert any("PIP_VALUE_FALLBACK" in r.getMessage() for r in caplog.records)


def test_nothing_available_uses_default():
    res = resolve_pip_value_per_lot("ZZZQQQ")
    assert res.pip_value_per_lot == pytest.approx(DEFAULT_PIP_VALUE_PER_LOT)
    assert res.source == "default"
    assert res.fallback_fired is True


# ── ctrader models bridge ─────────────────────────────────────────────


def test_models_bridge_passes_static_metadata():
    from adapters.ctrader.models import resolve_symbol_pip_value_per_lot

    res = resolve_symbol_pip_value_per_lot("USDJPY")
    assert res.pip_value_per_lot == pytest.approx(6.5)
    assert res.source == "computed_static"

    res2 = resolve_symbol_pip_value_per_lot(
        "USDJPY", venue_pip_size=0.01, venue_lot_size=100_000, price=160.0
    )
    assert res2.pip_value_per_lot == pytest.approx(1000.0 / 160.0)
    assert res2.source == "venue_derived"


# ── feed SymbolInfo: fake 10.0 property removed ───────────────────────


def test_feed_symbolinfo_pip_value_default_none():
    from adapters.ctrader.market_data_feed import SymbolInfo as FeedSymbolInfo

    info = FeedSymbolInfo(symbol_id=4, name="USDJPY", pip_size=0.01, digits=3)
    assert info.pip_value_per_lot is None


def test_feed_symbolinfo_venue_value_stored():
    from adapters.ctrader.market_data_feed import SymbolInfo as FeedSymbolInfo

    info = FeedSymbolInfo(
        symbol_id=4, name="USDJPY", pip_size=0.01, digits=3, pip_value_per_lot=6.5
    )
    assert info.pip_value_per_lot == pytest.approx(6.5)
    assert info.contract_size == pytest.approx(100_000.0)  # property intact
