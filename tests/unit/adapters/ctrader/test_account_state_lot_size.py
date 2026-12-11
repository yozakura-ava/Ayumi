"""Card f6f22701 — positions snapshot lot-size scaling + loud catalog fallback.

Unit tests for the ``get_open_positions`` reconcile path in
``adapters/ctrader/account_state.py``, extending the card d6f9384d relay
coverage with the f6f22701 acceptance scenarios:

* the LIVE demo wire shape — EURUSD lotSize 10_000_000 (cTrader x100
  convention), 0.77 lots riding the wire as 7_700_000 — reports 0.77 lots
  and the REAL symbol (previously 77 lots / ``SYMBOL_<id>``);
* a 100_000-lotSize symbol is unchanged by the per-symbol scaling;
* per-account isolation — two accounts with DIFFERENT symbol tables get
  independent resolutions for the same numeric symbolId;
* the f6f22701 seam degrades LOUDLY (never silently) when the resolved
  catalog lacks a position's symbolId — a WARNING naming the symbolId.

No live connection: the fake client dispatches by proto message
DESCRIPTOR name, mirroring the wire contract proven by
``broker_order_state`` (cards 0b27abc1 r3 / 0c3fb6b0).
"""

from __future__ import annotations

import logging
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from adapters.ctrader.account_state import (
    _CONTRACT_SIZE,
    get_open_positions,
    read_account_snapshot,
)

ACCT_A = 100200201
ACCT_B = 100200202  # synthetic ids (never real accounts in tracked files)

# LIVE-observed demo wire values (card f6f22701, Ava's IPC reproduction):
EURUSD_LOT_SIZE = 10_000_000
EURUSD_WIRE_VOLUME = 7_700_000  # exactly 0.77 lots


def _reconcile_res(specs: list[dict]) -> SimpleNamespace:
    """Duck-typed ProtoOAReconcileRes with OPEN positions."""
    rows = []
    for spec in specs:
        td = SimpleNamespace(
            symbolId=spec["symbol_id"],
            volume=spec["volume"],
            tradeSide=spec.get("trade_side", 1),  # BUY
            openTimestamp=1_764_500_000_000,
        )
        rows.append(
            SimpleNamespace(
                positionId=spec["position_id"],
                tradeData=td,
                positionStatus=1,  # OPEN
                price=spec.get("price", 1.08883),
                stopLoss=0.0,
                takeProfit=0.0,
            )
        )
    return SimpleNamespace(payloadType=2125, position=rows)


def _symbols_list_res(entries: list[dict]) -> SimpleNamespace:
    syms = [
        SimpleNamespace(
            symbolId=e["symbol_id"], symbolName=e["name"], lotSize=e["lot_size"]
        )
        for e in entries
    ]
    return SimpleNamespace(payloadType=2118, symbol=syms)


class FakeBrokerClient:
    """Fake session client dispatching by proto message DESCRIPTOR name."""

    def __init__(
        self,
        reconcile: SimpleNamespace,
        symbols_list: SimpleNamespace,
    ) -> None:
        self._reconcile = reconcile
        self._symbols_list = symbols_list

    def send(self, message: Any, *, client_msg_id: str, timeout: float) -> Any:
        name = message.DESCRIPTOR.name
        if name == "ProtoOAReconcileReq":
            return self._reconcile
        if name == "ProtoOASymbolsListReq":
            return self._symbols_list
        raise AssertionError(f"fake client got unexpected message {name}")


def _client_for(
    entries: list[dict], position_specs: list[dict]
) -> FakeBrokerClient:
    return FakeBrokerClient(
        reconcile=_reconcile_res(position_specs),
        symbols_list=_symbols_list_res(entries),
    )


class TestWireLotSizeScaling:
    def test_eurusd_lot_size_10m_reports_077_lots_and_real_symbol(self):
        """The card's headline bug: 7_700_000 wire volume at lotSize
        10_000_000 must read 0.77 lots under the REAL symbol name —
        not 77 lots under ``SYMBOL_<id>``."""
        client = _client_for(
            [{"symbol_id": 3, "name": "EURUSD", "lot_size": EURUSD_LOT_SIZE}],
            [
                {
                    "position_id": "111",
                    "symbol_id": 3,
                    "volume": EURUSD_WIRE_VOLUME,
                }
            ],
        )
        positions = get_open_positions(client, ACCT_A)
        assert len(positions) == 1
        pos = positions[0]
        assert pos.symbol == "EURUSD"
        assert pos.volume_lots == Decimal("0.77")

    def test_lot_size_100k_symbol_unchanged(self):
        """A 100_000-lotSize symbol keeps the classic scale — per-symbol
        resolution must not shift it."""
        client = _client_for(
            [{"symbol_id": 7, "name": "XAGUSD", "lot_size": _CONTRACT_SIZE}],
            [{"position_id": "222", "symbol_id": 7, "volume": 500_000}],
        )
        positions = get_open_positions(client, ACCT_A)
        assert positions[0].symbol == "XAGUSD"
        assert positions[0].volume_lots == Decimal("5")


class TestPerAccountIsolation:
    def test_same_symbol_id_two_accounts_two_tables(self):
        """Two accounts, DIFFERENT symbol tables for the same numeric
        symbolId: each resolves its own name + lotSize independently."""
        # Account A: symbolId 3 = EURUSD @ 10_000_000.
        client_a = _client_for(
            [{"symbol_id": 3, "name": "EURUSD", "lot_size": 10_000_000}],
            [{"position_id": "1", "symbol_id": 3, "volume": 5_000_000}],
        )
        # Account B: symbolId 3 = USDJPY @ 750_000 (different table).
        client_b = _client_for(
            [{"symbol_id": 3, "name": "USDJPY", "lot_size": 750_000}],
            [{"position_id": "2", "symbol_id": 3, "volume": 7_500_000}],
        )
        pos_a = get_open_positions(client_a, ACCT_A)[0]
        pos_b = get_open_positions(client_b, ACCT_B)[0]
        assert pos_a.symbol == "EURUSD"
        assert pos_a.volume_lots == Decimal("0.5")
        assert pos_b.symbol == "USDJPY"
        assert pos_b.volume_lots == Decimal("10")
        # ...and no cross-contamination in either direction:
        assert pos_a.symbol != pos_b.symbol


class TestLoudCatalogFallback:
    def test_missing_symbol_id_degrades_loudly(self, caplog):
        """A catalog miss keeps the position volume unproven rather than
        applying a guessed divisor, while logging the symbol id loudly."""
        client = _client_for(
            # Catalog knows ONLY symbolId 3; the position rides symbolId 99.
            [{"symbol_id": 3, "name": "EURUSD", "lot_size": 10_000_000}],
            [{"position_id": "333", "symbol_id": 99, "volume": 7_700_000}],
        )
        with caplog.at_level(logging.WARNING, logger="adapters.ctrader.account_state"):
            positions = get_open_positions(client, ACCT_A)
        assert len(positions) == 1
        pos = positions[0]
        assert pos.symbol == "SYMBOL_99"  # legacy placeholder
        assert pos.volume_lots is None
        assert pos.volume_lots_proven is False
        warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and "99" in r.getMessage()
        ]
        assert warnings, (
            "expected a loud WARNING naming symbolId=99 on catalog miss; "
            f"got: {[r.getMessage() for r in caplog.records]}"
        )
        assert "symbol catalog" in warnings[0].getMessage()

    def test_resolved_symbol_stays_silent(self, caplog):
        """No WARNING noise when every symbolId resolves cleanly."""
        client = _client_for(
            [{"symbol_id": 3, "name": "EURUSD", "lot_size": 10_000_000}],
            [{"position_id": "444", "symbol_id": 3, "volume": 7_700_000}],
        )
        with caplog.at_level(logging.WARNING, logger="adapters.ctrader.account_state"):
            get_open_positions(client, ACCT_A)
        assert not [
            r for r in caplog.records
            if r.levelno >= logging.WARNING and "symbol catalog" in r.getMessage()
        ]


def test_read_account_snapshot_never_exports_legacy_scaled_unproven_volume(
    monkeypatch,
):
    client = _client_for(
        [],
        [{"position_id": "555", "symbol_id": 99, "volume": 7_700_000}],
    )
    monkeypatch.setattr(
        "adapters.ctrader.account_state.get_balance",
        lambda *args, **kwargs: Decimal("1000"),
    )
    snapshot = read_account_snapshot(client, ACCT_A)
    position = snapshot["positions"][0]
    assert position.volume_lots is None
    assert position.volume_lots_proven is False
    assert all(value != Decimal("77") for value in position.__dict__.values())
