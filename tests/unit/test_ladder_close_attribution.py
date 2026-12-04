"""Tests for scripts/check_ladder_close_attribution.py (card 5abdffff).

Covers the arm-time refresh: --arm-ts argument / AYUMI_LADDER_ARM_TS env /
newest 'Logging initialized' engine-log line precedence, counting ALL closes
after the arm time, and the exit-code contract:
    >= NEEDED closes, all attributed -> exit 0 (PASS)
    any unattributed close           -> exit 2 (ATTRIBUTION_ABSENT / PARTIAL)
    < NEEDED closes, all attributed   -> exit 0 (PENDING_CLOSES)
"""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

import check_ladder_close_attribution as mod

SCRIPT = Path(mod.__file__)


def _close(ts: str, *, rungs: list | None = None,
           exit_reason: str = "broker") -> dict:
    row = {"emitted_at_utc": ts, "event": "close",
           "exit_reason": exit_reason, "ladder_rungs": rungs}
    return row


RUNGS = [{"rung": 1, "close_reason": "ladder_rung_1", "r_multiple": 1.2}]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the module at an isolated fixture artifacts dir."""
    monkeypatch.setenv("RSI_V2_LIVE_ARTIFACTS_DIR", str(tmp_path))
    monkeypatch.delenv("AYUMI_LADDER_ARM_TS", raising=False)
    importlib.reload(mod)
    return tmp_path


def _write_ledger(tmp_path: Path, rows: list[dict]) -> None:
    (tmp_path / "tft_trade_v1.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n")


def _run_script(tmp_path: Path, extra_args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *extra_args],
        capture_output=True, text=True, timeout=60,
        env={"RSI_V2_LIVE_ARTIFACTS_DIR": str(tmp_path),
             "PATH": "/usr/bin:/bin:/usr/local/bin"})


class TestArmTimePrecedence:
    def test_cli_arg_beats_env_and_log(self, env, monkeypatch) -> None:
        monkeypatch.setenv("AYUMI_LADDER_ARM_TS", "2026-12-02T00:00:00")
        ts, source = mod.resolve_arm_ts("2026-12-03T21:35:00")
        assert source == "cli"
        assert ts.isoformat() == "2026-12-03T21:35:00+00:00"

    def test_env_beats_log(self, env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AYUMI_LADDER_ARM_TS", "2026-12-02T00:00:00")
        monkeypatch.setenv("AYUMI_ENGINE_LOG", str(env / "engine.log"))
        (env / "engine.log").write_text(
            "2026-12-04 16:31:55 | INFO | root | Logging initialized: x\n")
        ts, source = mod.resolve_arm_ts(None)
        assert source == "env"
        assert ts.isoformat() == "2026-12-02T00:00:00+00:00"

    def test_log_derived_newest_line(self, env, monkeypatch) -> None:
        monkeypatch.setenv("AYUMI_ENGINE_LOG", str(env / "engine.log"))
        (env / "engine.log").write_text(
            "2026-12-03 21:35:00 | INFO | root | Logging initialized: x\n"
            "noise without the marker\n"
            "2026-12-04 13:51:25 | INFO | root | Logging initialized: x\n"
            "2026-12-03 21:40:00 | INFO | root | Logging initialized: x\n")
        ts, source = mod.resolve_arm_ts(None)
        assert source == "log"
        assert ts.isoformat() == "2026-12-04T13:51:25+00:00"

    def test_naive_log_ts_treated_as_utc(self, env, monkeypatch) -> None:
        monkeypatch.setenv("AYUMI_ENGINE_LOG", str(env / "engine.log"))
        (env / "engine.log").write_text(
            "2026-12-04 16:31:55 | INFO | root | Logging initialized: x\n")
        ts, _ = mod.resolve_arm_ts(None)
        assert ts.utcoffset().total_seconds() == 0

    def test_no_sources_gives_none(self, env, monkeypatch) -> None:
        monkeypatch.setenv("AYUMI_ENGINE_LOG", str(env / "missing.log"))
        ts, source = mod.resolve_arm_ts(None)
        assert ts is None
        assert source == "none"


class TestCountingAndVerdicts:
    def test_all_attributed_ge3_pass_exit0(self, env) -> None:
        _write_ledger(env, [
            _close("2026-12-03T20:00:00", rungs=None, exit_reason="manual"),
            _close("2026-12-03T22:00:00", rungs=RUNGS),
            _close("2026-12-04T16:24:20", rungs=RUNGS),
            _close("2026-12-04T17:00:00", rungs=RUNGS),
            _close("2026-12-04T18:00:00", rungs=RUNGS),
        ])
        proc = _run_script(env, ["--arm-ts", "2026-12-03T21:35:00Z"])
        assert proc.returncode == 0, proc.stderr
        assert "PASS" in proc.stdout

    def test_unattributed_close_exit2(self, env) -> None:
        _write_ledger(env, [
            _close("2026-12-04T16:00:00", rungs=RUNGS),
            _close("2026-12-04T17:00:00", rungs=None),
        ])
        proc = _run_script(env, ["--arm-ts", "2026-12-03T21:35:00Z"])
        assert proc.returncode == 2
        result = json.loads((env / "ladder-close-check.json").read_text())
        assert result["verdict"] == "PARTIAL"
        assert result["close_rows_after_arm"] == 2
        assert result["rung_attributed"] == 1

    def test_partial_attribution_exit2(self, env) -> None:
        _write_ledger(env, [
            _close("2026-12-04T16:00:00", rungs=RUNGS),
            _close("2026-12-04T17:00:00", rungs=RUNGS),
            _close("2026-12-04T18:00:00", rungs=RUNGS),
            _close("2026-12-04T19:00:00", rungs=None),
        ])
        proc = _run_script(env, ["--arm-ts", "2026-12-03T21:35:00Z"])
        assert proc.returncode == 2
        result = json.loads((env / "ladder-close-check.json").read_text())
        assert result["verdict"] == "PARTIAL"

    def test_fewer_than_needed_exit0_pending(self, env) -> None:
        _write_ledger(env, [
            _close("2026-12-04T16:00:00", rungs=RUNGS),
            _close("2026-12-04T17:00:00", rungs=RUNGS),
        ])
        proc = _run_script(env, ["--arm-ts", "2026-12-03T21:35:00Z"])
        assert proc.returncode == 0
        result = json.loads((env / "ladder-close-check.json").read_text())
        assert result["verdict"] == "PENDING_CLOSES"

    def test_pre_arm_closes_ignored(self, env) -> None:
        # The stale-script failure mode: 12-01 manual closes must not count.
        _write_ledger(env, [
            _close("2026-12-01T15:07:00", rungs=None, exit_reason="manual"),
            _close("2026-12-01T15:08:00", rungs=None, exit_reason="manual"),
            _close("2026-12-01T15:09:00", rungs=None, exit_reason="manual"),
        ])
        proc = _run_script(env, ["--arm-ts", "2026-12-03T21:35:00Z"])
        assert proc.returncode == 0
        result = json.loads((env / "ladder-close-check.json").read_text())
        assert result["close_rows_after_arm"] == 0
        assert result["verdict"] == "PENDING_CLOSES"

    def test_no_arm_source_exit0(self, env) -> None:
        # No --arm-ts, no env, no engine log -> arm unknown, 0 closes, exit 0.
        _write_ledger(env, [_close("2026-12-04T16:00:00", rungs=RUNGS)])
        proc = _run_script(env, [])
        assert proc.returncode == 0
        result = json.loads((env / "ladder-close-check.json").read_text())
        assert result["arm_ts"] is None
        assert result["arm_ts_source"] == "none"
        assert result["verdict"] == "PENDING_CLOSES"


class TestLegacyAttribution:
    def test_legacy_rung_keys_accepted(self, env) -> None:
        assert mod._rung_attributed({"rung": 1})
        assert mod._rung_attributed({"ladder_rung": 2})
        assert mod._rung_attributed({"exit_reason": "ladder_rung_1"})
        assert not mod._rung_attributed({"exit_reason": "stop"})
        assert not mod._rung_attributed({})
