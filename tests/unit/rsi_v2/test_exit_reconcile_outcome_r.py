"""Exit-reconcile / ``outcome_r`` reachability tests — card 1eb3a391.

Fake broker event streams only: no live services, no broker, no cTrader
session. Deal rows mirror the ``ctrader_broker.service.session_deals_fn``
wire shape (as-served snake_case; raw money ints + ``money_digits``).

Covers the card's acceptance criteria:

* **AC1** — a fixture ``deals_history`` + a tracked entry context with
  ``risk_amount`` produce a close row whose ``outcome_r`` AND
  ``exit_price`` are non-null (the R multiple was structurally
  unreachable before this card);
* **AC2** — the reconcile is invoked from the PRODUCTION startup path
  (test-proven call site: the engine's startup hook calls
  ``BlendForwardTestRunner.reconcile_exits_from_deals``);
* **AC3** — re-running the reconcile produces NO duplicate close rows
  (exactly-once via the emitter's row-key set), and the scoped
  ``backfill_outcome_r`` is idempotent too.

Nothing here touches the live ledger, the live artifacts dir, or the
broker — the backfill is exercised on in-memory fixtures only.
"""

from __future__ import annotations

import inspect
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[3]
for _p in (str(REPO / "scripts"), str(REPO / "src"), str(REPO / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from rsi_v2.exit_ledger import (  # noqa: E402
    backfill_outcome_r,
    build_exit_row,
    startup_reconcile,
)
from rsi_v2.live_emission import LiveRunIdentity, LiveTradeEmitter  # noqa: E402

RUN_START = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
IDENTITY = LiveRunIdentity(
    service="blend_forward_test", code_commit="dead123", run_start=RUN_START,
)
NOW = datetime(2026, 12, 7, 13, 40, 0, tzinfo=timezone.utc)

#: Risk denominator of the fixture trade: $100 risked, $145.80 realised →
#: outcome_r = 1.458 exactly. The deal's money fields are RAW ints at
#: ``money_digits=2`` (cents), scaled explicitly by the ledger
#: (gross 15000 - swap 120 - commission 300 = 14580 raw = $145.80).
RISK_AMOUNT = 100.0
EXPECTED_OUTCOME_R = 1.458


def _closing_deal(position_id=9101, *, exit_price=1.0850, executed_ms=None,
                  deal_id=555, symbol_id=1, gross_profit=15_000,
                  swap=-120, commission=-300, money_digits=2,
                  filled_volume=10_000, deal_status="FILLED",
                  trade_side="SELL") -> dict:
    """One closing deal row in the as-served wire shape (BUY position closed
    by a SELL deal: raw money ints at 5 digits; volume in raw units)."""
    return {
        "deal_id": deal_id,
        "order_id": 77001,
        "position_id": position_id,
        "volume": filled_volume,
        "filled_volume": filled_volume,
        "symbol_id": symbol_id,
        "created_ms": 1764500000000,
        "executed_ms": executed_ms or 1764501600000,
        "last_update_ms": 1764501600000,
        "execution_price": exit_price,
        "trade_side": trade_side,
        "deal_status": deal_status,
        "margin_rate": 0.02,
        "commission": commission,
        "base_to_usd_conversion_rate": 1.0,
        "money_digits": money_digits,
        "close_position_detail": {
            "entry_price": 1.0800,
            "gross_profit": gross_profit,
            "swap": swap,
            "commission": commission,
            "balance": 100_000_00000,
            "quote_to_deposit_conversion_rate": 1.0,
            "closed_volume": filled_volume,
            "balance_version": 1,
            "pnl_conversion_fee": 0,
            "money_digits": money_digits,
        },
    }


#: Tracked entry context — the risk denominator the card requires on the
#: fill row so ``outcome_r`` becomes reachable at all.
ENTRY_CTX = {
    "entry_ts": datetime(2026, 12, 7, 12, 30, 0, tzinfo=timezone.utc).isoformat(),
    "entry_price": 1.0800,
    "sl_price": 1.0750,
    "tp_price": 1.0900,
    "risk_amount": RISK_AMOUNT,
    "symbol": "EURUSD",
    "direction": "LONG",
    "strategy": "srmr_plus",
    "timeframe": "M15",
    "lots": 0.1,
}


def _rows(live_dir: Path) -> list[dict]:
    path = live_dir / "tft_trade_v1.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# AC1 — outcome_r / exit_price are reachable on the reconciled close row
# ---------------------------------------------------------------------------
def test_build_exit_row_has_non_null_outcome_r_and_exit_price():
    """AC1: fixture deal + tracked risk → non-null outcome_r AND exit_price."""
    deal = _closing_deal()
    row = build_exit_row(
        deal,
        run=IDENTITY,
        now=NOW,
        entry_ctx=dict(ENTRY_CTX),
        reconciled=True,
    )
    assert row["outcome_r"] == pytest.approx(EXPECTED_OUTCOME_R)
    assert row["outcome_r_gross"] == pytest.approx(EXPECTED_OUTCOME_R)
    assert row["exit_price"] == pytest.approx(1.0850)
    assert row["risk_amount"] == pytest.approx(RISK_AMOUNT)
    assert row["event"] == "close"
    # The honest basis of the number rides along with the row.
    assert row["exit_ledger"]["realised_pnl"] == pytest.approx(145.8)
    assert row["exit_ledger"]["risk_amount_basis"] == "tracked entry context"


def test_startup_reconcile_emits_close_row_with_outcome_r(tmp_path):
    """AC1 (integration shape): the reconcile over a fixture deals_history
    lands a close row whose outcome_r and exit_price are non-null."""
    emitter = LiveTradeEmitter(tmp_path / "live", run=IDENTITY, now_fn=lambda: NOW)
    summary = startup_reconcile(
        [_closing_deal()],
        emitter=emitter,
        entry_ctx_by_position={"9101": dict(ENTRY_CTX)},
    )
    assert summary["reconciled"] == 1
    rows = _rows(tmp_path / "live")
    assert len(rows) == 1
    close = rows[0]
    assert close["event"] == "close"
    assert close["outcome_r"] == pytest.approx(EXPECTED_OUTCOME_R)
    assert close["exit_price"] == pytest.approx(1.0850)
    assert close["risk_amount"] == pytest.approx(RISK_AMOUNT)


def test_startup_reconcile_dedupes_existing_backfill_row(tmp_path):
    """A close:deal backfill is already the position's active close."""
    emitter = LiveTradeEmitter(tmp_path / "live", run=IDENTITY, now_fn=lambda: NOW)
    rows_path = tmp_path / "live" / "tft_trade_v1.jsonl"
    rows_path.parent.mkdir(parents=True, exist_ok=True)
    rows_path.write_text(json.dumps({
        "event": "close", "row_key": "close:deal:555", "position_id": "9101",
    }) + "\n")
    summary = startup_reconcile(
        [_closing_deal()], emitter=emitter,
        entry_ctx_by_position={"9101": dict(ENTRY_CTX)},
    )
    assert summary["reconciled"] == 0
    assert summary["already_recorded"] == 1
    assert len(_rows(tmp_path / "live")) == 1


# ---------------------------------------------------------------------------
# AC2 — the reconcile is invoked from the production startup path
# ---------------------------------------------------------------------------
def test_startup_path_invokes_reconcile(monkeypatch):
    """AC2: the engine's startup hook calls the blend runner's
    ``reconcile_exits_from_deals`` with the broker deals it pulled."""
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    runner = SimpleNamespace()
    calls: list[dict] = []

    def _reconcile(deals, **kwargs):
        calls.append({"deals": deals, **kwargs})
        return {"reconciled": len(deals)}

    runner.reconcile_exits_from_deals = _reconcile

    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._blend_runner = runner
    engine._config = SimpleNamespace(broker_socket=None)
    monkeypatch.setattr(
        ForwardTestEngine, "_pull_startup_deals",
        lambda self, **kw: [_closing_deal()],
    )
    summary = engine._startup_reconcile_exits()
    assert summary["reconciled"] == 1
    assert len(calls) == 1
    assert calls[0]["deals"][0]["position_id"] == 9101


def test_startup_path_is_wired_into_engine_start():
    """AC2 (call-site pin): ``ForwardTestEngine.start`` — the production
    startup path — invokes the startup reconcile."""
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    src = inspect.getsource(ForwardTestEngine.start)
    assert "_startup_reconcile_exits" in src


def test_startup_reconcile_skips_without_blend_runner():
    """AC2 (negative): no blend runner → skip, never raise."""
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._blend_runner = None
    summary = engine._startup_reconcile_exits()
    assert "reconcile_skipped" in summary


def test_blend_runner_reconcile_passes_durable_context_as_risk_source(tmp_path):
    """AC2/AC1 seam: the blend runner enriches the reconcile's entry
    context from the DURABLE position-context store (in-memory wins), so
    a position opened in an earlier session still has its risk denominator
    and the reconciled close row carries a non-null outcome_r."""
    from forward_test.blend_runner import BlendForwardTestRunner

    runner = BlendForwardTestRunner(config={
        "account_balance": 10_000.0,
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": 0.03,
        "spread_pips": {},
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
        "position_context_path": str(tmp_path / "ctx" / "positions.jsonl"),
        "rsi_v2_live_artifacts_dir": str(tmp_path / "live"),
    })
    runner.record_position_context(
        "9101",
        symbol="EURUSD",
        strategy="srmr_plus",
        timeframe="M15",
        direction="LONG",
        entry_ts=datetime(2026, 12, 7, 12, 30, 0, tzinfo=timezone.utc),
        entry_price=1.0800,
        sl_price=1.0750,
        tp_price=1.0900,
        risk_amount=RISK_AMOUNT,
        lots=0.1,
    )
    summary = runner.reconcile_exits_from_deals([_closing_deal()])
    assert summary["reconciled"] == 1
    rows = _rows(tmp_path / "live")
    assert len(rows) == 1
    assert rows[0]["outcome_r"] == pytest.approx(EXPECTED_OUTCOME_R)
    assert rows[0]["exit_price"] == pytest.approx(1.0850)


# ---------------------------------------------------------------------------
# AC3 — idempotency
# ---------------------------------------------------------------------------
def test_reconcile_is_idempotent_no_duplicate_rows(tmp_path):
    """AC3: re-running the reconcile over the same deals adds NO row."""
    emitter = LiveTradeEmitter(tmp_path / "live", run=IDENTITY, now_fn=lambda: NOW)
    deals = [_closing_deal()]
    ctx = {"9101": dict(ENTRY_CTX)}

    first = startup_reconcile(deals, emitter=emitter, entry_ctx_by_position=ctx)
    second = startup_reconcile(deals, emitter=emitter, entry_ctx_by_position=ctx)
    assert first["reconciled"] == 1
    assert second["reconciled"] == 0
    assert second["already_recorded"] == 1
    rows = _rows(tmp_path / "live")
    assert len(rows) == 1


def test_reconcile_idempotent_across_emitter_restart(tmp_path):
    """AC3 (restart-safe): a NEW emitter over the same artifacts dir (the
    process restarted) rebuilds its key set from disk and still adds no
    duplicate row."""
    live_dir = tmp_path / "live"
    deals = [_closing_deal()]
    ctx = {"9101": dict(ENTRY_CTX)}

    emitter_a = LiveTradeEmitter(live_dir, run=IDENTITY, now_fn=lambda: NOW)
    startup_reconcile(deals, emitter=emitter_a, entry_ctx_by_position=ctx)
    emitter_b = LiveTradeEmitter(live_dir, run=IDENTITY, now_fn=lambda: NOW)
    summary = startup_reconcile(deals, emitter=emitter_b, entry_ctx_by_position=ctx)
    assert summary["reconciled"] == 0
    assert summary["already_recorded"] == 1
    assert len(_rows(live_dir)) == 1


# ---------------------------------------------------------------------------
# scoped, idempotent backfill of the EXISTING ledger
# ---------------------------------------------------------------------------
def test_backfill_outcome_r_updates_and_is_idempotent():
    """The backfill computes outcome_r/exit_price on EXISTING close rows
    and never rewrites a row that already carries an outcome."""
    rows = [{
        "event": "close",
        "row_key": "close:9101",
        "position_id": "9101",
        "outcome_r": None,
        "exit_price": None,
        "risk_amount": None,
        "exit_ledger": {"schema": "ayumi-exit-ledger-v1", "reconciled": False},
    }]
    deals = [_closing_deal()]
    ctx = {"9101": dict(ENTRY_CTX)}

    out, stats = backfill_outcome_r(rows, deals, entry_ctx_by_position=ctx)
    assert stats["updated"] == 1
    assert out[0]["outcome_r"] == pytest.approx(EXPECTED_OUTCOME_R)
    assert out[0]["exit_price"] == pytest.approx(1.0850)
    assert out[0]["exit_ledger"]["backfill"]["risk_amount"] == pytest.approx(RISK_AMOUNT)

    out2, stats2 = backfill_outcome_r(out, deals, entry_ctx_by_position=ctx)
    assert stats2["updated"] == 0
    assert stats2["already_had_outcome"] == 1
    assert out2 == out


def test_backfill_is_scoped_and_never_fabricates():
    """A row with no closing deal, no realised P&L, or no risk denominator
    stays byte-identical and the reason is counted."""
    rows = [
        {"event": "close", "position_id": "1", "outcome_r": None},   # no closing deal
        {"event": "close", "position_id": "2", "outcome_r": None},   # deal without close detail
        {"event": "close", "position_id": "3", "outcome_r": None},   # no risk denominator
        {"event": "fill", "position_id": "9101", "outcome_r": None},  # not a close
    ]
    no_detail = _closing_deal(position_id=2)
    no_detail["close_position_detail"] = None
    deals = [
        _closing_deal(position_id=1),
        no_detail,
        _closing_deal(position_id=3),
    ]
    ctx = {"9101": dict(ENTRY_CTX)}  # only 9101 has a risk denominator

    out, stats = backfill_outcome_r(rows, deals, entry_ctx_by_position=ctx)
    assert stats["updated"] == 0
    # position 2: its deal carries no close detail → not a closing deal.
    assert stats["no_closing_deal"] == 1
    # positions 1 and 3: a closing deal with P&L, but no risk denominator →
    # the rows stay honestly outcome-less.
    assert stats["no_risk_denominator"] == 2
    assert out == rows  # byte-identical — nothing fabricated


# ---------------------------------------------------------------------------
# fill rows carry the risk denominator (the R-multiple precondition)
# ---------------------------------------------------------------------------
def test_fill_row_carries_risk_amount(tmp_path):
    """A fill row emitted with a tracked risk_amount carries it — the
    precondition for a non-null outcome_r on the matching close row."""
    from forward_test.blend_runner import BlendForwardTestRunner

    runner = BlendForwardTestRunner(config={
        "account_balance": 10_000.0,
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": 0.03,
        "spread_pips": {},
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
        "position_context_path": str(tmp_path / "ctx" / "positions.jsonl"),
        "rsi_v2_live_artifacts_dir": str(tmp_path / "live"),
    })
    emitted = runner.notify_late_fill(
        order_id="ord-1",
        symbol="EURUSD",
        direction="LONG",
        entry_ts=datetime(2026, 12, 7, 12, 30, 0, tzinfo=timezone.utc),
        strategy="srmr_plus",
        position_id="9101",
        entry_price=1.0800,
        sl_price=1.0750,
        tp_price=1.0900,
        risk_amount=RISK_AMOUNT,
        lots=0.1,
    )
    assert emitted is True
    rows = _rows(tmp_path / "live")
    assert len(rows) == 1
    assert rows[0]["event"] == "fill"
    assert rows[0]["risk_amount"] == pytest.approx(RISK_AMOUNT)
    assert rows[0]["features"]["risk_amount_target"] == pytest.approx(RISK_AMOUNT)


def test_fill_row_risk_amount_gap_filled_from_durable_context(tmp_path):
    """A fill row emitted WITHOUT an in-memory risk takes the durable
    position-context store's risk as the gap-filler (in-memory wins)."""
    from forward_test.blend_runner import BlendForwardTestRunner

    runner = BlendForwardTestRunner(config={
        "account_balance": 10_000.0,
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": 0.03,
        "spread_pips": {},
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
        "position_context_path": str(tmp_path / "ctx" / "positions.jsonl"),
        "rsi_v2_live_artifacts_dir": str(tmp_path / "live"),
    })
    runner.record_position_context(
        "9202", symbol="EURUSD", strategy="srmr_plus", timeframe="M15",
        direction="LONG", entry_price=1.0800, sl_price=1.0750,
        tp_price=1.0900, risk_amount=77.5, lots=0.1,
    )
    emitted = runner.notify_late_fill(
        order_id="ord-2",
        symbol="EURUSD",
        direction="LONG",
        entry_ts=datetime(2026, 12, 7, 12, 30, 0, tzinfo=timezone.utc),
        strategy="srmr_plus",
        position_id="9202",
        entry_price=1.0800,
        sl_price=1.0750,
        tp_price=1.0900,
        risk_amount=None,
        lots=0.1,
    )
    assert emitted is True
    rows = _rows(tmp_path / "live")
    assert rows[0]["risk_amount"] == pytest.approx(77.5)


# ---------------------------------------------------------------------------
# FAIL-CLOSED — an unresolved broker account id must NEVER reach the broker
# ---------------------------------------------------------------------------
def test_startup_deals_pull_skipped_when_account_id_unresolved(
    monkeypatch, caplog,
):
    """Negative path: ``_resolve_broker_account_id()`` returns ``None``
    (no exception raised) → the pull is SKIPPED fail-closed.

    A ``None`` account_id would make ``deals_history`` fall back to the
    broker's default/primary account — a cross-account pull. So the
    engine must log the skip and must NOT call the broker client at all.
    """
    import ctrader_broker.client as broker_client_mod
    from adapters.ctrader.forward_test_engine import ForwardTestEngine

    calls: list[dict] = []

    class _SpyBrokerClient:
        def __init__(self, socket_path):
            self.socket_path = socket_path

        def deals_history(self, from_ms, to_ms, **kwargs):
            calls.append({"from_ms": from_ms, "to_ms": to_ms, **kwargs})
            return {"deals": [_closing_deal()]}

    monkeypatch.setattr(
        broker_client_mod, "BrokerClient", _SpyBrokerClient,
    )

    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._config = SimpleNamespace(broker_socket="/tmp/does-not-exist.sock")
    monkeypatch.setattr(
        ForwardTestEngine, "_resolve_broker_account_id",
        lambda self: None,
    )

    with caplog.at_level(logging.WARNING, logger="ayumi.forward_test"):
        deals = engine._pull_startup_deals()

    # The broker client was NEVER asked for deals (no cross-account pull).
    assert calls == []
    # And the reconcile produced nothing.
    assert deals == []
    # The skip is observable in the logs.
    assert any(
        "account id unresolved" in rec.getMessage()
        and "SKIPPED" in rec.getMessage()
        for rec in caplog.records
    ), [rec.getMessage() for rec in caplog.records]
