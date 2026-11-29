"""Unit tests for RSI v2 B1a live-side per-trade emission (card 3a4b6f1a m1).

Fixture-driven only: no live services, no DuckDB, no broker. The emitter is
exercised against tmp_path artifacts with an injected clock so the
within-5s-of-verdict AC is asserted deterministically.

Red-side proof (manifest §6.3): the planted writer failure asserts a
dropped row is LOUD (ERROR log + counter) and non-fatal (no raise, emitter
stays alive), and the duplicate-delivery test asserts exactly-once by
order/position key including across a simulated restart.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from rsi_v2.contract import REQUIRED_TRADE_FIELDS, TFT_SCHEMA, validate_row
from rsi_v2.live_emission import (
    CODE_COMMIT_ENV,
    LIVE_RUN_MANIFEST_SCHEMA,
    RUN_MANIFEST_NAME,
    LiveRunIdentity,
    LiveTradeEmitter,
    resolve_code_commit,
)

RUN_START = datetime(2026, 11, 24, 15, 0, 0, tzinfo=timezone.utc)
IDENTITY = LiveRunIdentity(
    service="blend_forward_test", code_commit="cafe123", run_start=RUN_START,
)
VERDICT_TS = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)


def _clock_after_verdict(seconds: float):
    fixed = VERDICT_TS + timedelta(seconds=seconds)
    return lambda: fixed


def _emitter(tmp_path: Path, now_fn=None) -> LiveTradeEmitter:
    return LiveTradeEmitter(tmp_path, IDENTITY, now_fn=now_fn)


def _rows(tmp_path: Path) -> list[dict]:
    path = tmp_path / "tft_trade_v1.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


FILL_KW = dict(
    row_key="pos-1", trade_id="live/pos-1", symbol="XAUUSD", direction="LONG",
    entry_ts=VERDICT_TS, entry_price=2000.0, sl_price=1995.0, tp_price=2010.0,
    strategy="srmr_plus", risk_amount=100.0, lots=0.5,
)

CLOSE_KW = dict(
    row_key="pos-1", trade_id="live/pos-1", symbol="XAUUSD", direction="LONG",
    entry_ts=VERDICT_TS, entry_price=2000.0, exit_price=2005.0,
    strategy="srmr_plus", pnl=50.0, risk_amount=100.0,
)


# ---------------------------------------------------------------------------
# m1: row shaping + contract
# ---------------------------------------------------------------------------
def test_fill_row_contract_shape(tmp_path):
    """Fill rows carry the full tft_trade_v1 contract field set + live marks."""
    emitter = _emitter(tmp_path, _clock_after_verdict(2))
    assert emitter.emit_fill(**FILL_KW) is True

    rows = _rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["schema"] == TFT_SCHEMA
    assert row["verdict_source"] == "live"
    assert row["event"] == "fill"
    missing = [f for f in REQUIRED_TRADE_FIELDS if f not in row]
    assert missing == [], f"contract fields missing: {missing}"
    # strict_features=False is the live-row validation mode; it must PASS.
    validate_row(row, strict_features=False)
    assert row["side"] == 1
    assert row["exit_reason"] == "open"
    assert row["cell_id"] == "live:srmr_plus@XAUUSD"
    assert row["session_at_entry"]  # v1 session taxonomy resolved at entry
    assert row["run_id"].startswith("live-blend_forward_test-")
    assert row["code_commit"] == "cafe123"
    assert row["mfe_r"] is None and row["mae_r"] is None  # never approximated


def test_close_row_outcome_r_and_within_5s_ac(tmp_path):
    """outcome_r = pnl / risk; emitted within 5s of the verdict timestamp."""
    emitter = _emitter(tmp_path, _clock_after_verdict(2))
    assert emitter.emit_close(**CLOSE_KW) is True

    row = _rows(tmp_path)[0]
    assert row["event"] == "close"
    assert row["verdict_source"] == "live"
    assert row["outcome_r"] == pytest.approx(0.5)
    assert row["outcome_r_gross"] == pytest.approx(0.5)  # gross==net live
    assert row["cost_modeled"] is False
    assert row["exit_reason"] == "tp_hit"
    emitted = datetime.fromisoformat(row["emitted_at_utc"])
    assert (emitted - VERDICT_TS) <= timedelta(seconds=5), (
        "emission must land within 5s of the verdict (synchronous hook)")
    assert row["exit_ts"] == row["emitted_at_utc"]


def test_close_row_degraded_post_restart_still_lands(tmp_path):
    """A close with no known risk amount (restored-sizer restart) emits an
    honestly outcome-less row instead of being dropped."""
    emitter = _emitter(tmp_path, _clock_after_verdict(1))
    assert emitter.emit_close(
        row_key="sig_unknown", trade_id="live/sig_unknown", symbol="unknown",
        pnl=-12.5, risk_amount=None,
    ) is True
    row = _rows(tmp_path)[0]
    assert row["outcome_r"] is None
    assert row["exit_reason"] == "sl_hit"
    assert row["symbol"] == "unknown"
    assert row["side"] is None
    validate_row(row, strict_features=False)


def test_rejection_row(tmp_path):
    """Rejections record compatible rows (verdict_source=live, rejected)."""
    emitter = _emitter(tmp_path, _clock_after_verdict(0))
    assert emitter.emit_rejection(
        row_key="sig-9", trade_id="live/sig-9", symbol="XAUUSD",
        direction="SHORT", entry_ts=VERDICT_TS, strategy="srmr_plus",
        rejection_reason="below swarm threshold",
    ) is True
    row = _rows(tmp_path)[0]
    assert row["event"] == "rejection"
    assert row["exit_reason"] == "rejected"
    assert row["verdict_source"] == "live"
    assert row["rejection_reason"] == "below swarm threshold"
    assert row["side"] == -1
    validate_row(row, strict_features=False)


# ---------------------------------------------------------------------------
# m1: atomic writer + LOUD-not-fatal failure (red-side proof, §6.3)
# ---------------------------------------------------------------------------
def test_planted_writer_failure_is_loud_and_nonfatal(tmp_path, caplog, monkeypatch):
    """A planted write failure drops the row LOUDLY (ERROR + counter) and
    must NOT raise into the trading path; the emitter stays alive."""
    import rsi_v2.live_emission as le

    def _boom(path, data):
        raise OSError("disk full (planted)")

    monkeypatch.setattr(le, "write_atomic", _boom)
    emitter = _emitter(tmp_path, _clock_after_verdict(1))

    with caplog.at_level(logging.ERROR, logger="rsi_v2.live_emission"):
        assert emitter.emit_fill(**FILL_KW) is False  # no exception escaped

    assert emitter.dropped_rows == 1
    assert emitter.emitted_rows == 0
    assert not (tmp_path / "tft_trade_v1.jsonl").exists()
    error_records = [r for r in caplog.records
                     if r.levelno == logging.ERROR and "live emission FAILED" in r.message]
    assert error_records, "planted writer failure must log a visible ERROR"
    assert "row DROPPED" in error_records[0].getMessage()
    assert "fill:pos-1" in error_records[0].getMessage()

    # Writer restored: the emitter recovers and emits normally.
    monkeypatch.undo()
    assert emitter.emit_fill(**FILL_KW) is True
    assert emitter.dropped_rows == 1 and emitter.emitted_rows == 1
    assert len(_rows(tmp_path)) == 1


# ---------------------------------------------------------------------------
# m2 prerequisite: exactly-once by order/position key, restart-safe
# ---------------------------------------------------------------------------
def test_exactly_once_same_key(tmp_path):
    emitter = _emitter(tmp_path, _clock_after_verdict(1))
    assert emitter.emit_fill(**FILL_KW) is True
    assert emitter.emit_fill(**FILL_KW) is False  # duplicate delivery
    assert emitter.duplicate_skips == 1
    assert len(_rows(tmp_path)) == 1


def test_restart_safety_no_duplicate_after_reobserve(tmp_path):
    """A restart re-observing the same order must not duplicate rows: the
    new emitter rebuilds the key set from the rows file."""
    first = _emitter(tmp_path, _clock_after_verdict(1))
    assert first.emit_fill(**FILL_KW) is True
    assert first.emit_close(**CLOSE_KW) is True

    restarted = _emitter(tmp_path, _clock_after_verdict(30))
    # Restart re-observes BOTH events (e.g. fill ack replay + close retry):
    assert restarted.emit_fill(**FILL_KW) is False
    assert restarted.emit_close(**CLOSE_KW) is False
    assert restarted.duplicate_skips == 2
    assert restarted.emitted_rows == 0
    rows = _rows(tmp_path)
    assert len(rows) == 2
    keys = {f"{r['event']}:{r['row_key']}" for r in rows}
    assert keys == {"fill:pos-1", "close:pos-1"}
    # A genuinely new event on the restarted emitter still lands.
    assert restarted.emit_fill(**{**FILL_KW, "row_key": "pos-2",
                                  "trade_id": "live/pos-2"}) is True
    assert len(_rows(tmp_path)) == 3


def test_corrupt_existing_line_is_loud_and_nonfatal_on_scan(tmp_path, caplog):
    """Corrupt rows in an existing file cannot back the exactly-once set —
    loud ERROR, emitter still functional."""
    emitter = _emitter(tmp_path, _clock_after_verdict(1))
    assert emitter.emit_fill(**FILL_KW) is True
    rows_path = tmp_path / "tft_trade_v1.jsonl"
    rows_path.write_text(
        rows_path.read_text() + "{not json at all\n", encoding="utf-8")

    with caplog.at_level(logging.ERROR, logger="rsi_v2.live_emission"):
        restarted = _emitter(tmp_path, _clock_after_verdict(2))
    assert any("corrupt line" in r.getMessage() for r in caplog.records
               if r.levelno == logging.ERROR)
    # The valid key still dedupes; the garbage line cannot create ghosts.
    assert restarted.emit_fill(**FILL_KW) is False
    assert restarted.emit_rejection(
        row_key="sig-r", trade_id="live/sig-r", symbol="XAUUSD",
        strategy="srmr_plus",
    ) is True


# ---------------------------------------------------------------------------
# m1: artifact integrity (RSI2-15 style) + run identity
# ---------------------------------------------------------------------------
def test_checksum_sidecar_matches_rows_file(tmp_path):
    emitter = _emitter(tmp_path, _clock_after_verdict(1))
    emitter.emit_fill(**FILL_KW)
    emitter.emit_close(**CLOSE_KW)
    path = tmp_path / "tft_trade_v1.jsonl"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    sidecar = Path(str(path) + ".sha256").read_text()
    assert sidecar == f"{digest}  {path.name}\n"


def test_run_manifest_written_and_versioned(tmp_path):
    _emitter(tmp_path, _clock_after_verdict(1))
    manifest_path = tmp_path / RUN_MANIFEST_NAME
    payload = json.loads(manifest_path.read_text())
    assert payload["schema"] == LIVE_RUN_MANIFEST_SCHEMA
    assert payload["service"] == "blend_forward_test"
    assert payload["code_commit"] == "cafe123"
    assert payload["run_start_utc"] == "2026-11-24T15:00:00Z"
    assert payload["row_schema"] == TFT_SCHEMA
    assert payload["run_id"].startswith("live-blend_forward_test-")
    sidecar_digest = Path(str(manifest_path) + ".sha256").read_text().split()[0]
    assert sidecar_digest == hashlib.sha256(manifest_path.read_bytes()).hexdigest()


def test_resolve_code_commit_env_pin(tmp_path, monkeypatch):
    monkeypatch.setenv(CODE_COMMIT_ENV, "deadbee")
    assert resolve_code_commit(tmp_path) == "deadbee"


def test_resolve_code_commit_never_raises(tmp_path, monkeypatch):
    monkeypatch.delenv(CODE_COMMIT_ENV, raising=False)
    # tmp_path is not a git repo → honest 'unknown', never an exception.
    assert resolve_code_commit(tmp_path) == "unknown"


def test_emitter_counters_visible_in_stats(tmp_path):
    emitter = _emitter(tmp_path, _clock_after_verdict(1))
    emitter.emit_fill(**FILL_KW)
    emitter.emit_fill(**FILL_KW)
    stats = emitter.stats()
    assert stats["emitted_rows"] == 1
    assert stats["duplicate_skips"] == 1
    assert stats["dropped_rows"] == 0
    assert stats["rows_file"].endswith("tft_trade_v1.jsonl")
