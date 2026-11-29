"""Unit tests for the demotion judge rules R1-R5 (card 8a5394f9).

All state paths are injected into tmp_path and time is injected, so tests are
deterministic and never touch repo data/ or the live engine.

R1 semantics note: the judge enforces on the EFFECTIVE streak (finalized
losing UTC days + the in-progress day when already net-negative), so the 5th
losing day demotes as soon as its close lands — not a day later.

DELEG-REF: 8a5394f9-e51f-4bc6-8887-8a46c2221b8c
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from forex_bot.demo_judge import (
    RECEIPT_KEYS,
    STATE_ENTRY_KEYS,
    DemoJudge,
    append_jsonl,
    atomic_write_json,
    load_profiles,
)

BASE = datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc)
FROZEN_STATE_KEYS = ["updated_at", "baseline_usd", "strategies"]


def _cfg(tmp_path: Path, **over: Any) -> dict[str, Any]:
    from forex_bot.demo_judge import DEFAULTS

    cfg = json.loads(json.dumps(DEFAULTS))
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
    cfg.update(over)
    return cfg


def _close(cid: str, pnl: float, day_offset: int, hour: int = 12) -> dict[str, Any]:
    ts = BASE + timedelta(days=day_offset)
    ts = ts.replace(hour=hour, minute=0, second=0, microsecond=0)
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
        "position_id": f"POS_{cid}_{day_offset}_{hour}",
        "signal_id": None,
    }


class _Clock:
    """Injectable clock; tests advance ``now`` explicitly."""

    def __init__(self) -> None:
        self.now = BASE

    def __call__(self) -> datetime:
        return self.now


def _write_profiles(path: Path, rows: list[dict[str, Any]]) -> None:
    atomic_write_json(str(path), {"schema": "x", "candidates": rows})


class TestStateSchema:
    def test_frozen_top_level_keys_and_order(self, tmp_path: Path):
        judge = DemoJudge(_cfg(tmp_path), now=_Clock())
        judge.on_close(_close("kc-a", -5.0, 0))
        state = json.loads(Path(judge.state_path).read_text())
        assert list(state.keys()) == FROZEN_STATE_KEYS
        assert state["baseline_usd"] == 10000.0
        entry = state["strategies"]["kc-a"]
        assert list(entry.keys()) == STATE_ENTRY_KEYS
        assert entry["disabled_by"] is None and entry["disabled_at"] is None

    def test_close_updates_realized_wins_hwm_dd(self, tmp_path: Path):
        judge = DemoJudge(_cfg(tmp_path), now=_Clock())
        judge.on_close(_close("kc-a", 100.0, 0))
        judge.on_close(_close("kc-a", -250.0, 0, hour=13))
        entry = judge.state["strategies"]["kc-a"]
        assert entry["realized_usd"] == pytest.approx(-150.0)
        assert entry["closed_trades"] == 2
        assert entry["wins"] == 1
        assert entry["hwm_usd"] == pytest.approx(10100.0)
        assert entry["dd_pct"] == pytest.approx(250.0 / 10000.0 * 100.0)

    def test_state_survives_restart(self, tmp_path: Path):
        cfg = _cfg(tmp_path)
        judge = DemoJudge(cfg, now=_Clock())
        judge.on_close(_close("kc-a", 25.0, 0))
        judge2 = DemoJudge(cfg, now=_Clock())
        assert judge2.state["strategies"]["kc-a"]["realized_usd"] == pytest.approx(25.0)
        assert judge2.state["strategies"]["kc-a"]["closed_trades"] == 1

    def test_receipts_schema(self, tmp_path: Path):
        judge = DemoJudge(_cfg(tmp_path), now=_Clock())
        judge.on_close(_close("kc-a", 500.0, 0))  # HWM 10500
        judge.on_close(_close("kc-a", -601.0, 0, hour=13))  # dd 6.01% -> R2 only
        rows = [json.loads(row) for row in Path(judge.receipts_path).read_text().strip().splitlines()]
        assert len(rows) == 1
        assert list(rows[0].keys()) == RECEIPT_KEYS
        assert rows[0]["rule"] == "R2" and rows[0]["action"] == "disabled"

    def test_disable_json_atomic_sorted_list(self, tmp_path: Path):
        judge = DemoJudge(_cfg(tmp_path), now=_Clock())
        judge.on_close(_close("kc-b", -700.0, 0))  # R2 at 7% dd
        assert json.loads(Path(judge.disable_path).read_text()) == ["kc-b"]


class TestR1ConsecutiveLosingDays:
    def test_four_losing_days_no_disable(self, tmp_path: Path):
        clock = _Clock()
        judge = DemoJudge(_cfg(tmp_path), now=clock)
        for day in range(4):
            clock.now = BASE + timedelta(days=day)
            judge.on_close(_close("kc-a", -10.0, day))
        entry = judge.state["strategies"]["kc-a"]
        assert entry["enabled"] is True
        # finalized days 0-2 = 3; in-progress day 3 is net-negative -> effective 4
        assert entry["consec_losing_days"] == 3
        assert judge.effective_consec("kc-a") == 4

    def test_five_losing_days_disable(self, tmp_path: Path):
        clock = _Clock()
        judge = DemoJudge(_cfg(tmp_path), now=clock)
        for day in range(5):
            clock.now = BASE + timedelta(days=day)
            judge.on_close(_close("kc-a", -10.0, day))
        entry = judge.state["strategies"]["kc-a"]
        assert entry["enabled"] is False
        assert entry["disabled_by"] == "R1"
        later = _Clock()
        later.now = BASE + timedelta(days=6)
        assert all(r["rule"] != "R1" for r in judge.evaluate(later.now))  # latched

    def test_winning_day_resets_streak(self, tmp_path: Path):
        clock = _Clock()
        judge = DemoJudge(_cfg(tmp_path), now=clock)
        for day in range(3):
            clock.now = BASE + timedelta(days=day)
            judge.on_close(_close("kc-a", -10.0, day))
        clock.now = BASE + timedelta(days=3)
        judge.on_close(_close("kc-a", 20.0, 3))  # winning day finalizes streak reset
        for day in range(4, 6):
            clock.now = BASE + timedelta(days=day)
            judge.on_close(_close("kc-a", -10.0, day))
        entry = judge.state["strategies"]["kc-a"]
        assert entry["consec_losing_days"] == 1  # finalized day-4 loss only
        assert judge.effective_consec("kc-a") == 2
        assert entry["enabled"] is True

    def test_skipped_day_does_not_break_streak(self, tmp_path: Path):
        clock = _Clock()
        judge = DemoJudge(_cfg(tmp_path), now=clock)
        for day in (0, 1, 2, 3):  # 4 losing days
            clock.now = BASE + timedelta(days=day)
            judge.on_close(_close("kc-a", -10.0, day))
        # day 4: no closed trades (skipped — must NOT break the streak)
        # day 5 morning loss: finalizes day-3 streak to 4 + in-progress day -> 5
        clock.now = BASE + timedelta(days=5, hours=9)
        judge.on_close(_close("kc-a", -10.0, 5, hour=9))
        entry = judge.state["strategies"]["kc-a"]
        assert entry["enabled"] is False
        assert entry["disabled_by"] == "R1"

    def test_flat_day_breaks_streak(self, tmp_path: Path):
        clock = _Clock()
        judge = DemoJudge(_cfg(tmp_path), now=clock)
        for day in range(2):
            clock.now = BASE + timedelta(days=day)
            judge.on_close(_close("kc-a", -10.0, day))
        clock.now = BASE + timedelta(days=2)
        judge.on_close(_close("kc-a", 0.0, 2))  # net 0 -> not a losing day
        for day in range(3, 6):
            clock.now = BASE + timedelta(days=day)
            judge.on_close(_close("kc-a", -10.0, day))
        entry = judge.state["strategies"]["kc-a"]
        # day-2 flat close finalized days 0-1 (2) then RESET to 0; days 3-4
        # finalized back to 2; day 5 in-progress -> effective 3
        assert entry["consec_losing_days"] == 2
        assert judge.effective_consec("kc-a") == 3
        assert entry["enabled"] is True


class TestR2StrategyDD:
    def test_dd_over_threshold_disables(self, tmp_path: Path):
        judge = DemoJudge(_cfg(tmp_path), now=_Clock())
        judge.on_close(_close("kc-a", 500.0, 0))  # HWM 10500
        judge.on_close(_close("kc-a", -601.0, 0, hour=13))  # dd 6.01% of baseline
        entry = judge.state["strategies"]["kc-a"]
        assert entry["enabled"] is False and entry["disabled_by"] == "R2"

    def test_dd_at_threshold_disables_geq(self, tmp_path: Path):
        judge = DemoJudge(_cfg(tmp_path), now=_Clock())
        judge.on_close(_close("kc-a", -600.0, 0))  # exactly 6.0%
        entry = judge.state["strategies"]["kc-a"]
        assert entry["enabled"] is False and entry["disabled_by"] == "R2"

    def test_dd_under_threshold_no_disable(self, tmp_path: Path):
        judge = DemoJudge(_cfg(tmp_path), now=_Clock())
        judge.on_close(_close("kc-a", 500.0, 0))
        judge.on_close(_close("kc-a", -599.0, 0, hour=13))
        assert judge.state["strategies"]["kc-a"]["enabled"] is True


class TestR3PerfDivergence:
    def _cfg_with_profile(self, tmp_path: Path, backtest_wr: float) -> dict[str, Any]:
        profile_path = tmp_path / "run_summary.json"
        _write_profiles(
            profile_path,
            [{"candidate_id": "kc-a", "mean_win_rate": backtest_wr, "trades_per_year": 140.0}],
        )
        return _cfg(tmp_path, profiles=[str(profile_path)])

    def test_divergence_after_30_closes_disables(self, tmp_path: Path):
        cfg = self._cfg_with_profile(tmp_path, backtest_wr=0.65)
        judge = DemoJudge(cfg, now=_Clock())
        for i in range(30):
            # -1 pnl: keeps the R5 account circuit (-250) out of the picture
            judge.on_close(_close("kc-a", -1.0, 0, hour=i % 24))  # 0% live WR
        entry = judge.state["strategies"]["kc-a"]
        assert entry["enabled"] is False and entry["disabled_by"] == "R3"

    def test_under_30_closes_no_disable(self, tmp_path: Path):
        cfg = self._cfg_with_profile(tmp_path, backtest_wr=0.65)
        judge = DemoJudge(cfg, now=_Clock())
        for i in range(29):
            judge.on_close(_close("kc-a", -1.0, 0, hour=i % 24))  # small pnl: no R5
        assert judge.state["strategies"]["kc-a"]["enabled"] is True

    def test_live_wr_within_buffer_no_disable(self, tmp_path: Path):
        cfg = self._cfg_with_profile(tmp_path, backtest_wr=0.65)
        judge = DemoJudge(cfg, now=_Clock())
        # 22 wins / 30 = 0.733 ≥ 0.65-0.15 -> no divergence
        for i in range(22):
            judge.on_close(_close("kc-a", 10.0, 0, hour=i % 24))
        for i in range(8):
            judge.on_close(_close("kc-a", -10.0, 0, hour=(22 + i) % 24))
        assert judge.state["strategies"]["kc-a"]["enabled"] is True

    def test_missing_profile_skips_r3(self, tmp_path: Path):
        judge = DemoJudge(_cfg(tmp_path), now=_Clock())  # no profiles configured
        for i in range(30):
            judge.on_close(_close("kc-a", -1.0, 0, hour=i % 24))  # no R5 either
        assert judge.state["strategies"]["kc-a"]["enabled"] is True


class TestR4ZeroSample:
    def test_flagged_not_disabled(self, tmp_path: Path):
        cfg = _cfg(tmp_path)
        clock = _Clock()
        judge = DemoJudge(cfg, now=clock)
        judge.on_fill({"strategy": "kc-z", "position_id": "P1"})  # first_seen = BASE
        clock.now = BASE + timedelta(days=31)
        r4 = [r for r in judge.evaluate(clock.now) if r["rule"] == "R4"]
        assert len(r4) == 1
        assert r4[0]["action"] == "flagged"
        assert judge.state["strategies"]["kc-z"]["enabled"] is True

    def test_flag_fires_once(self, tmp_path: Path):
        cfg = _cfg(tmp_path)
        clock = _Clock()
        judge = DemoJudge(cfg, now=clock)
        judge.on_fill({"strategy": "kc-z", "position_id": "P1"})
        clock.now = BASE + timedelta(days=31)
        assert len([r for r in judge.evaluate(clock.now) if r["rule"] == "R4"]) == 1
        clock.now = BASE + timedelta(days=32)
        assert len([r for r in judge.evaluate(clock.now) if r["rule"] == "R4"]) == 0

    def test_under_30_days_no_flag(self, tmp_path: Path):
        cfg = _cfg(tmp_path)
        clock = _Clock()
        judge = DemoJudge(cfg, now=clock)
        judge.on_fill({"strategy": "kc-z", "position_id": "P1"})
        clock.now = BASE + timedelta(days=29)
        assert len([r for r in judge.evaluate(clock.now) if r["rule"] == "R4"]) == 0


class TestR5AccountCircuit:
    def test_daily_loss_disable_all(self, tmp_path: Path):
        cfg = _cfg(tmp_path)
        judge = DemoJudge(cfg, now=_Clock())
        judge.on_close(_close("kc-a", -150.0, 0))
        judge.on_close(_close("kc-b", -110.0, 0))  # account day -260 ≥ 2.5% of 10k
        assert judge.state["strategies"]["kc-a"]["enabled"] is False
        assert judge.state["strategies"]["kc-b"]["enabled"] is False
        assert judge.state["strategies"]["kc-a"]["disabled_by"] == "R5"
        rows = [
            json.loads(row) for row in Path(cfg["receipts_path"]).read_text().strip().splitlines()
        ]
        all_rows = [r for r in rows if r["strategy"] == "ALL"]
        assert len(all_rows) == 1 and all_rows[0]["rule"] == "R5"
        assert len([r for r in rows if r["rule"] == "R5" and r["strategy"] != "ALL"]) == 2

    def test_losses_on_separate_days_do_not_trigger(self, tmp_path: Path):
        clock = _Clock()
        judge = DemoJudge(_cfg(tmp_path), now=clock)
        judge.on_close(_close("kc-a", -150.0, 0))
        clock.now = BASE + timedelta(days=1)
        judge.on_close(_close("kc-b", -150.0, 1))  # next UTC day: ledger reset
        assert judge.state["strategies"]["kc-a"]["enabled"] is True

    def test_replayed_today_closes_keep_r5_honest_after_restart(self, tmp_path: Path):
        cfg = _cfg(tmp_path)
        clock = _Clock()
        judge = DemoJudge(cfg, now=clock)
        event = _close("kc-a", -200.0, 0)  # today, account day -200
        append_jsonl(cfg["trades_path"], event)  # the runtime normally writes this
        judge.on_close(event)
        # New judge instance (engine restart): replays today's closes.
        judge2 = DemoJudge(cfg, now=clock)
        assert judge2._account_day["pnl"] == pytest.approx(-200.0)
        judge2.on_close(_close("kc-b", -60.0, 0))  # -260 total -> R5 fires
        assert judge2.state["strategies"]["kc-b"]["disabled_by"] == "R5"


class TestExternalDisableMerge:
    def test_sync_disabled_merges_external_ids(self, tmp_path: Path):
        cfg = _cfg(tmp_path)
        judge = DemoJudge(cfg, now=_Clock())
        atomic_write_json(cfg["disable_path"], ["kc-manual"])
        disabled = judge.sync_disabled(_Clock().now)
        assert "kc-manual" in disabled

    def test_disabled_entry_latches_across_evaluate(self, tmp_path: Path):
        clock = _Clock()
        judge = DemoJudge(_cfg(tmp_path), now=clock)
        judge.on_close(_close("kc-a", -600.0, 0))  # R2 disable (+ R5 ALL receipt)
        before = Path(judge.receipts_path).read_text().strip().splitlines()
        clock.now = BASE + timedelta(days=1)
        judge.on_close(_close("kc-a", -10.0, 1))  # further closes: no new receipt
        after = Path(judge.receipts_path).read_text().strip().splitlines()
        assert len(after) == len(before)
        assert "kc-a" in judge.sync_disabled(clock.now + timedelta(days=1))


class TestProfilesLoader:
    def test_load_profiles_maps_rows_and_skips_missing(self, tmp_path: Path):
        good = tmp_path / "good.json"
        _write_profiles(good, [{"candidate_id": "kc-a", "mean_win_rate": 0.65}])
        profiles = load_profiles([str(good), str(tmp_path / "missing.json")])
        assert profiles["kc-a"]["mean_win_rate"] == 0.65
        assert len(profiles) == 1

    def test_atomic_write_json_roundtrip(self, tmp_path: Path):
        target = tmp_path / "d" / "s.json"
        atomic_write_json(str(target), {"a": 1})
        assert json.loads(target.read_text()) == {"a": 1}
        assert not [p for p in target.parent.iterdir() if p.name.startswith(".s.json")]


class TestMidnightBacklog:
    """REWORK driver #1, engine-side edge: closes whose EVENT day differs
    from the processing day (midnight backlog) must finalize exactly once."""

    def test_backlog_closes_finalize_once(self, tmp_path: Path):
        clock = _Clock()
        clock.now = BASE + timedelta(days=1)  # processing on day-1
        judge = DemoJudge(_cfg(tmp_path), now=clock)
        judge.on_close(_close("mb-a", -10.0, 0, hour=22))  # closed day-0, processed day-1
        judge.on_close(_close("mb-a", -10.0, 0, hour=23))  # still a day-0 event
        assert judge.state["strategies"]["mb-a"]["consec_losing_days"] == 0
        clock.now = BASE + timedelta(days=1, hours=6)  # later on day-1
        judge.on_close(_close("mb-a", -10.0, 1, hour=2))  # day-1 close
        # day-0 finalized exactly once -> consec 1 (clock-as-of per-close
        # evaluate double-counted this to 2)
        assert judge.state["strategies"]["mb-a"]["consec_losing_days"] == 1
