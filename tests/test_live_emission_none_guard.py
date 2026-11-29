"""Card ea7a2d6b (AC2) — live_emission None-guard pins at the module surface.

The T0 live failure ("RSI v2 live emission hook failed (non-fatal):
TypeError") was an unguarded ``pnl > 0`` comparison in ``build_close_row``
on the deployed 2026-11-24 live_emission.py — fixed on main by card
df83a7e6 (8b3919be). These pins hold the guard at the exact surface that
raised: ``pnl=None`` never raises, never fabricates an exit reason or an R
multiple, and the close row still lands exactly once via ``emit_close``.

Fixture-driven, no live services, tmp paths only (never the live ledger).
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

WORKTREE = Path.cwd()
SCRIPTS = WORKTREE / "scripts"
SRC_FOREX_BOT = WORKTREE / "src" / "forex_bot"
for _p in (str(SCRIPTS), str(SRC_FOREX_BOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from rsi_v2.live_emission import (  # noqa: E402
    LiveRunIdentity,
    LiveTradeEmitter,
    build_close_row,
)

RUN = LiveRunIdentity(
    service="unit",
    code_commit="test",
    run_start=datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc),
)
NOW = datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc)


def test_build_close_row_pnl_none_never_raises_or_fabricates():
    """The T0 regression: pnl=None with a known risk denominator must not
    raise and must keep outcome_r AND exit_reason honestly None."""
    row = build_close_row(
        row_key="close:1", trade_id="live/1", symbol="EURUSD", pnl=None,
        run=RUN, now=NOW, risk_amount=100.0, exit_price=1.1,
    )
    assert row["event"] == "close"
    assert row["outcome_r"] is None
    assert row["outcome_r_gross"] is None
    assert row["exit_reason"] is None  # never a fabricated tp_hit/sl_hit
    assert row["exit_ts"] == NOW.isoformat()
    assert row["exit_price"] == 1.1


def test_build_close_row_no_risk_denominator_stays_outcome_less():
    """pnl known but risk_amount unknown -> outcome_r None (an R multiple
    needs BOTH numerator and denominator); pnl-sign exit reason stands."""
    row = build_close_row(
        row_key="close:2", trade_id="live/2", symbol="EURUSD", pnl=-5.0,
        run=RUN, now=NOW, risk_amount=None,
    )
    assert row["outcome_r"] is None
    assert row["exit_reason"] == "sl_hit"


def test_build_close_row_known_pnl_and_risk_still_compute_r():
    row = build_close_row(
        row_key="close:3", trade_id="live/3", symbol="EURUSD", pnl=12.0,
        run=RUN, now=NOW, risk_amount=100.0,
    )
    assert row["outcome_r"] == 0.12
    assert row["exit_reason"] == "tp_hit"


def test_emit_close_pnl_none_lands_exactly_once(tmp_path: Path):
    """emit_close with pnl=None: row lands ONCE on disk, outcome-less;
    a redelivered close is an exactly-once skip, not a second row."""
    emitter = LiveTradeEmitter(tmp_path, RUN)
    ok = emitter.emit_close(
        row_key="close:42", trade_id="live/42", symbol="EURUSD", pnl=None,
    )
    assert ok is True
    dup = emitter.emit_close(
        row_key="close:42", trade_id="live/42", symbol="EURUSD", pnl=None,
    )
    assert dup is False
    assert emitter.duplicate_skips == 1
    assert emitter.dropped_rows == 0
    lines = (tmp_path / "tft_trade_v1.jsonl").read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["event"] == "close"
    assert row["row_key"] == "close:42"
    assert row["outcome_r"] is None
    assert row["exit_reason"] is None
