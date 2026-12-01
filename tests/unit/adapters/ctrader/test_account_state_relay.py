"""Card d6f9384d — broker IPC position relay: per-symbol lotSize + real symbol names.

Fake-IPC tests for the ``get_open_positions`` symbol-catalog resolution in
``adapters/ctrader/account_state.py``. No live connection is made; the fake
client dispatches by proto message type, mirroring the wire contract proven
by ``broker_order_state`` (cards 0b27abc1 r3 / 0c3fb6b0):

* wire volume is ``lots × per-symbol lotSize`` — NOT a universal /100_000;
* reconcile carries only numeric symbolIds; names come from the catalog.

Regression context: the relay reported EURUSD 0.5-lot positions as
``volume_lots='50'`` (100x) and symbols as ``SYMBOL_1`` placeholders.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from adapters.ctrader.account_state import get_open_positions


def _reconcile_res(positions: list[dict]) -> SimpleNamespace:
    """Duck-typed ProtoOAReconcileRes with the given open positions."""
    rows = []
    for spec in positions:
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
                positionStatus=spec.get("position_status", 1),  # OPEN
                price=spec.get("price", 1.08883),
                stopLoss=spec.get("sl", 0.0),
                takeProfit=spec.get("tp", 0.0),
            )
        )
    return SimpleNamespace(payloadType=2125, position=rows)


def _symbols_list_res(
    entries: list[dict], *, include_lot: bool = True
) -> SimpleNamespace:
    """Duck-typed ProtoOASymbolsListRes (light: lotSize omitted on demo)."""
    syms = []
    for e in entries:
        kwargs: dict[str, Any] = {"symbolId": e["symbol_id"], "symbolName": e["name"]}
        if include_lot:
            kwargs["lotSize"] = e["lot_size"]
        syms.append(SimpleNamespace(**kwargs))
    return SimpleNamespace(payloadType=2118, symbol=syms)


def _symbols_by_id_res(entries: list[dict]) -> SimpleNamespace:
    """Duck-typed ProtoOASymbolByIdRes with full details."""
    syms = [
        SimpleNamespace(
            symbolId=e["symbol_id"], symbolName=e["name"], lotSize=e["lot_size"]
        )
        for e in entries
    ]
    return SimpleNamespace(payloadType=2119, symbol=syms)


class FakeBrokerClient:
    """Fake session client dispatching by proto message DESCRIPTOR name."""

    def __init__(
        self,
        reconcile: SimpleNamespace,
        symbols_list: SimpleNamespace,
        symbols_by_id: SimpleNamespace | None = None,
        *,
        symbols_list_times_out: bool = False,
        sent: list[str] | None = None,
    ) -> None:
        self._reconcile = reconcile
        self._symbols_list = symbols_list
        self._symbols_by_id = symbols_by_id
        self._symbols_list_times_out = symbols_list_times_out
        self.sent = sent if sent is not None else []

    def send(self, message: Any, *, client_msg_id: str, timeout: float) -> Any:
        name = message.DESCRIPTOR.name
        self.sent.append(name)
        if name == "ProtoOAReconcileReq":
            return self._reconcile
        if name == "ProtoOASymbolsListReq":
            if self._symbols_list_times_out:
                return None
            return self._symbols_list
        if name == "ProtoOASymbolByIdReq":
            assert self._symbols_by_id is not None, "unexpected SymbolById call"
            return self._symbols_by_id
        raise AssertionError(f"fake client got unexpected message {name}")


# NOTE: the reconcile fixture below bakes in the LIVE-observed wire shape:
# the broker's EURUSD lotSize (10_000_000) is NOT the legacy hard-coded
# 100_000, so 0.5 lots ride the wire as 5_000_000 — exactly the values the
# read-only IPC reproduction captured (reported '50' lots vs true 0.5).
_LIVE_WIRE = {
    "eurusd_lot_size": 10_000_000,
    "eurusd_wire_volume": 5_000_000,  # 0.5 lots
    "xauusd_lot_size": 100,
    "xauusd_wire_volume": 1_700,  # 0.017 lots
}


class TestRelayVolumeAndSymbolResolution:
    def test_fx_volume_uses_per_symbol_lot_size_not_hardcoded_100k(self):
        """Regression: 0.5 lots must be 0.5, not 50 (100x too large)."""
        client = FakeBrokerClient(
            reconcile=_reconcile_res(
                [
                    {
                        "position_id": "307399472",
                        "symbol_id": 3,
                        "volume": _LIVE_WIRE["eurusd_wire_volume"],
                        "price": 1.08883,
                    }
                ]
            ),
            symbols_list=_symbols_list_res(
                [
                    {
                        "symbol_id": 3,
                        "name": "EURUSD",
                        "lot_size": _LIVE_WIRE["eurusd_lot_size"],
                    }
                ]
            ),
        )

        positions = get_open_positions(client, 123456789)

        assert len(positions) == 1
        pos = positions[0]
        assert str(pos.volume_lots) == "0.5"  # was '50' before the fix
        assert pos.symbol == "EURUSD"  # was 'SYMBOL_3' before the fix

    def test_non_fx_volume_uses_its_own_lot_size(self):
        """XAUUSD (lotSize 100) must not inherit the FX 100_000 divisor."""
        client = FakeBrokerClient(
            reconcile=_reconcile_res(
                [
                    {
                        "position_id": "307408347",
                        "symbol_id": 41,
                        "volume": _LIVE_WIRE["xauusd_wire_volume"],
                        "price": 3603.58,
                    }
                ]
            ),
            symbols_list=_symbols_list_res(
                [
                    {
                        "symbol_id": 41,
                        "name": "XAUUSD",
                        "lot_size": _LIVE_WIRE["xauusd_lot_size"],
                    }
                ]
            ),
        )

        positions = get_open_positions(client, 123456789)

        assert len(positions) == 1
        assert str(positions[0].volume_lots) == "17"
        assert positions[0].symbol == "XAUUSD"

    def test_light_symbols_list_without_lot_size_triggers_symbol_by_id(self):
        """Demo-server light list omits lotSize (card 0c3fb6b0) — the
        details round-trip must fill it."""
        client = FakeBrokerClient(
            reconcile=_reconcile_res(
                [
                    {
                        "position_id": "1",
                        "symbol_id": 3,
                        "volume": _LIVE_WIRE["eurusd_wire_volume"],
                    }
                ]
            ),
            symbols_list=_symbols_list_res(
                [{"symbol_id": 3, "name": "EURUSD", "lot_size": 0}],
                include_lot=False,
            ),
            symbols_by_id=_symbols_by_id_res(
                [
                    {
                        "symbol_id": 3,
                        "name": "EURUSD",
                        "lot_size": _LIVE_WIRE["eurusd_lot_size"],
                    }
                ]
            ),
        )

        positions = get_open_positions(client, 123456789)

        assert "ProtoOASymbolByIdReq" in client.sent
        assert len(positions) == 1
        assert str(positions[0].volume_lots) == "0.5"
        assert positions[0].symbol == "EURUSD"

    def test_symbol_name_round_trips_through_catalog(self):
        """Symbol name from the broker round-trips: id in, real name out."""
        client = FakeBrokerClient(
            reconcile=_reconcile_res(
                [
                    {"position_id": "1", "symbol_id": 7, "volume": 100_000},
                    {"position_id": "2", "symbol_id": 41, "volume": 100},
                ]
            ),
            symbols_list=_symbols_list_res(
                [
                    {"symbol_id": 7, "name": "GBP/USD", "lot_size": 100_000},
                    {"symbol_id": 41, "name": "XAUUSD", "lot_size": 100},
                ]
            ),
        )

        positions = get_open_positions(client, 123456789)

        assert [p.symbol for p in positions] == ["GBP/USD", "XAUUSD"]

    def test_symbol_missing_from_catalog_falls_back_to_placeholder(self):
        """Only catalog-proven symbols get names/scales; unknown ids keep
        the legacy placeholder + hard-coded scale (no fabrication)."""
        client = FakeBrokerClient(
            reconcile=_reconcile_res(
                [
                    {"position_id": "1", "symbol_id": 3, "volume": 100_000},
                    {"position_id": "2", "symbol_id": 99, "volume": 100_000},
                ]
            ),
            symbols_list=_symbols_list_res(
                [{"symbol_id": 3, "name": "EURUSD", "lot_size": 10_000_000}]
            ),
        )

        positions = get_open_positions(client, 123456789)

        assert positions[0].symbol == "EURUSD"
        assert positions[1].symbol == "SYMBOL_99"  # legacy placeholder
        assert str(positions[1].volume_lots) == "1"  # legacy /100_000 scale

    def test_catalog_failure_falls_back_to_legacy_behavior(self):
        """A symbols-list timeout must NOT break the fail-closed positions
        read — loud fallback to the legacy divisor/placeholder."""
        client = FakeBrokerClient(
            reconcile=_reconcile_res(
                [{"position_id": "1", "symbol_id": 3, "volume": 100_000}]
            ),
            symbols_list=_symbols_list_res([]),
            symbols_list_times_out=True,
        )

        positions = get_open_positions(client, 123456789)

        assert len(positions) == 1
        assert positions[0].symbol == "SYMBOL_3"
        assert str(positions[0].volume_lots) == "1"

    def test_closed_positions_still_filtered(self):
        client = FakeBrokerClient(
            reconcile=_reconcile_res(
                [
                    {"position_id": "1", "symbol_id": 3, "volume": 5_000_000},
                    {
                        "position_id": "2",
                        "symbol_id": 3,
                        "volume": 5_000_000,
                        "position_status": 2,  # CLOSED
                    },
                ]
            ),
            symbols_list=_symbols_list_res(
                [{"symbol_id": 3, "name": "EURUSD", "lot_size": 10_000_000}]
            ),
        )

        positions = get_open_positions(client, 123456789)

        assert [p.position_id for p in positions] == ["1"]


@pytest.mark.parametrize(
    "wire, lot, expected",
    [
        (5_000_000, 10_000_000, "0.5"),
        (1_700, 100, "17"),
        (100_000, 100_000, "1"),
    ],
)
def test_volume_scale_parametrized(wire: int, lot: int, expected: str):
    client = FakeBrokerClient(
        reconcile=_reconcile_res(
            [{"position_id": "1", "symbol_id": 3, "volume": wire}]
        ),
        symbols_list=_symbols_list_res(
            [{"symbol_id": 3, "name": "S", "lot_size": lot}]
        ),
    )
    positions = get_open_positions(client, 123456789)
    assert str(positions[0].volume_lots) == expected
