"""Card 36dfebd0 regression tests: v2 cycle 'gate crashed' blocks.

Two defects, two guarantees:

1. Live-DB resolution: cycles launched without AYUMI_MARKET_DB crashed
   the baseline gate with ``SnapshotError: live database is missing:
   /home/<user>/projects/Ayumi/data/ayumi_market.duckdb`` (the literal
   LIVE_DB_DEFAULT placeholder) BEFORE any artifact was written — 16
   "(gate crashed)" ledger rows 2026-12-01..05 with empty cell lists.
   The runner now resolves the repo-local live DB itself, and a crash
   is durably recorded (gate-crash.json + cause in the marker row).

2. Recorded-input read robustness: cycle-003-review.json is rewritten
   by re-review tooling with a plain non-atomic write_text; a torn
   concurrent read raised bare JSONDecodeError (observed 2026-12-01
   18:49 crash: all 8 cells COMPLETE, no anchor_regression.json).
   Reads now retry with a bounded backoff and fail loud naming the
   path — never tolerating bad data.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from rsi_v2 import anchor_regression as AR  # noqa: E402
from rsi_v2 import cycle_runner as CR  # noqa: E402

NOW = CR.datetime(2026, 12, 6, tzinfo=CR.timezone.utc)


# ---------------------------------------------------------------------------
# 1a. live-DB resolution no longer trusts the /home/<user>/ placeholder
# ---------------------------------------------------------------------------
def test_resolve_live_db_env_wins(monkeypatch):
    monkeypatch.setenv("AYUMI_MARKET_DB", "/tmp/whatever.duckdb")
    assert CR._resolve_live_db() == "/tmp/whatever.duckdb"


def test_resolve_live_db_repo_fallback(monkeypatch, tmp_path):
    monkeypatch.delenv("AYUMI_MARKET_DB", raising=False)
    fake_repo = tmp_path / "repo"
    (fake_repo / "data").mkdir(parents=True)
    db = fake_repo / "data" / "ayumi_market.duckdb"
    db.write_bytes(b"")
    monkeypatch.setattr(CR, "REPO_ROOT", fake_repo)
    assert CR._resolve_live_db() == str(db)


def test_resolve_live_db_none_when_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("AYUMI_MARKET_DB", raising=False)
    monkeypatch.setattr(CR, "REPO_ROOT", tmp_path / "nope")
    assert CR._resolve_live_db() is None


def test_stageb_placeholder_path_is_not_used(monkeypatch, tmp_path):
    """The historical crash trigger: env unset + placeholder path must
    never be handed to the gate (reproduced live: SnapshotError missing
    /home/<user>/... before out_dir mkdir)."""
    monkeypatch.delenv("AYUMI_MARKET_DB", raising=False)
    monkeypatch.setattr(CR, "REPO_ROOT", tmp_path / "nope")
    seen = {}

    def _fake_run_per_cycle(out_dir, live_db=None, market_factory=None):
        seen["live_db"] = live_db
        raise RuntimeError("stop before stageb import")

    import rsi_v2.anchor_regression as ar_mod

    monkeypatch.setattr(ar_mod, "run_per_cycle", _fake_run_per_cycle)
    try:
        CR.execute_baseline_gate(
            baseline_gate_fn=None, cycle_ledger_path=tmp_path / "l.jsonl",
            out_dir=tmp_path, run_id="r1",
            prior_feed_quality=None, now=NOW)
    except RuntimeError as exc:
        assert "stop before stageb" in str(exc)
    assert seen["live_db"] is None  # not the /home/<user>/ placeholder


# ---------------------------------------------------------------------------
# 1b. crashed gate: RED + durable cause (gate-crash.json + marker reason)
# ---------------------------------------------------------------------------
def test_crash_reason_is_durable(tmp_path):
    ledger = tmp_path / "l.jsonl"

    def _boom():
        raise RuntimeError("replay exploded with details")

    report = CR.execute_baseline_gate(
        baseline_gate_fn=_boom, cycle_ledger_path=ledger,
        out_dir=tmp_path, run_id="rc", prior_feed_quality=None, now=NOW)
    assert report["verdict"] == "RED"
    assert report["crashed"] is True

    # durable artifact carries the exception + traceback
    crash = json.loads(
        (tmp_path / "baseline-gate" / "rc" / "gate-crash.json").read_text())
    assert crash["schema"] == "ayumi-rsi-v2-gate-crash-v1"
    assert crash["exception_type"] == "RuntimeError"
    assert "replay exploded with details" in crash["message"]
    assert crash["traceback"]

    # ledger marker row carries the cause, not a bare "(gate crashed)"
    rows = [json.loads(l) for l in ledger.read_text().splitlines()]
    markers = [r for r in rows if r.get("kind") == "cycle-open-blocked"]
    assert len(markers) == 1
    assert "gate crashed: RuntimeError: replay exploded" in markers[0]["reason"]


def test_placeholder_crash_names_missing_db(tmp_path):
    """End-to-end crash class of the 16 ledger rows: a gate whose market
    resolution fails names the missing DB, durably."""
    ledger = tmp_path / "l.jsonl"

    def _boom():
        raise RuntimeError(
            "live database is missing: "
            "/home/<user>/projects/Ayumi/data/ayumi_market.duckdb")

    CR.execute_baseline_gate(
        baseline_gate_fn=_boom, cycle_ledger_path=ledger,
        out_dir=tmp_path, run_id="rp", prior_feed_quality=None, now=NOW)
    rows = [json.loads(l) for l in ledger.read_text().splitlines()]
    markers = [r for r in rows if r.get("kind") == "cycle-open-blocked"]
    assert "<user>" in markers[0]["reason"]


# ---------------------------------------------------------------------------
# 2. recorded-input torn read: bounded retry + loud final failure
# ---------------------------------------------------------------------------
def test_read_json_recorded_recovers_from_torn_write(tmp_path):
    path = tmp_path / "cycle-003-review.json"
    path.write_text('{"trunc')  # torn window
    full = '{"generated_at": "2026-12-01T00:00:00Z"}'

    def _heal():
        time.sleep(0.1)
        path.write_text(full)

    t = threading.Thread(target=_heal)
    t.start()
    payload = AR.read_json_recorded(path, attempts=5, backoff_s=0.05)
    t.join()
    assert payload["generated_at"] == "2026-12-01T00:00:00Z"


def test_read_json_recorded_fails_loud_naming_path(tmp_path):
    path = tmp_path / "cycle-003-review.json"
    path.write_text('{"truncated":')
    with pytest.raises(RuntimeError) as ei:
        AR.read_json_recorded(path, attempts=2, backoff_s=0.01)
    assert str(path) in str(ei.value)
    assert "JSONDecodeError" in str(ei.value)


def test_load_recorded_uses_defensive_read(tmp_path):
    """load_recorded rides out a torn rewrite of the review file."""
    path = tmp_path / "cycle-003-review.json"
    path.write_text('{"trunc')
    cells = {
        "kz-adx@IS": {"bars": {"window_start": "2024-09-06T00:00:00Z",
                               "window_end": "2026-03-31T00:00:00Z",
                               "bar_cap": 60000, "bars_used": 100},
                      "trades": {"count": 5, "expectancy_r": 0.1,
                                 "profit_factor": 1.2}},
    }
    good = json.dumps({"cells": cells, "generated_at": "g"})

    def _heal():
        time.sleep(0.1)
        path.write_text(good)

    t = threading.Thread(target=_heal)
    t.start()
    baselines, anchors = AR.load_recorded(path, attempts=5, backoff_s=0.05)
    t.join()
    assert baselines["kz-adx@IS"]["n_trades"] == 5
    assert "IS" in anchors


# ---------------------------------------------------------------------------
# 3. real crash path (no live DB): the gate crashes loud + durable,
#    never green, before any cell artifacts (hermetic: no duckdb use —
#    the SnapshotError fires at the exists() check before the engine).
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_run_per_cycle_without_db_crashes_before_mkdir(tmp_path, monkeypatch):
    monkeypatch.setattr(CR, "REPO_ROOT", tmp_path / "nope")
    monkeypatch.delenv("AYUMI_MARKET_DB", raising=False)
    out = tmp_path / "gate"
    with pytest.raises(Exception) as ei:
        AR.run_per_cycle(out, live_db=str(tmp_path / "missing.duckdb"))
    # historical signature (a): crash BEFORE the out_dir is created
    assert not out.exists()
    assert "live database is missing" in str(ei.value)


def test_no_placeholder_in_crash_reason(tmp_path):
    """ Whatever crashes, the durable record must name the real trigger —
    this is the guard against the 5-day silent '(gate crashed)' gap."""
    ledger = tmp_path / "l.jsonl"
    CR.execute_baseline_gate(
        baseline_gate_fn=lambda: (_ for _ in ()).throw(
            FileNotFoundError(2, "no such file or directory",
                              "/home/<user>/projects/Ayumi/data")),
        cycle_ledger_path=ledger, out_dir=tmp_path, run_id="rz",
        prior_feed_quality=None, now=NOW)
    crash = json.loads(
        (tmp_path / "baseline-gate" / "rz" / "gate-crash.json").read_text())
    assert crash["exception_type"] == "FileNotFoundError"
