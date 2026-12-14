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


# --- card 70d0e67d: multi-account (slot B / account 49738376) coverage ---

ACCOUNT_B = "49738376"


def test_account_b_naked_position_alerts_and_names_account(tmp_path) -> None:
    """A stop-less position on slot B produces a HIGH alert naming 49738376."""
    ledger_b = tmp_path / "ledger_b.jsonl"
    ledger_b.write_text(
        json.dumps(
            {
                "position_id": 310487046,
                "sl_price": 158.50,
                "risk_amount": 80.0,
                "exit_reason": "open",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    naked_b = naked_row(pid=310487046)
    naked_b["symbol"] = "USDJPY"
    naked_b["account_id"] = 49738376
    alerts = tmp_path / "alerts.jsonl"
    out = io.StringIO()
    code = wd.sweep(
        FakeBrokerClient([naked_b]),
        alerts_path=alerts,
        daily_cap_ccy=None,
        ledgers={ACCOUNT_B: ledger_b},
        out=out,
    )
    assert code == 1, out
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    missing = [r for r in rows if r["category"] == "position_sl_missing"]
    assert len(missing) == 1, rows
    assert missing[0]["severity"] == "HIGH"
    assert missing[0]["position_id"] == 310487046
    assert missing[0]["account"] == ACCOUNT_B
    assert "ledger[49738376]=intents=1" in out.getvalue()


def test_named_account_ledger_missing_is_typed_high_refusal(tmp_path) -> None:
    """Named-account ledger absent: typed HIGH refusal row + exit 1, not silence."""
    alerts = tmp_path / "alerts.jsonl"
    out = io.StringIO()
    code = wd.sweep(
        FakeBrokerClient([protected_row()]),
        alerts_path=alerts,
        daily_cap_ccy=None,
        ledgers={ACCOUNT_B: tmp_path / "does-not-exist.jsonl"},
        out=out,
    )
    assert code == 1, out
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    refusals = [r for r in rows if r["category"] == "position_sl_watchdog_ledger_missing"]
    assert len(refusals) == 1, rows
    assert refusals[0]["severity"] == "HIGH"
    assert refusals[0]["account"] == ACCOUNT_B
    assert "REFUSED" in refusals[0]["note"]
    assert "ledger[49738376]=REFUSED" in out.getvalue()


def test_slot_a_bare_ledger_absent_stays_best_effort_no_alert(tmp_path) -> None:
    """Slot A (bare legacy --ledger PATH, absent file) is unchanged: no alert."""
    code, out, rows, _ = sweep(FakeBrokerClient([protected_row()]), tmp_path)
    assert code == 0, out
    assert rows == []
    assert "UNAVAILABLE (intent ledger not found)" in out


def test_parse_ledger_args_named_and_legacy() -> None:
    named, legacy = wd.parse_ledger_args(
        ["46877902=/tmp/a.jsonl", "49738376=/tmp/b.jsonl", "/tmp/legacy.jsonl"]
    )
    assert legacy == Path("/tmp/legacy.jsonl")
    assert named == {
        "46877902": Path("/tmp/a.jsonl"),
        "49738376": Path("/tmp/b.jsonl"),
    }
    with pytest.raises(ValueError):
        wd.parse_ledger_args(["46877902=/tmp/a.jsonl", "46877902=/tmp/a2.jsonl"])
    with pytest.raises(ValueError):
        wd.parse_ledger_args(["=/tmp/x.jsonl"])


def test_exit_codes_documented_and_breach_semantics(tmp_path) -> None:
    """AC3: docstring documents exit codes; INFO rows do not flip the exit."""
    assert "Exit codes" in wd.__doc__
    assert "3  broker unavailable" in wd.__doc__
    # INFO-only diff alert → exit 0 (documented 'INFO rows do not flip it').
    ledger = tmp_path / "ledger_b.jsonl"
    ledger.write_text(
        json.dumps({"position_id": 306092628, "sl_price": 1.09750,
                    "exit_reason": "open"})
        + "\n",
        encoding="utf-8",
    )
    alerts2 = tmp_path / "alerts2.jsonl"
    out2 = io.StringIO()
    code2 = wd.sweep(
        FakeBrokerClient([protected_row()]),
        alerts_path=alerts2,
        daily_cap_ccy=None,
        ledgers={ACCOUNT_B: ledger},
        out=out2,
    )
    assert code2 == 0, out2.getvalue()


def test_broker_open_membership_ignores_ledger_close_and_unknown(tmp_path) -> None:
    """AC1/AC2: broker-open rows are checked even without open ledger intent."""
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps({"position_id": 306092629, "sl_price": 3544.0,
                                  "exit_reason": "close"}) + "\n")
    code, out, rows, _ = sweep(FakeBrokerClient([naked_row()]), tmp_path,
                               ledger_path=ledger)
    assert code == 1, out
    assert any(r["category"] == "position_sl_missing" for r in rows)


def test_unknown_broker_open_position_without_ledger_alerts(tmp_path) -> None:
    """AC2: a broker position absent from the ledger is still naked."""
    code, _, rows, _ = sweep(FakeBrokerClient([naked_row()]), tmp_path)
    assert code == 1
    assert any(r["position_id"] == 306092629 for r in rows
               if r["category"] == "position_sl_missing")


def test_broker_failure_says_stops_unverified(tmp_path, capsys) -> None:
    """AC3: failed broker reads are loud and explicitly unverified."""
    code, _, _, _ = sweep(FakeBrokerClient([], error=BrokerUnavailableError("down")), tmp_path)
    assert code != 0
    assert "stops unverified" in capsys.readouterr().err.lower()
