"""Card 51f6e373 D4 — post-fill server-truth SL verification fold.

Covers the fail-loud replacement of the ~2922 'order-level SL/TP stands'
log-and-assume: late fill with missing server SL → ERROR + alert row +
health counter (positive evidence); server SL present → info path; broker
down → loud UNKNOWN log, NO fabricated pass/fail; dedup per position.

The engine is exercised at unit level (``__new__`` + the state the
verifier touches) — never the 4k-line constructor, never the live socket.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from ctrader_broker.errors import (
    BrokerProtocolError,
    BrokerUnavailableError,
)

from adapters.ctrader.forward_test_engine import (
    ForwardTestEngine,
    ForwardTestHealth,
)


class FakeSlBrokerClient:
    """BrokerClient stand-in injected at ctrader_broker.client.BrokerClient."""

    def __init__(self, rows: list[dict], error: Exception | None = None,
                 *args, **kwargs) -> None:
        self.rows = rows
        self.error = error
        self.positions_calls = 0

    def positions(self) -> dict:
        self.positions_calls += 1
        if self.error is not None:
            raise self.error
        return {
            "count": len(self.rows),
            "positions": self.rows,
            "as_of": "2026-11-25T02:40:00+00:00",
        }


def naked_server_row(pid: int = 306092629) -> dict:
    return {
        "position_id": pid,
        "symbol": "SYMBOL_1",
        "side": "sell",
        "sl": None,
        "tp": 3539.725,
        "unrealized_pnl": "-4.2",
    }


def protected_server_row(pid: int = 306092629) -> dict:
    return {
        "position_id": pid,
        "symbol": "SYMBOL_1",
        "side": "sell",
        "sl": 3545.725,
        "tp": 3539.725,
        "unrealized_pnl": "-4.2",
    }


def make_engine(tmp_path: Path) -> tuple[ForwardTestEngine, Path]:
    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._health = ForwardTestHealth()
    alerts = tmp_path / "position_sl_watchdog_alerts.jsonl"
    engine._position_sl_alerts_path = alerts
    engine._post_fill_sl_verified = set()
    engine._post_fill_sl_lock = threading.Lock()
    return engine, alerts


def install_client(monkeypatch, rows, error=None):
    import ctrader_broker.client as cb_client

    monkeypatch.setattr(
        cb_client, "BrokerClient",
        lambda *a, **k: FakeSlBrokerClient(rows, error),
    )


def test_missing_server_sl_fails_loud(monkeypatch, tmp_path) -> None:
    engine, alerts = make_engine(tmp_path)
    install_client(monkeypatch, [naked_server_row()])
    engine._verify_position_sl_post_fill(306092629, "bk-deadbeef")
    assert engine._health.post_fill_sl_verify_missing == 1
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    row = rows[-1]
    assert row["source"] == "forward_test_engine"
    assert row["severity"] == "CRITICAL"
    assert row["category"] == "post_fill_sl_missing"
    assert row["position_id"] == 306092629
    assert row["order_id"] == "bk-deadbeef"
    assert row["sl_server"] is None


def test_server_sl_present_is_info_path(monkeypatch, tmp_path) -> None:
    engine, alerts = make_engine(tmp_path)
    install_client(monkeypatch, [protected_server_row()])
    engine._verify_position_sl_post_fill(306092629, "bk-cafe")
    assert engine._health.post_fill_sl_verify_missing == 0
    assert not alerts.exists(), "no alert on a verified-protected position"


def test_closed_position_no_alert(monkeypatch, tmp_path) -> None:
    engine, alerts = make_engine(tmp_path)
    install_client(monkeypatch, [protected_server_row(pid=111)])
    engine._verify_position_sl_post_fill(306092629, "bk-closed")
    assert engine._health.post_fill_sl_verify_missing == 0
    assert not alerts.exists()


def test_broker_down_no_fabricated_verdict(monkeypatch, tmp_path) -> None:
    engine, alerts = make_engine(tmp_path)
    install_client(
        monkeypatch, [], error=BrokerUnavailableError("socket absent")
    )
    engine._verify_position_sl_post_fill(306092629, "bk-outage")
    assert engine._health.post_fill_sl_verify_missing == 0
    assert not alerts.exists(), "broker-down is UNKNOWN, never a fabricated pass/fail"


def test_protocol_error_no_fabricated_verdict(monkeypatch, tmp_path) -> None:
    engine, alerts = make_engine(tmp_path)
    install_client(monkeypatch, [], error=BrokerProtocolError("bad reply"))
    engine._verify_position_sl_post_fill(306092629, "bk-prot")
    assert engine._health.post_fill_sl_verify_missing == 0
    assert not alerts.exists()


def test_schedule_dedupes_per_position(monkeypatch, tmp_path) -> None:
    engine, _ = make_engine(tmp_path)
    seen: list[tuple[int, str]] = []
    done = threading.Event()

    def fake_verify(position_id: int, order_id: str) -> None:
        seen.append((position_id, order_id))
        done.set()

    monkeypatch.setattr(engine, "_verify_position_sl_post_fill", fake_verify)
    engine._schedule_post_fill_sl_verify(306092629, "bk-a")
    assert done.wait(timeout=5), "verifier thread must run"
    engine._schedule_post_fill_sl_verify(306092629, "bk-b")  # deduped
    engine._schedule_post_fill_sl_verify(306092628, "bk-c")  # different pid runs
    deadline = threading.Event()
    # Wait for the second (different-pid) verifier deterministically.
    for _ in range(100):
        if len(seen) >= 2:
            break
        deadline.wait(timeout=0.05)
    assert seen == [(306092629, "bk-a"), (306092628, "bk-c")], seen


def test_alert_write_failure_contained(monkeypatch, tmp_path) -> None:
    engine, _ = make_engine(tmp_path)
    engine._position_sl_alerts_path = tmp_path / "no-such-dir" / "sub" / "a.jsonl"
    # Path parent creation succeeds (mkdir parents), so force the OSError
    # differently: a directory where the file would be.
    (tmp_path / "no-such-dir" / "sub").mkdir(parents=True)
    (tmp_path / "no-such-dir" / "sub" / "a.jsonl").mkdir()
    engine._append_sl_alert({"severity": "CRITICAL", "category": "x"})
    # No exception escaped — containment is the contract.
