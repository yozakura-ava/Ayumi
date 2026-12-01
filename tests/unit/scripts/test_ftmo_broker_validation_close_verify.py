"""Card 008ddaa6 — ftmo_broker_validation.py close-verify + flat legs.

Contract pinned here (fake IPC ONLY — no real socket, no live broker,
no credentials store touched):
- legs are flat by construction: one BUY + one SELL of the same volume
  per round, both closed and CLOSE-VERIFIED before the next round;
- an odd per-pair order shape is refused loudly BEFORE any order;
- a residual tracked position after close -> ResidualPositionError with
  the exact residual row printed and 6+ digit ids MASKED (HR55);
- protective SL/TP amended post-fill; amend failure -> defensive close
  + loud refusal;
- ledger rows written (masked) in addition to results.json.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src" / "forex_bot"))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

ftmo = importlib.import_module("ftmo_broker_validation")


class FakeFeed:
    """Fake order-transport feed — journals fills, tracks open positions."""

    def __init__(self, *, amend_ok: bool = True, fail_close_for: set[int] | None = None):
        self._journal: list[dict] = []
        self.open_positions: list[SimpleNamespace] = []
        self._next_pid = 1
        self.amend_ok = amend_ok
        self.amends: list[dict] = []
        self.closes: list[dict] = []
        self.fail_close_for = fail_close_for or set()
        self.stopped = False

    def get_last_price(self, pair):
        return {"bid": 1.1000, "ask": 1.1001}

    def send_market_order(self, symbol, side, volume, *, comment=""):
        pid = self._next_pid
        self._next_pid += 1
        self._journal.append(
            {
                "ts": "2026-12-01T00:00:00+00:00",
                "symbol": symbol,
                "side": side,
                "lots": volume,
                "order_id": f"oid-{pid}",
                "position_id": pid,
                "filled_price": 1.10005,
                "status": "FILLED",
                "reason": "",
            }
        )
        self.open_positions.append(
            SimpleNamespace(
                position_id=pid,
                symbol=symbol,
                side=side.upper(),
                volume_lots=Decimal(str(volume)),
            )
        )
        return True

    def seam_journal(self):
        return list(self._journal)

    def name_to_id(self):
        return {"EURUSD": 1, "GBPUSD": 2}

    def amend_sl_tp(self, position_id, sl, tp, *, symbol_id=None):
        self.amends.append({"position_id": position_id, "sl": sl, "tp": tp})
        return self.amend_ok

    def close_position(self, position_id, volume, *, symbol_id=None):
        self.closes.append({"position_id": position_id, "volume": volume})
        if position_id in self.fail_close_for:
            return False
        self.open_positions = [
            p for p in self.open_positions if p.position_id != position_id
        ]
        return True

    def reconcile(self):
        return list(self.open_positions)

    def stop(self):
        self.stopped = True


class FakeSession(ftmo.FTMOBrokerSession):
    """Real close-verify logic, fake feed, no credentials."""

    def __init__(self, feed: FakeFeed):
        self._feed = feed  # bypass credential-loading __init__ (fake IPC only)

    async def connect(self, pairs=None):
        return None

    def disconnect(self):
        self._feed.stop()

    async def sample_spread(self, pair, duration_seconds=30.0):
        return []


@pytest.fixture(autouse=True)
def _no_daemon(monkeypatch):
    # Fake IPC: the daemon dial is "unreachable" unless a test overrides.
    monkeypatch.setattr(ftmo, "_daemon_positions", lambda: None)


@pytest.fixture(autouse=True)
def _ledger_and_results_isolated(tmp_path, monkeypatch):
    """Redirect ledger AND results writes to tmp — the repo data guard
    (tests/conftest.py) hard-fails any write under <repo>/data/.
    """
    monkeypatch.setattr(ftmo, "LEDGER_FILE", tmp_path / "validation_ledger.jsonl")
    monkeypatch.setattr(ftmo, "RESULTS_FILE", tmp_path / "results.json")
    monkeypatch.setattr(ftmo, "OUTPUT_DIR", tmp_path)


def _run(session, pairs, conditions, per_condition):
    return asyncio.run(ftmo._run_flat_legs(session, pairs, conditions, per_condition))


def test_clean_flat_to_flat_passes_and_ledger_rows_masked(tmp_path):
    feed = FakeFeed()
    feed._next_pid = 987654000  # 6+ digit position ids exercise HR55 masking
    session = FakeSession(feed)
    orders = _run(session, ["EURUSD"], ["low_volatility"], 4)
    assert len(orders) == 4
    assert all(o.status == "filled" for o in orders)
    assert [o.side for o in orders] == ["buy", "sell", "buy", "sell"]
    # flat by construction: nothing left open on the fake feed session
    assert feed.open_positions == []
    # every fill got a protective SL/TP amend
    assert len(feed.amends) == 4
    amend = feed.amends[0]
    assert amend["sl"] < 1.10005 < amend["tp"]  # buy: SL below / TP above
    sell_amend = feed.amends[1]
    assert sell_amend["sl"] > 1.10005 > sell_amend["tp"]  # sell inverted
    # ledger written, one row per leg, ids masked
    ledger_path = tmp_path / "validation_ledger.jsonl"
    rows = [json.loads(line) for line in ledger_path.read_text().splitlines()]
    assert len(rows) == 4
    assert all(r["closed"] and r["close_verified"] for r in rows)
    text = ledger_path.read_text()
    assert "****" in text


def test_residual_position_fails_loud_with_masked_row(monkeypatch):
    feed = FakeFeed()
    session = FakeSession(feed)
    residual_pid = 987654321  # 6+ digits — must never appear unmasked
    # The leg close "succeeded" on the script's session, but the broker
    # IPC read still shows the position open — exactly the hedging drift
    # the 2026-11-27 incident exposed.
    monkeypatch.setattr(
        ftmo,
        "_daemon_positions",
        lambda: [
            {
                "position_id": residual_pid,
                "symbol": "EURUSD",
                "side": "BUY",
                "volume_lots": "0.01",
            }
        ],
    )
    with pytest.raises(ftmo.ResidualPositionError) as exc:
        _run(session, ["EURUSD"], ["low_volatility"], 2)
    msg = str(exc.value)
    assert "residual position" in msg.lower()
    assert "MANUAL CLEANUP REQUIRED" in msg
    assert str(residual_pid) not in msg, "6+ digit id must be masked"
    assert "****21" in msg


def test_odd_per_pair_shape_refused_before_any_order():
    feed = FakeFeed()
    session = FakeSession(feed)
    with pytest.raises(RuntimeError) as exc:
        _run(session, ["EURUSD"], ["low_volatility"], 3)
    assert "odd per-pair order shape" in str(exc.value)
    assert "NET RESIDUAL" in str(exc.value)
    assert feed._journal == [], "refusal must precede ANY order"
    assert feed.open_positions == []


def test_amend_failure_closes_defensively_and_refuses():
    feed = FakeFeed(amend_ok=False)
    session = FakeSession(feed)
    with pytest.raises(RuntimeError) as exc:
        _run(session, ["EURUSD"], ["low_volatility"], 2)
    assert "amend failed" in str(exc.value)
    assert "defensively" in str(exc.value)
    # the naked first leg was closed before refusing
    assert len(feed.closes) >= 1
    assert feed.open_positions == []


def test_close_failed_refuses():
    feed = FakeFeed()
    feed._next_pid = 987654000  # 6+ digit position ids exercise HR55 masking
    session = FakeSession(feed)
    first_pid = 987654000
    feed.fail_close_for = {first_pid}
    with pytest.raises(RuntimeError) as exc:
        _run(session, ["EURUSD"], ["low_volatility"], 2)
    assert "close failed" in str(exc.value)
    assert "****" in str(exc.value)


def test_mask_id_contract():
    assert ftmo.mask_id(987654321) == "****21"
    assert ftmo.mask_id("1234567") == "****67"
    assert ftmo.mask_id(12345) == "12345"  # 5 digits pass through
    assert ftmo.mask_id(None) == "None"
    assert ftmo.mask_id("oid-1") == "oid-1"  # non-numeric untouched


def test_read_open_positions_uses_daemon_rows_when_answered(monkeypatch):
    feed = FakeFeed()
    feed.send_market_order("EURUSD", "buy", 0.01)
    session = FakeSession(feed)
    monkeypatch.setattr(
        ftmo,
        "_daemon_positions",
        lambda: [{"position_id": 42, "symbol": "EURUSD", "side": "SELL", "volume_lots": "0.01"}],
    )
    rows = session.read_open_positions()
    assert [r["position_id"] for r in rows] == [42]


def test_close_verify_any_open_position_fails_loud(caplog):
    import logging

    feed = FakeFeed()
    feed.send_market_order("EURUSD", "buy", 0.01)
    session = FakeSession(feed)
    tracked = [feed.open_positions[0].position_id]
    # tracked residual (close did not land)
    with pytest.raises(ftmo.ResidualPositionError):
        session.close_verify(tracked)
    # untracked residual (hedging drift / foreign position) also fails loud
    feed.open_positions = [
        SimpleNamespace(position_id=555555, symbol="GBPUSD", side="SELL",
                        volume_lots=Decimal("0.01"))
    ]
    with caplog.at_level(logging.ERROR, logger="ftmo_validation"):
        with pytest.raises(ftmo.ResidualPositionError) as exc:
            session.close_verify([])
    assert "unexpected-open" in caplog.text
    assert "****55" in str(exc.value)
