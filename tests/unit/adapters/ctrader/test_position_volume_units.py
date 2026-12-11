"""Card B: broker position wire units have one read-side lots boundary."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from adapters.ctrader.account_state import _parse_one_position
from adapters.ctrader.ladder import L2_DEFAULT_CONFIG, LadderState, evaluate_rung


def _raw_position(volume: int, symbol_id: int = 3):
    return SimpleNamespace(
        positionId="310428184",
        positionStatus=1,
        price=1.08,
        stopLoss=1.07,
        takeProfit=1.10,
        tradeData=SimpleNamespace(
            symbolId=symbol_id,
            volume=volume,
            tradeSide=1,
            openTimestamp=1_764_500_000_000,
        ),
    )


def test_proven_wire_volume_crosses_boundary_once_as_lots():
    pos = _parse_one_position(
        _raw_position(7_700_000),
        ctid_trader_account_id=49738376,
        symbol_catalog={3: ("EURUSD", 10_000_000)},
    )
    assert pos is not None
    assert pos.volume_lots == Decimal("0.77")
    assert pos.volume_lots_proven is True


def test_unproven_wire_volume_is_not_guessed():
    pos = _parse_one_position(
        _raw_position(7_700_000, symbol_id=4),
        ctid_trader_account_id=49738376,
        symbol_catalog={4: ("USDJPY", 0)},
    )
    assert pos is not None
    assert pos.volume_lots == Decimal("77")
    assert pos.volume_lots_proven is False


def test_rehydrated_half_lot_position_has_quarter_lot_rung_one_slice():
    state = LadderState(
        position_id="310580201",
        entry_price=100.0,
        risk_dist=1.0,
        side="long",
        original_volume=0.5,
        remaining_volume=0.5,
    )
    order = evaluate_rung(L2_DEFAULT_CONFIG, state, bid=100.5, ask=100.6)
    assert order is not None
    assert order.volume == pytest.approx(0.25)


def test_eleven_seventy_seven_unit_positions_do_not_become_77_lots():
    rows = [
        _parse_one_position(
            _raw_position(77, symbol_id=3),
            ctid_trader_account_id=49738376,
            symbol_catalog={3: ("EURUSD", 100)},
        )
        for _ in range(11)
    ]
    assert sum(float(p.volume_lots) for p in rows if p and p.volume_lots) == pytest.approx(8.47)

@pytest.mark.parametrize(
    ("symbol_id", "volume", "lot_size", "expected"),
    [(3, 7_700_000, 10_000_000, Decimal("0.77")),
     (3, 5_000_000, 10_000_000, Decimal("0.5")),
     (99, 1_700, 10_000, Decimal("0.17"))],
)
def test_live_parser_uses_send_path_lot_table(symbol_id, volume, lot_size, expected):
    pos = _parse_one_position(
        _raw_position(volume, symbol_id=symbol_id),
        ctid_trader_account_id=49738376,
        # The parser must prefer the send-path table even if a stale catalog
        # entry exposes the legacy divisor.
        symbol_catalog={symbol_id: ("XAUUSD" if symbol_id == 99 else "EURUSD", 100_000)},
        lot_size_lookup=lambda sid: lot_size if sid == symbol_id else 0,
    )
    assert pos is not None
    assert pos.volume_lots == expected
    assert pos.volume_lots_proven is True
