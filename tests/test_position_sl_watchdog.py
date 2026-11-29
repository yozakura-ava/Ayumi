"""Card 51f6e373 D3 — position-SL watchdog (read-only; fake broker only).

* naked fixture → exactly ONE position_sl_missing alert row + exit 1;
* all-protected → zero alert rows, exit 0;
* zero open positions → idle no-op, exit 0, no rows;
* broker-down fake → nonzero exit + loud broker_down alert row;
* daily-cap breach → CRITICAL cap row + exit 1;
* floating loss vs ledger intent currency risk (1x/3x thresholds);
* --interval-min above the 30-min ceiling refuses at startup (exit 2).
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest
from ctrader_broker.errors import BrokerUnavailableError

SCRIPTS_OPS = Path(__file__).resolve().parent.parent / "scripts" / "ops"
for _p in (str(SCRIPTS_OPS),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import position_sl_watchdog as wd  # noqa: E402


class FakeBrokerClient:
    def __init__(self, rows: list[dict], error: Exception | None = None) -> None:
        self.rows = rows
        self.error = error

    def positions(self) -> dict:
        if self.error is not None:
            raise self.error
        return {
            "count": len(self.rows),
            "positions": self.rows,
            "as_of": "2026-11-25T02:30:00+00:00",
        }


def protected_row(pid: int = 306092628, pnl: str = "12.4") -> dict:
    return {
        "position_id": pid,
        "symbol": "SYMBOL_1",
        "side": "sell",
        "volume_lots": 0.5,
        "entry_price": 1.09593,
        "sl": 1.09693,
        "tp": 1.09493,
        "unrealized_pnl": pnl,
    }


def naked_row(pid: int = 306092629) -> dict:
    return {
        "position_id": pid,
        "symbol": "SYMBOL_1",
        "side": "sell",
        "volume_lots": 0.17,
        "entry_price": 3542.725,
        "sl": None,
        "tp": 3539.725,
        "unrealized_pnl": "-51.0",
    }


def sweep(client, tmp_path: Path, argv: list[str] | None = None,
          ledger_path: Path | None = None):
    alerts = tmp_path / "alerts.jsonl"
    out = io.StringIO()
    code = wd.sweep(
        client,
        alerts_path=alerts,
        ledger_path=ledger_path or (tmp_path / "no-ledger.jsonl"),
        daily_cap_ccy=None,
        out=out,
    )
    rows = []
    if alerts.exists():
        rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    return code, out.getvalue(), rows, alerts


def test_naked_fixture_one_alert_row_exit_1(tmp_path) -> None:
    code, out, rows, alerts = sweep(FakeBrokerClient([naked_row()]), tmp_path)
    assert code == 1, out
    missing = [r for r in rows if r["category"] == "position_sl_missing"]
    assert len(missing) == 1, rows
    assert missing[0]["severity"] == "HIGH"
    assert missing[0]["position_id"] == 306092629
    assert missing[0]["source"] == "position_sl_watchdog"
    assert "ts" in missing[0]


def test_all_protected_zero_rows_exit_0(tmp_path) -> None:
    code, out, rows, _ = sweep(FakeBrokerClient([protected_row()]), tmp_path)
    assert code == 0, out
    assert rows == []
    assert "naked=0" in out


def test_zero_positions_idle_noop(tmp_path) -> None:
    code, out, rows, _ = sweep(FakeBrokerClient([]), tmp_path)
    assert code == 0, out
    assert rows == []
    assert "idle no-op" in out


def test_broker_down_loud_alert_nonzero_exit(tmp_path) -> None:
    code, out, rows, _ = sweep(
        FakeBrokerClient([], error=BrokerUnavailableError("refused — DOWN")),
        tmp_path,
    )
    assert code == 3
    assert any(r["category"] == "position_sl_watchdog_broker_down" for r in rows)
    assert rows and rows[-1]["severity"] == "HIGH"
    assert "state UNKNOWN" in rows[-1]["note"]


def test_daily_cap_breach_critical_exit_1(tmp_path) -> None:
    alerts = tmp_path / "alerts.jsonl"
    out = io.StringIO()
    code = wd.sweep(
        FakeBrokerClient([protected_row(pnl="-1500.0")]),
        alerts_path=alerts,
        ledger_path=tmp_path / "no-ledger.jsonl",
        daily_cap_ccy=1000.0,
        out=out,
    )
    assert code == 1, out
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    breach = [r for r in rows if r["category"] == "daily_cap_breach"]
    assert len(breach) == 1
    assert breach[0]["severity"] == "CRITICAL"
    assert breach[0]["aggregate_unrealized_pnl"] == -1500.0


def test_daily_cap_unavailable_named_without_cap(tmp_path) -> None:
    code, out, rows, _ = sweep(FakeBrokerClient([protected_row()]), tmp_path)
    assert code == 0
    assert "UNAVAILABLE" in out
    assert "not fabricated" in out


def test_floating_loss_thresholds_from_ledger_risk(tmp_path, monkeypatch) -> None:
    """Ledger intent carries currency risk_amount: 1x → HIGH, 3x → CRITICAL."""
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "position_id": 306092628,
                "sl_price": 1.09693,
                "risk_amount": 100.0,
                "exit_reason": "open",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    alerts = tmp_path / "alerts.jsonl"
    out = io.StringIO()
    code = wd.sweep(
        FakeBrokerClient([protected_row(pnl="-350.0")]),
        alerts_path=alerts,
        ledger_path=ledger,
        daily_cap_ccy=None,
        out=out,
    )
    assert code == 1, out
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    crit = [r for r in rows if r["category"] == "floating_loss_3x_intended_max"]
    assert len(crit) == 1
    assert crit[0]["recommendation"].startswith("close-at-market")

    # 1x breach: HIGH only.
    alerts.write_text("")
    code, out, rows, _ = sweep(
        FakeBrokerClient([protected_row(pnl="-120.0")]),
        tmp_path,
        ledger_path=ledger,
    )
    high = [r for r in rows if r["category"] == "floating_loss_past_intended_max"]
    assert code == 1
    assert len(high) == 1
    assert high[0]["severity"] == "HIGH"


def test_sl_differs_from_intent_is_info_not_breach(tmp_path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        json.dumps(
            {"position_id": 306092628, "sl_price": 1.09750, "exit_reason": "open"}
        )
        + "\n",
        encoding="utf-8",
    )
    code, out, rows, _ = sweep(
        FakeBrokerClient([protected_row()]),
        tmp_path,
        ledger_path=ledger,
    )
    info = [r for r in rows if r["category"] == "position_sl_differs_from_intent"]
    assert len(info) == 1
    assert info[0]["severity"] == "INFO"
    assert code == 0  # informational, not a breach


def test_interval_above_ceiling_refuses(tmp_path, capsys) -> None:
    code = wd.run(
        ["--loop", "--interval-min", "45", "--alerts", str(tmp_path / "a.jsonl")],
        out=io.StringIO(),
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "CEILING" in err
