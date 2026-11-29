"""AME Slice C kill-switch tests — posture A (REQ AME-6, card 279bb0e1).

Owner-ruled posture A (WIRED): latch at >= 2.7% daily loss, >= 9% total DD,
or 5 consecutive risk rejections. Latch halts new entries; open positions
run to their stops; latch persists across restarts; only a human clears it
(clear is journaled, outside the watched-config path); corrupt/unreadable
kill-state fails LATCHED (council N4 fail-safe).

SESSION GATE: mock-only, zero network, zero contact with account ACCT_SLOT_A.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

import ame_journal as ajrn
import ame_kill_switch as akill
import ame_slots as aslots

NOW = datetime(2026, 11, 4, 14, 0, tzinfo=timezone.utc)


def row_present(row: dict, key: str) -> bool:
    """AME-7 attribution presence: value exists and is non-empty (tf=0 valid)."""
    return row.get(key) is not None and row[key] != ""


def _kill(tmp_path, journal=None):
    kill = akill.KillSwitch(tmp_path / "kill_state.json", journal=journal)
    kill.load(now=NOW)
    return kill


# ---------------------------------------------------------------------------
# Posture-A latch thresholds (>=, Owner Q1)
# ---------------------------------------------------------------------------


def test_daily_loss_latch_threshold_is_inclusive(tmp_path):
    kill = _kill(tmp_path)
    assert kill.evaluate(daily_loss_fraction=0.0269, now=NOW)["latched"] is False
    kill2 = _kill(tmp_path / "d2")
    status = kill2.evaluate(daily_loss_fraction=0.027, now=NOW)
    assert status["latched"] is True
    assert "daily loss" in status["reason"]


def test_total_dd_latch_threshold_is_inclusive(tmp_path):
    kill = _kill(tmp_path)
    assert kill.evaluate(total_dd_fraction=0.0899, now=NOW)["latched"] is False
    kill2 = _kill(tmp_path / "dd")
    status = kill2.evaluate(total_dd_fraction=0.09, now=NOW)
    assert status["latched"] is True
    assert "drawdown" in status["reason"]


def test_consecutive_rejection_latch_at_five(tmp_path):
    kill = _kill(tmp_path)
    for expected in (1, 2, 3, 4):
        assert kill.note_rejection(now=NOW) == expected
        assert kill.latched is False
    assert kill.note_rejection(now=NOW) == 5
    assert kill.latched is True
    assert "consecutive risk rejections" in kill.status()["reason"]


def test_approved_check_resets_consecutive_streak(tmp_path):
    kill = _kill(tmp_path)
    for _ in range(4):
        kill.note_rejection(now=NOW)
    kill.reset_rejections(now=NOW)
    for _ in range(4):
        kill.note_rejection(now=NOW)
    assert kill.latched is False  # streak was broken — no latch


# ---------------------------------------------------------------------------
# Persistence across restarts (REQ AME-6)
# ---------------------------------------------------------------------------


def test_latch_persists_across_restart(tmp_path):
    kill = _kill(tmp_path)
    kill.evaluate(daily_loss_fraction=0.031, now=NOW)
    assert kill.latched is True
    # A NEW instance (engine restart) loads the persisted latch.
    reborn = akill.KillSwitch(tmp_path / "kill_state.json")
    status = reborn.load(now=NOW)
    assert status["latched"] is True
    assert "daily loss" in status["reason"]
    assert reborn.latched is True


def test_missing_state_first_boot_starts_unlatched(tmp_path):
    reborn = akill.KillSwitch(tmp_path / "kill_state.json")
    status = reborn.load(now=NOW)
    assert status["latched"] is False
    assert (tmp_path / "kill_state.json").exists()  # persisted from then on


# ---------------------------------------------------------------------------
# Corrupt / unreadable state fails LATCHED (council N4)
# ---------------------------------------------------------------------------


def test_corrupt_json_fails_latched(tmp_path):
    (tmp_path / "kill_state.json").write_text("not json {{{", encoding="utf-8")
    kill = akill.KillSwitch(tmp_path / "kill_state.json")
    status = kill.load(now=NOW)
    assert status["latched"] is True
    assert "corrupt" in status["reason"]


def test_wrong_shape_fails_latched(tmp_path):
    (tmp_path / "kill_state.json").write_text(
        json.dumps({"latched": "yes", "reason": "string latch"}), encoding="utf-8"
    )
    kill = akill.KillSwitch(tmp_path / "kill_state.json")
    assert kill.load(now=NOW)["latched"] is True


def test_unreadable_state_fails_latched(tmp_path):
    # A DIRECTORY at the state path makes every read fail (root ignores
    # file-mode bits, so permissions are not a reliable unreadable sim).
    (tmp_path / "kill_state.json").mkdir()
    kill = akill.KillSwitch(tmp_path / "kill_state.json")
    status = kill.load(now=NOW)
    assert status["latched"] is True
    assert "unreadable" in status["reason"]


# ---------------------------------------------------------------------------
# Human-only clear, outside the watched-config path (REQ AME-6)
# ---------------------------------------------------------------------------


def test_clear_requires_human_actor_and_journals(tmp_path):
    journal = ajrn.JournalBus(tmp_path)
    kill = _kill(tmp_path, journal=journal)
    kill.evaluate(daily_loss_fraction=0.028, now=NOW)
    with pytest.raises(ValueError, match="human actor"):
        kill.clear(cleared_by="   ")
    status = kill.clear(cleared_by="operator:owner", now=NOW)
    assert status["latched"] is False
    assert status["consecutive_rejections"] == 0
    rows = journal.read_rows(ajrn.DECISIONS)
    clears = [r for r in rows if r["decision"] == "kill_switch_clear"]
    assert clears and "operator:owner" in clears[0]["reason"]
    # Persisted unlatched for the next restart.
    reborn = akill.KillSwitch(tmp_path / "kill_state.json")
    assert reborn.load(now=NOW)["latched"] is False


def test_no_automatic_unlatch(tmp_path):
    """Threshold recovery and a fresh evaluate NEVER unlatch; only clear()."""
    kill = _kill(tmp_path)
    kill.evaluate(daily_loss_fraction=0.028, now=NOW)
    assert kill.latched is True
    kill.evaluate(daily_loss_fraction=0.001, total_dd_fraction=0.01, now=NOW)
    assert kill.latched is True  # recovery does not clear
    # A human clear is the only path back.
    kill.clear(cleared_by="operator:owner", now=NOW)
    assert kill.latched is False


def test_kill_state_cannot_ride_the_watched_config(tmp_path):
    """Watched-config path can never carry or clear kill-state (AME-3/6)."""
    with pytest.raises(aslots.NeverApplyReject):
        aslots.parse_slots_config(
            {
                "schema": aslots.SLOTS_SCHEMA,
                "kill_state": {"latched": False},
                "slots": [],
            }
        )
    with pytest.raises(aslots.NeverApplyReject):
        aslots.parse_slots_config(
            {
                "schema": aslots.SLOTS_SCHEMA,
                "kill_switch": "clear",
                "slots": [],
            }
        )


def test_failsafe_latch_journals_system_actor(tmp_path):
    """Corrupt-state failsafe latches AND journals (attribution intact)."""
    journal = ajrn.JournalBus(tmp_path)
    (tmp_path / "kill_state.json").write_text("{broken", encoding="utf-8")
    kill = akill.KillSwitch(tmp_path / "kill_state.json", journal=journal)
    status = kill.load(now=NOW)
    assert status["latched"] is True
    rows = journal.read_rows(ajrn.DECISIONS)
    assert rows and rows[-1]["decision"] == "kill_state_failsafe"
    assert rows[-1]["strategy_id"] == "system:kill-switch"
    for key in ("symbol", "tf", "ts", "reason"):
        assert row_present(rows[-1], key), f"system row missing {key}"
