"""Card bcb6b232 — symbol catalog resolves on PROVEN NAME even without lotSize.

Root cause (owner-approved): the demo server's light
``ProtoOASymbolsListRes`` carries symbolName + symbolId but NO lotSize for
the FX ids, so those ids never entered the catalog (lotSize was the entry
gate) — every reconcile position on those ids fell through repair to the
``SYMBOL_<id>`` placeholder and ladder gate A E2 fail-closed
(``e2_unknown_placeholder``).

Fix semantics under test here:

* a catalog entry is kept whenever the NAME is proven, even with
  ``lotSize == 0`` — stored as ``(name, 0)`` and upgraded to
  ``(name, lot)`` by a later details round-trip that proves the lot;
* a position on a name-proven id resolves to the REAL symbol name and
  does NOT fire the loud "missing from symbol catalog" warning;
* volume scaling is UNCHANGED for a ``(name, 0)`` entry: the legacy
  ``/100_000`` contract size applies, and the new LOUD
  name-proven-lot-missing warning fires (never a silent scale);
* a genuinely unknown symbolId (no proven name anywhere) still yields
  ``SYMBOL_<id>`` + the existing loud placeholder warning (fail-closed
  preserved);
* the per-id repair contract stays STRICT (name AND lotSize required) —
  covered by the untouched suite
  ``tests/unit/adapters/ctrader/test_symbol_catalog_repair.py``.

No live connection: fake client dispatches by proto DESCRIPTOR name
(same seam as ``tests/unit/adapters/ctrader/test_symbol_catalog_repair.py``).
"""

from __future__ import annotations

import logging
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from adapters.ctrader.account_state import (
    _CONTRACT_SIZE,
    _SYMBOL_REPAIR_CACHE,
    _SYMBOL_REPAIR_EXHAUSTED,
    get_open_positions,
)

ACCT = 300200301  # synthetic id (never a real account in tracked files)

# The live demo wire shape: FX ids 1/2/4 with names but NO lotSize.
DEMO_SYMBOLS = [
    {"symbol_id": 1, "name": "EURUSD", "lot_size": 0},
    {"symbol_id": 2, "name": "GBPUSD", "lot_size": 0},
    {"symbol_id": 4, "name": "USDJPY", "lot_size": 0},
]


@pytest.fixture(autouse=True)
def _fresh_repair_state():
    _SYMBOL_REPAIR_CACHE.clear()
    _SYMBOL_REPAIR_EXHAUSTED.clear()
    yield
    _SYMBOL_REPAIR_CACHE.clear()
    _SYMBOL_REPAIR_EXHAUSTED.clear()


def _reconcile_res(specs: list[dict]) -> SimpleNamespace:
    """Duck-typed ProtoOAReconcileRes with OPEN positions."""
    rows = []
    for spec in specs:
        td = SimpleNamespace(
            symbolId=spec["symbol_id"],
            volume=spec["volume"],
            tradeSide=1,  # BUY
            openTimestamp=1_764_500_000_000,
        )
        rows.append(
            SimpleNamespace(
                positionId=spec["position_id"],
                tradeData=td,
                positionStatus=1,  # OPEN
                price=1.08,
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


class CatalogFakeClient:
    """Fake client dispatching by DESCRIPTOR name (established seam).

    ``by_id_entries`` controls what the details (ProtoOASymbolByIdReq)
    round-trip proves; empty list = the demo server's behavior (details
    also arrive without usable lotSize for the FX ids).
    """

    def __init__(
        self,
        reconcile: SimpleNamespace,
        symbols_list: SimpleNamespace,
        *,
        by_id_entries: list[dict] | None = None,
    ) -> None:
        self._reconcile = reconcile
        self._symbols_list = symbols_list
        self._by_id_entries = by_id_entries or []
        self.symbol_by_id_sends: list[int] = []

    def send(self, message: Any, *, client_msg_id: str, timeout: float) -> Any:
        name = message.DESCRIPTOR.name
        if name == "ProtoOAReconcileReq":
            return self._reconcile
        if name == "ProtoOASymbolsListReq":
            return self._symbols_list
        if name == "ProtoOASymbolByIdReq":
            self.symbol_by_id_sends.extend(int(sid) for sid in message.symbolId)
            return _symbols_list_res(self._by_id_entries)
        raise AssertionError(f"fake client got unexpected message {name}")


def _demo_client(
    position_specs: list[dict], **kw: Any
) -> CatalogFakeClient:
    """Demo wire shape: light list carries names but NO lotSize for ids
    1/2/4 (the bcb6b232 root cause), details round-trip proves nothing."""
    return CatalogFakeClient(
        reconcile=_reconcile_res(position_specs),
        symbols_list=_symbols_list_res(DEMO_SYMBOLS),
        **kw,
    )


class TestNameProvenResolvesRealSymbol:
    def test_position_on_name_proven_id_resolves_real_name(self):
        """EURUSD (id 1) has a proven name even with lotSize omitted —
        the position must carry the REAL symbol, never SYMBOL_1."""
        client = _demo_client(
            [{"position_id": "801", "symbol_id": 1, "volume": 100_000}]
        )
        positions = get_open_positions(client, ACCT)
        assert len(positions) == 1
        assert positions[0].symbol == "EURUSD"

    def test_no_missing_catalog_warning_for_name_proven_id(self, caplog):
        with caplog.at_level(logging.WARNING):
            get_open_positions(
                client := _demo_client(
                    [{"position_id": "802", "symbol_id": 2, "volume": 100_000}]
                ),
                ACCT,
            )
        assert not any(
            "missing from symbol catalog" in r.getMessage() for r in caplog.records
        ), "name-proven id must not hit the loud placeholder path"
        assert not any(
            "symbol repair" in r.getMessage() for r in caplog.records
        ), "catalog already carries the name — no repair round-trip needed"
        assert client.symbol_by_id_sends == [1, 2, 4], (
            "details round-trip still attempted to upgrade the missing lot "
            "(batched over all lot-unproven ids)"
        )


class TestFailClosedPreservedForUnknown:
    def test_genuinely_unknown_id_still_placeholders_loud(self, caplog):
        """An id with no proven name anywhere (not in the light list,
        unrepairable) keeps SYMBOL_<id> + the loud warning — fail-closed."""
        client = _demo_client(
            [{"position_id": "803", "symbol_id": 99, "volume": 100_000}]
        )
        with caplog.at_level(logging.WARNING):
            positions = get_open_positions(client, ACCT)
        pos = positions[0]
        assert pos.symbol == "SYMBOL_99"
        warnings = [
            r for r in caplog.records
            if "missing from symbol catalog" in r.message
        ]
        assert warnings, "unknown-id fallback must stay LOUD"
        assert "99" in warnings[0].getMessage()
        assert str(ACCT) in warnings[0].getMessage()


class TestLegacyScaleForNameOnlyEntry:
    def test_name_only_entry_uses_legacy_scale_with_loud_warning(self, caplog):
        """A (name, 0) catalog entry must NOT change volume scaling:
        100_000 wire units / legacy 100_000 contract = exactly 1.0 lots,
        and the new name-proven-lot-missing warning fires."""
        client = _demo_client(
            [{"position_id": "804", "symbol_id": 4, "volume": 100_000}]
        )
        with caplog.at_level(logging.WARNING):
            positions = get_open_positions(client, ACCT)
        pos = positions[0]
        assert pos.symbol == "USDJPY"
        assert pos.volume_lots == Decimal(100_000) / Decimal(_CONTRACT_SIZE)
        lot_warnings = [
            r for r in caplog.records
            if "lotSize missing" in r.getMessage()
        ]
        assert lot_warnings, "name-proven-lot-missing fallback must be LOUD"
        assert "USDJPY" in lot_warnings[0].getMessage()
        assert "4" in lot_warnings[0].getMessage()

    def test_name_only_entry_does_not_fire_placeholder_warning(self, caplog):
        """The two warning classes are distinct: legacy scale fires, the
        placeholder warning does not."""
        with caplog.at_level(logging.WARNING):
            get_open_positions(
                _demo_client(
                    [{"position_id": "805", "symbol_id": 1, "volume": 250_000}]
                ),
                ACCT,
            )
        assert any("lotSize missing" in r.getMessage() for r in caplog.records)
        assert not any(
            "missing from symbol catalog" in r.getMessage() for r in caplog.records
        )


class TestLotUpgradeViaDetails:
    def test_details_round_trip_upgrades_to_name_lot(self):
        """When the details round-trip DOES prove a lotSize, the entry is
        upgraded to (name, lot) and the wire lot becomes the scale
        authority — no legacy-scale warning."""
        client = _demo_client(
            [{"position_id": "806", "symbol_id": 1, "volume": 7_700_000}],
            by_id_entries=[{"symbol_id": 1, "name": "EURUSD", "lot_size": 10_000_000}],
        )
        positions = get_open_positions(client, ACCT)
        pos = positions[0]
        assert pos.symbol == "EURUSD"
        assert pos.volume_lots == Decimal("0.77"), (
            "upgraded lotSize (10_000_000) must be the scale authority"
        )
