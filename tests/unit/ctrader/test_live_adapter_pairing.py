"""Card b761beaf AC3-1 — cTraderLiveAdapter strict strategy↔symbol pairing.

Mispair root (incident): a strategy WITHOUT a truthy ``symbols`` attribute
was paired with EVERY feed symbol — a USDJPY-scale grid strategy evaluated
on EURUSD data produced sl_dist=0.1 nonsense. Fail-closed now: no declared
symbols ⇒ NO adapters + ERROR log; declared symbols ⇒ exactly those
adapters.
"""

from __future__ import annotations

import logging

import pytest
from adapters.ctrader.signal_adapter import cTraderLiveAdapter


class _FakePaperTrader:
    pass


def _strategy(name: str, symbols: list[str] | None) -> object:
    """Duck strategy: cTraderLiveAdapter only reads .name and .symbols."""
    ns = type("Strategy", (), {"name": name})
    if symbols is not None:
        ns.symbols = symbols
    return ns()


def _build(strategies, symbols) -> cTraderLiveAdapter:
    return cTraderLiveAdapter(
        paper_trader=_FakePaperTrader(),
        strategies=strategies,
        symbols=symbols,
    )


def test_strategy_without_symbols_gets_zero_adapters(caplog) -> None:
    with caplog.at_level(logging.ERROR, logger="adapters.ctrader.signal_adapter"):
        adapter = _build([_strategy("dc-rsi-m5-usdjpy-rnd", None)],
                         ["EURUSD", "GBPUSD"])
    assert adapter._adapters == {}, (
        "strategy without declared symbols must NOT be paired with any symbol"
    )
    assert any(
        "NOT paired (fail-closed)" in rec.message
        and "dc-rsi-m5-usdjpy-rnd" in rec.message
        for rec in caplog.records
        if rec.levelno >= logging.ERROR
    ), "expected the fail-closed ERROR log naming the unpaired strategy"


def test_declared_symbols_pair_only_that_symbol(caplog) -> None:
    strategy = _strategy("dc-rsi-m5-usdjpy-rnd", ["USDJPY"])
    adapter = _build([strategy], ["EURUSD", "USDJPY"])
    assert list(adapter._adapters) == ["dc-rsi-m5-usdjpy-rnd_USDJPY"], (
        "declared symbols must pair with EXACTLY the declared symbol"
    )
    assert adapter.get_adapter("dc-rsi-m5-usdjpy-rnd", "USDJPY") is not None
    assert adapter.get_adapter("dc-rsi-m5-usdjpy-rnd", "EURUSD") is None


def test_mixed_roster_unpaired_only_the_undeclared(caplog) -> None:
    good = _strategy("kz-adx-eurusd", ["EURUSD"])
    bad = _strategy("dc-rsi-no-symbols", None)
    with caplog.at_level(logging.ERROR, logger="adapters.ctrader.signal_adapter"):
        adapter = _build([good, bad], ["EURUSD", "GBPUSD"])
    assert set(adapter._adapters) == {"kz-adx-eurusd_EURUSD"}
    assert any(
        "dc-rsi-no-symbols" in rec.message
        for rec in caplog.records
        if rec.levelno >= logging.ERROR
    )
