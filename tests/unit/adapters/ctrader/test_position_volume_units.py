"""Card B: broker position wire units have one read-side lots boundary."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
    assert pos.volume_lots is None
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

class _FakeOrderApi:
    def __init__(self, lots=None):
        self._lock = threading.RLock()
        self._symbol_lots = dict(lots or {})
        self._symbol_ids = {"EURUSD": 3, "USDJPY": 4, "XAUUSD": 99}
        self.fetches = 0

    def _ensure_symbol_lots(self, *, symbol_id):
        self.fetches += 1
        time.sleep(0.01)
        with self._lock:
            self._symbol_lots.update({
                3: 10_000_000, 4: 10_000_000, 99: 10_000
            })

class _RetryOrderApi(_FakeOrderApi):
    def __init__(self, lots=None, *, failures=0, reconnect_lots=None):
        super().__init__(lots)
        self.failures = failures
        self.reconnect_lots = reconnect_lots
        self.block = False
        self.resolve_started = threading.Event()
        self.resolve_release = threading.Event()

    def _ensure_symbol_lots(self, *, symbol_id):
        self.fetches += 1
        if self.block:
            self.resolve_started.set()
            self.resolve_release.wait(timeout=2)
        with self._lock:
            if self.failures:
                self.failures -= 1
                raise RuntimeError("catalog unavailable")
            self._symbol_lots.update(self.reconnect_lots or {
                3: 10_000_000, 4: 10_000_000, 99: 10_000,
            })


class _FakeSession:
    def __init__(self, api):
        self.api = api

    def _get_order_api(self):
        return self.api

def _single_position(session, account_id, *, timeout, lot_size_lookup,
                      symbol_catalog, **kwargs):
    return [_parse_one_position(
        _raw_position(7_700_000, 3),
        ctid_trader_account_id=account_id,
        lot_size_lookup=lot_size_lookup,
        symbol_catalog=symbol_catalog,
    )]


def _production_positions_fn(tmp_path, monkeypatch):
    import ctrader_broker.service as service
    from ctrader_broker.config import BrokerConfig

    data = tmp_path / "data"
    data.mkdir()
    (data / ".credentials").write_text(json.dumps({
        "version": 1, "client_id": "c", "client_secret": "s",
        "access_token": "a", "refresh_token": "r",
        "account_id": 49738376, "trader_login": 49738376,
    }))
    config = BrokerConfig(root=tmp_path, watch_interval_s=3600.0,
                          token_check_interval_s=3600.0)
    return service.build_components(config).positions_fn

def _fake_positions(session, account_id, *, timeout, lot_size_lookup,
                    symbol_catalog, **kwargs):
    rows = []
    for volume, symbol_id in ((7_700_000, 3), (5_000_000, 4), (1_700, 99)):
        row = _parse_one_position(
            _raw_position(volume, symbol_id),
            ctid_trader_account_id=account_id,
            lot_size_lookup=lot_size_lookup,
            symbol_catalog=symbol_catalog,
        )
        rows.append(row)
    return rows

def test_production_wiring_uses_per_symbol_lot_table(tmp_path, monkeypatch):
    import ctrader_broker.service as service
    monkeypatch.setattr(service, "get_open_positions", _fake_positions)
    fn = _production_positions_fn(tmp_path, monkeypatch)
    rows = fn(_FakeSession(_FakeOrderApi()), 49738376, timeout=1)
    assert [row.volume_lots for row in rows] == [
        Decimal("0.77"), Decimal("0.5"), Decimal("0.17")
    ]

def test_production_positions_warm_reads_do_not_fetch(tmp_path, monkeypatch):
    import ctrader_broker.service as service
    monkeypatch.setattr(service, "get_open_positions", _fake_positions)
    api = _FakeOrderApi({3: 10_000_000, 4: 10_000_000, 99: 10_000})
    fn = _production_positions_fn(tmp_path, monkeypatch)
    session = _FakeSession(api)
    for _ in range(20):
        fn(session, 49738376, timeout=1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: fn(session, 49738376, timeout=1), range(8)))
    assert api.fetches == 0

def test_production_positions_cold_reads_single_flight(tmp_path, monkeypatch):
    import ctrader_broker.service as service
    monkeypatch.setattr(service, "get_open_positions", _fake_positions)
    api = _FakeOrderApi()
    fn = _production_positions_fn(tmp_path, monkeypatch)
    session = _FakeSession(api)
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(lambda _: fn(session, 49738376, timeout=1), range(8)))
    assert api.fetches == 1
    assert all(
        row.volume_lots_proven
        and row.volume_lots in {Decimal("0.77"), Decimal("0.5"), Decimal("0.17")}
        for result in rows for row in result
    )

def test_production_positions_unresolved_lot_is_marked_unproven(tmp_path, monkeypatch):
    import ctrader_broker.service as service
    def unresolved(session, account_id, *, timeout, lot_size_lookup,
                   symbol_catalog, **kwargs):
        return [_parse_one_position(
            _raw_position(7_700_000, 3),
            ctid_trader_account_id=account_id,
            lot_size_lookup=lambda _: 0,
            symbol_catalog={3: ("EURUSD", 0)},
        )]
    monkeypatch.setattr(service, "get_open_positions", unresolved)
    fn = _production_positions_fn(tmp_path, monkeypatch)
    row = fn(_FakeSession(_FakeOrderApi()), 49738376, timeout=1)[0]
    assert row.volume_lots_proven is False


def test_failed_cold_resolve_is_retried_on_next_read(tmp_path, monkeypatch):
    import ctrader_broker.service as service
    monkeypatch.setattr(service, "get_open_positions", _single_position)
    api = _RetryOrderApi(failures=1)
    fn = _production_positions_fn(tmp_path, monkeypatch)
    session = _FakeSession(api)
    first = fn(session, 49738376, timeout=1)
    assert all(not row.volume_lots_proven for row in first)
    second = fn(session, 49738376, timeout=1)
    assert [row.volume_lots for row in second] == [Decimal("0.77")]
    assert api.fetches == 2


def test_reconnect_cache_reset_invalidates_attempted_symbols(tmp_path, monkeypatch):
    import ctrader_broker.service as service
    monkeypatch.setattr(service, "get_open_positions", _single_position)
    api = _RetryOrderApi()
    fn = _production_positions_fn(tmp_path, monkeypatch)
    session = _FakeSession(api)
    fn(session, 49738376, timeout=1)
    assert api.fetches == 1
    with api._lock:
        api._symbol_lots.clear()
    fn(session, 49738376, timeout=1)
    assert api.fetches == 2


def test_failed_cold_resolve_wakes_concurrent_reader(tmp_path, monkeypatch):
    import ctrader_broker.service as service
    monkeypatch.setattr(service, "get_open_positions", _single_position)
    api = _RetryOrderApi(failures=1)
    fn = _production_positions_fn(tmp_path, monkeypatch)
    session = _FakeSession(api)
    api.block = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(fn, session, 49738376, timeout=1) for _ in range(2)]
        assert api.resolve_started.wait(timeout=1)
        api.resolve_release.set()
        results = [future.result() for future in futures]
    assert all(
        not row.volume_lots_proven and row.volume_lots is None
        for result in results for row in result
    )
    assert api.fetches == 1
