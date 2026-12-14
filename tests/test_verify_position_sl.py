"""Card 51f6e373 D1 — server-truth SL verifier.

Mock-IPC fixtures ONLY (never the live socket, never duckdb):

* naked fixture (sl=None) → naked set printed + nonzero exit;
* protected fixture → exit 0;
* ledger reconciliation: server-closed-but-ledger-open prints as mismatch
  rows WITHOUT fabricating exits;
* ledger absent → reconciliation UNAVAILABLE (named), server-presence
  verdict unaffected;
* broker down → exit 3 (fail-closed, loud).

RULE #1 honored: the only "broker" here is an in-process fake.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest
from ctrader_broker.errors import BrokerUnavailableError

SCRIPTS_OPS = Path(__file__).resolve().parent.parent / "scripts" / "ops"
if str(SCRIPTS_OPS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_OPS))

import verify_position_sl as vps  # noqa: E402


class FakeBrokerClient:
    """In-process BrokerClient stand-in: canned positions rows."""

    def __init__(self, rows: list[dict], error: Exception | None = None) -> None:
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
            "as_of": "2026-11-25T02:00:00+00:00",
        }


def naked_row(pid: int = 306092629) -> dict:
    """The incident shape: open short with NO server SL (symbol-dict gap
    renders SYMBOL_1 — the join key is position_id)."""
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


def protected_row(pid: int = 306092628, sl: float = 1.09693) -> dict:
    return {
        "position_id": pid,
        "symbol": "SYMBOL_1",
        "side": "sell",
        "volume_lots": 0.5,
        "entry_price": 1.09593,
        "sl": sl,
        "tp": 1.09493,
        "unrealized_pnl": "12.4",
    }


def write_ledger(path: Path, rows: list[dict]) -> Path:
    path.write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )
    return path


def run(client, argv: list[str], tmp_path: Path) -> tuple[int, str, Path]:
    out = io.StringIO()
    events = tmp_path / "sl_verify_events.jsonl"
    code = vps.run(
        argv + ["--events", str(events)],
        out=out,
        client=client,
    )
    return code, out.getvalue(), events


def test_naked_fixture_exit_1_named(tmp_path) -> None:
    code, out, _ = run(
        FakeBrokerClient([naked_row(), protected_row()]),
        ["--ledger", str(tmp_path / "missing.jsonl")],
        tmp_path,
    )
    assert code == 1, out
    assert "NAKED SET (no server-side SL):" in out
    assert "[306092629]" in out
    assert "IMMEDIATE ATTENTION REQUIRED" in out
    # The protected sibling still reports verified.
    assert "sl_verified=True" in out


def test_protected_fixture_exit_0(tmp_path) -> None:
    code, out, _ = run(
        FakeBrokerClient([protected_row()]),
        ["--ledger", str(tmp_path / "missing.jsonl")],
        tmp_path,
    )
    assert code == 0, out
    assert "NAKED SET: empty" in out
    assert "naked=0" in out


def test_ledger_reconciliation_mismatch_rows_without_fabricated_exits(tmp_path) -> None:
    """Ledger marks 999 open; the server no longer lists it → mismatch row
    ONLY (no fabricated exit record, no fabricated sl_server)."""
    ledger = write_ledger(
        tmp_path / "ledger.jsonl",
        [
            {
                "trade_id": 306092628,
                "sl_price": 1.09693,
                "entry_price": 1.09593,
                "symbol": "EURUSD",
                "exit_reason": "open",
            },
            {
                "trade_id": 999,
                "sl_price": 100.0,
                "symbol": "XAUUSD",
                "exit_reason": "open",
            },
        ],
    )
    code, out, events = run(
        FakeBrokerClient([protected_row()]), ["--ledger", str(ledger)], tmp_path
    )
    assert code == 0, out  # mismatch rows do NOT drive the naked verdict
    assert "MISMATCH [999]" in out
    assert "server_closed_ledger_open" in out
    assert "exits are NOT fabricated" in out
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    kinds = {r["event"] for r in rows}
    assert "sl_verify_mismatch" in kinds
    assert kinds <= {"sl_verify", "sl_verify_mismatch"}
    # No fabricated server row for 999 anywhere in the events.
    assert not any(r.get("position_id") == 999 and "sl_server" in r for r in rows)


def test_ledger_match_join_on_position_id_despite_symbol_gap(tmp_path) -> None:
    """Symbol renders SYMBOL_1 server-side; intent join is on position_id."""
    ledger = write_ledger(
        tmp_path / "ledger.jsonl",
        [
            {
                "position_id": 306092628,
                "sl_price": 1.09693,
                "exit_reason": "open",
            }
        ],
    )
    code, out, events = run(
        FakeBrokerClient([protected_row()]), ["--ledger", str(ledger)], tmp_path
    )
    assert code == 0, out
    assert "sl_intended=1.09693" in out
    assert "sl_matches_intent=True" in out
    assert "reconciliation=matched" in out


def test_ledger_absent_named_unavailable_verdict_unaffected(tmp_path) -> None:
    code, out, _ = run(
        FakeBrokerClient([protected_row()]),
        ["--ledger", str(tmp_path / "nope.jsonl")],
        tmp_path,
    )
    assert code == 0, out
    assert "LEDGER RECONCILIATION: UNAVAILABLE" in out
    assert "sl_verified=True" in out


def test_broker_down_exit_3_fail_closed(tmp_path, capsys) -> None:
    code, out, _ = run(
        FakeBrokerClient([], error=BrokerUnavailableError("socket absent — DOWN")),
        ["--ledger", str(tmp_path / "nope.jsonl")],
        tmp_path,
    )
    assert code == 3
    assert out == "", "stdout stays empty on the fail-closed path"
    assert "BROKER DOWN" in capsys.readouterr().err


def test_events_appended_with_verify_flag(tmp_path) -> None:
    _, _, events = run(
        FakeBrokerClient([naked_row(), protected_row()]),
        ["--ledger", str(tmp_path / "nope.jsonl")],
        tmp_path,
    )
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    assert {r["event"] for r in rows} == {"sl_verify"}
    by_pid = {r["position_id"]: r for r in rows}
    assert by_pid[306092629]["naked"] is True
    assert by_pid[306092629]["sl_verified"] is False
    assert by_pid[306092628]["naked"] is False
    assert by_pid[306092628]["sl_verified"] is True
    assert by_pid[306092628]["reconciliation"] == "unavailable"


def test_sl_matches_intent_half_tick_tolerance_not_exact_equality(tmp_path) -> None:
    """Live defect (orchestrator-confirmed 2026-11-25): exact float equality
    marked broker-quantized-but-semantically-exact SLs as mismatches
    (server 1.09693 vs intended 1.0969349999999998 -> False). Half-tick
    Decimal tolerance: quantized-exact -> True; a real 4.3e-4 displacement
    (1.09650 vs 1.09693) stays False."""
    ledger = write_ledger(
        tmp_path / "ledger.jsonl",
        [
            {"position_id": 306092628, "sl_price": 1.0969349999999998,
             "exit_reason": "open"},
            {"position_id": 306096520, "sl_price": 1.09650, "exit_reason": "open"},
        ],
    )
    code, out, events = run(
        FakeBrokerClient(
            [
                protected_row(pid=306092628, sl=1.09693),
                protected_row(pid=306096520, sl=1.09693),
            ]
        ),
        ["--ledger", str(ledger)],
        tmp_path,
    )
    assert code == 0, out
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    by_pid = {
        r["position_id"]: r for r in rows if r["event"] == "sl_verify"
    }
    assert by_pid[306092628]["sl_matches_intent"] is True
    assert by_pid[306096520]["sl_matches_intent"] is False
    assert "sl_matches_intent=True" in out
    assert "sl_matches_intent=False" in out


def test_verifier_scopes_open_set_to_requested_account(tmp_path) -> None:
    """AC4: roster verification must not include another account's rows."""
    rows = [dict(protected_row(1), account_id=46877902),
            dict(naked_row(2), account_id=49738376)]
    code, out, _ = run(FakeBrokerClient(rows),
                       ["--account", "46877902", "--ledger", str(tmp_path / "missing.jsonl")],
                       tmp_path)
    assert code == 0, out
    assert "positions=1" in out
    assert "[2]" not in out
