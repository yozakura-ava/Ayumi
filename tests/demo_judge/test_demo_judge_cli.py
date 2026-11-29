"""End-to-end tests for the read-only demo-judge CLI (card 8a5394f9).

Runs scripts/demo_judge.py as a subprocess (real script, real import path)
with cwd isolated to tmp_path, asserting exit 0, correct output, and that
NOTHING is written (no data/, no state files) — the CLI contract.

DELEG-REF: 8a5394f9-e51f-4bc6-8887-8a46c2221b8c
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from forex_bot.demo_judge import DemoJudge, derive_state, load_demo_config

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "demo_judge.py"

BASE = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
AS_OF = (BASE + timedelta(days=5)).isoformat()


def _close(cid: str, pnl: float, day: int, hour: int = 12) -> dict[str, object]:
    ts = (BASE + timedelta(days=day)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return {
        "ts": ts.isoformat(),
        "event": "close",
        "strategy": cid,
        "symbol": "XAUUSD",
        "side": "sell",
        "lots": 0.1,
        "entry": 2345.0,
        "exit": 2340.0,
        "pnl_usd": pnl,
        "balance_after": None,
        "position_id": f"POS_{cid}_{day}_{hour}",
        "signal_id": None,
    }


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — fixed argv, repo-local script, no shell
        [sys.executable, str(SCRIPT), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=120,
    )


def _write_trades(tmp_path: Path, events: list[dict[str, object]]) -> Path:
    path = tmp_path / "trades.jsonl"
    with open(path, "w", encoding="utf-8") as f:
        for event in events:
            f.write(json.dumps(event) + "\n")
    return path


def test_cli_rederives_and_exits_zero(tmp_path: Path):
    trades = _write_trades(
        tmp_path,
        [
            _close("kc-a", 100.0, 0),
            _close("kc-a", -40.0, 0, hour=14),
            _close("kc-b", -200.0, 1),  # big dd: 2% of baseline, no R2
        ],
    )
    result = _run(["--trades", str(trades), "--as-of", AS_OF], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "read-only" in result.stdout
    assert "kc-a" in result.stdout and "kc-b" in result.stdout
    assert "60.00" in result.stdout  # kc-a realized (+100 then -40)
    # account day line present
    assert "account day" in result.stdout
    # no writes anywhere: cwd has ONLY the trades file we created
    assert sorted(p.name for p in tmp_path.iterdir()) == ["trades.jsonl"]


def test_cli_json_mode(tmp_path: Path):
    trades = _write_trades(tmp_path, [_close("kc-a", 50.0, 0)])
    result = _run(["--trades", str(trades), "--as-of", AS_OF, "--json"], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["events"] == 1
    assert payload["strategies"]["kc-a"]["realized_usd"] == 50.0
    assert payload["account_day"]["pnl"] == 50.0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["trades.jsonl"]


def test_cli_r2_disable_visible_in_output(tmp_path: Path):
    trades = _write_trades(tmp_path, [_close("kc-a", 500.0, 0), _close("kc-a", -601.0, 0, hour=15)])
    result = _run(["--trades", str(trades), "--as-of", AS_OF], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "NO" in result.stdout  # enabled column shows NO for the disabled row
    assert "R2" in result.stdout


def test_cli_missing_trades_file_exits_zero(tmp_path: Path):
    result = _run(["--trades", str(tmp_path / "nope.jsonl"), "--as-of", AS_OF], cwd=tmp_path)
    assert result.returncode == 0
    assert "no trades file" in result.stdout
    assert sorted(p.name for p in tmp_path.iterdir()) == []


def test_cli_default_config_paths_read_only(tmp_path: Path):
    # No --trades: falls back to the config default path (missing in tmp) —
    # must exit 0 and write nothing.
    result = _run(["--as-of", AS_OF], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == []


# ── derive_state parity + direct coverage (review REWORK driver #1) ──


def _parity_cfg(tmp_path: Path) -> dict:
    cfg = load_demo_config(str(tmp_path / "nope.yaml"))
    cfg.update(
        {
            "trades_path": str(tmp_path / "trades.jsonl"),
            "state_path": str(tmp_path / "state.json"),
            "receipts_path": str(tmp_path / "receipts.jsonl"),
            "disable_path": str(tmp_path / "disable.json"),
            "meta_path": str(tmp_path / "meta.json"),
            "profiles": [],
        }
    )
    return cfg


class _StepClock:
    """Injectable clock the test advances to simulate real processing."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def _parse_ts(event: dict[str, object]) -> datetime:
    return datetime.fromisoformat(str(event["ts"]))


def test_derive_state_r1_matches_engine_realtime_clock(tmp_path: Path):
    """Same 5-close history (3 losing closes day-0, 2 day-1) through the
    engine-realistic path (clock advances with events + next-day rollover
    evaluate) and the CLI derive_state replay must produce IDENTICAL R1
    state. Buggy replay produced consec=5 + a false R1 disable here."""
    events = [
        _close("pj-a", -10.0, 0, hour=10),
        _close("pj-a", -10.0, 0, hour=14),
        _close("pj-a", -10.0, 0, hour=18),
        _close("pj-a", -10.0, 1, hour=10),
        _close("pj-a", -10.0, 1, hour=14),
    ]

    # Path A — engine-realistic: DemoJudge with the clock advancing alongside
    # events, plus the day-2 bar-close rollover evaluate.
    clock = _StepClock(_parse_ts(events[0]))
    judge_a = DemoJudge(_parity_cfg(tmp_path / "a"), now=clock)
    for event in events:
        clock.now = _parse_ts(event)
        judge_a.on_close(event)
    as_of = BASE + timedelta(days=2)
    clock.now = as_of
    judge_a.evaluate(clock.now)

    # Path B — CLI replay of the same history, as-of day-2 noon.
    judge_b = derive_state(events, _parity_cfg(tmp_path / "b"), now=as_of)

    entry_a = judge_a.state["strategies"]["pj-a"]
    entry_b = judge_b.state["strategies"]["pj-a"]
    assert entry_b["consec_losing_days"] == 2  # exactly the two losing days
    assert entry_b["disabled_by"] is None  # no false R1 disable on replay
    assert entry_a == entry_b  # identical derived 9-key entries
    assert not (tmp_path / "b").exists()  # read-only: derive_state creates nothing


def test_derive_state_r1_disable_parity_five_losing_days(tmp_path: Path):
    """5 consecutive losing UTC days disable via R1 identically through the
    engine-realistic path and derive_state replay (same consec, disabled_by,
    disabled_at)."""
    events = [_close("pj-b", -10.0, day) for day in range(5)]

    clock = _StepClock(_parse_ts(events[0]))
    judge_a = DemoJudge(_parity_cfg(tmp_path / "a"), now=clock)
    for event in events:
        clock.now = _parse_ts(event)
        judge_a.on_close(event)

    judge_b = derive_state(events, _parity_cfg(tmp_path / "b"), now=BASE + timedelta(days=5))
    entry_a = judge_a.state["strategies"]["pj-b"]
    entry_b = judge_b.state["strategies"]["pj-b"]
    # R1 enforces on the EFFECTIVE streak: day-4's close carries 4 finalized
    # losing days + the in-progress net-negative day = 5, so the disable
    # latches mid-day-4 and the day-4 ledger never finalizes (consec stays 4).
    assert entry_b["consec_losing_days"] == 4
    assert entry_b["disabled_by"] == "R1"
    assert entry_b["disabled_at"] == entry_a["disabled_at"]
    assert entry_a == entry_b


def test_derive_state_same_day_losing_closes_are_one_day(tmp_path: Path):
    """30 same-day losing closes as-of the next day: exactly ONE finalized
    losing day. Buggy replay inflated this to consec=29 + false R1 disable."""
    events = [_close("pj-c", -1.0, 0, hour=9) for _ in range(30)]
    judge = derive_state(events, _parity_cfg(tmp_path), now=BASE + timedelta(days=1))
    entry = judge.state["strategies"]["pj-c"]
    assert entry["consec_losing_days"] == 1
    assert entry["disabled_by"] is None
