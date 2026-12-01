"""exit_ledger.py — exit-event rows + startup reconcile from broker deals.

Card eb8063b8 (PartB-1 of the record-everything Part B decomposition):
every fill must eventually get an EXIT row — exit_ts, exit_price,
exit_reason (``tp``/``sl``/``manual``/``server-closed``/``unknown``),
symbol, volume, realised PnL/R (net, honest None when the wire lacks it),
MFE R, MAE R, bars_held — recovered from broker position/deal events over
the EXISTING IPC surface (``deals-history``; never a second cTrader
session).

Sources of exit truth:
  * LIVE: the roster's terminal-close verdict path (blend_runner →
    LiveTradeEmitter.emit_close) — the deal wire carries no close reason
    (card 21f19906 provider-fact discipline), so the live path classifies
    from tracked context (manual-request flag, SL/TP price match).
  * RECONCILE: exits that happened while the roster was DOWN (restarts,
    reboots, hand closes on the second account) are recovered at startup
    from a ``BrokerClient.deals_history`` pull via
    :func:`startup_reconcile`. A closing deal whose
    ``close:<position_id>`` row already exists is skipped (exactly-once,
    emitter key set — restart-safe); anything else lands, never silently
    dropped.

Honesty rules (card AC, df83a7e6 lineage):
  * realised PnL: net = (gross_profit + swap + commission) / 10**money_digits
    from the deal's closePositionDetail — EXPLICIT scaling of raw money
    ints with the basis recorded on the row; None when the detail is
    absent.
  * realised R: pnl / tracked risk_amount; None when either side unknown —
    never a fabricated 0.0-R.
  * MFE/MAE/bars_held: not computable from deal history (no intrabar
    extremes, no bar index on the wire) — None WITH a machine-readable
    reason, never approximated.
  * volume: the deal wire carries filled_volume in raw units that need the
    symbol lotSize to become lots — raw value recorded, lots=None + reason
    unless the caller supplied the tracked lots.

This module NEVER touches live services and never raises into the trading
path (callers go through the emitter's LOUD-not-fatal emit).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from rsi_v2.live_emission import LiveRunIdentity, LiveTradeEmitter, build_close_row

logger = logging.getLogger("rsi_v2.exit_ledger")

#: Versioned schema identity for the exit-ledger extras block.
EXIT_LEDGER_SCHEMA = "ayumi-exit-ledger-v1"

#: Exit-reason taxonomy (card AC1).
EXIT_REASON_TP = "tp"
EXIT_REASON_SL = "sl"
EXIT_REASON_MANUAL = "manual"
EXIT_REASON_SERVER_CLOSED = "server-closed"
EXIT_REASON_UNKNOWN = "unknown"

#: Classification tolerance: an exit within this fraction of the SL/TP
#: distance from the tracked level attributes to that level; farther out
#: it stays honestly unattributed (``server-closed``).
_LEVEL_MATCH_FRACTION = 0.25

MFE_MAE_UNMEASURABLE_REASON = (
    "not computable from broker deal history (no intrabar extremes on the wire)"
)
BARS_HELD_UNMEASURABLE_REASON = (
    "not computable from broker deal history (no bar indices on the wire)"
)
VOLUME_LOTS_UNRESOLVED_REASON = (
    "wire filled_volume needs the symbol lotSize to become lots; lotSize "
    "not tracked for this position"
)

#: Deal status values that count as an executed closing deal (ProtoOADealStatus).
CLOSING_DEAL_STATUSES = frozenset({"FILLED"})


# ---------------------------------------------------------------------------
# deal-fact extraction (wire shape per ctrader_broker.service.session_deals_fn)
# ---------------------------------------------------------------------------
def is_closing_deal(deal_row: dict[str, Any]) -> bool:
    """True when the served deal row carries closePositionDetail and an
    executed status — i.e. it closed (part of) a position."""
    return (
        deal_row.get("close_position_detail") is not None
        and str(deal_row.get("deal_status", "")) in CLOSING_DEAL_STATUSES
    )


def realised_pnl_net(deal_row: dict[str, Any]) -> tuple[Any, str | None]:
    """Net realised PnL from the deal's closePositionDetail.

    Net = (gross_profit + swap + commission) scaled by 10**-money_digits —
    explicit, with the basis string returned alongside so the row records
    HOW the number was produced (never a silent scaling). Returns
    ``(None, reason)`` when the deal has no close detail.
    """
    cpd = deal_row.get("close_position_detail")
    if cpd is None:
        return None, "closePositionDetail absent on the deal wire row"
    money_digits = int(cpd.get("money_digits", 0))
    raw = (
        int(cpd.get("gross_profit", 0))
        + int(cpd.get("swap", 0))
        + int(cpd.get("commission", 0))
    )
    scale = float(10 ** (-money_digits))
    basis = (
        "gross_profit + swap + commission over 10**-money_digits "
        f"(raw={raw}, money_digits={money_digits})"
    )
    return round(raw * scale, 6), basis


# ---------------------------------------------------------------------------
# exit-reason classification (pure; no wire, no session)
# ---------------------------------------------------------------------------
def classify_exit_reason(
    *,
    exit_price: Any = None,
    entry_price: Any = None,
    sl_price: Any = None,
    tp_price: Any = None,
    manual: bool = False,
    has_close_detail: bool = False,
) -> tuple[str, str]:
    """Classify ONE exit into the card taxonomy; return (reason, basis).

    Order of evidence (most-trusted first):
      1. manual request flag (roster/operator close) → ``manual``;
      2. tracked SL/TP + exit price within tolerance → ``sl`` / ``tp``;
      3. closing deal with close detail but no attributable level →
         ``server-closed`` (reason is NOT on the broker wire — card
         21f19906 — so an unmatched server close is never guessed as
         tp/sl);
      4. otherwise ``unknown`` (no close data at all).
    """
    if manual:
        return (
            EXIT_REASON_MANUAL,
            "close explicitly requested by the operator/roster close path",
        )
    try:
        if None not in (exit_price, entry_price, sl_price, tp_price):
            exit_f, entry_f = float(exit_price), float(entry_price)
            sl_f, tp_f = float(sl_price), float(tp_price)
            dists = [abs(entry_f - sl_f), abs(tp_f - entry_f)]
            dists = [d for d in dists if d > 0]
            tol = _LEVEL_MATCH_FRACTION * min(dists) if dists else 0.0
            if tol > 0 and abs(exit_f - tp_f) <= tol:
                return EXIT_REASON_TP, "exit price matched tracked TP within tolerance"
            if tol > 0 and abs(exit_f - sl_f) <= tol:
                return EXIT_REASON_SL, "exit price matched tracked SL within tolerance"
    except (TypeError, ValueError):
        pass
    if has_close_detail:
        return (
            EXIT_REASON_SERVER_CLOSED,
            "closing deal served with closePositionDetail; close reason is not "
            "on the broker wire and no tracked SL/TP matched",
        )
    return EXIT_REASON_UNKNOWN, "no close detail and no tracked context for this exit"


# ---------------------------------------------------------------------------
# exit-row construction
# ---------------------------------------------------------------------------
def build_exit_row(
    deal_row: dict[str, Any],
    *,
    run: LiveRunIdentity,
    now: datetime,
    entry_ctx: dict[str, Any] | None = None,
    manual: bool = False,
    reconciled: bool = False,
) -> dict[str, Any]:
    """Build ONE tft_trade_v1 close-shaped EXIT row from a broker deal row.

    ``entry_ctx`` (when the ledger tracked the entry) may carry: entry_ts,
    entry_price, sl_price, tp_price, risk_amount, symbol, direction,
    strategy, timeframe, lots. Everything the deal wire alone cannot know
    lands as None with a reason in the ``exit_ledger`` extras block.
    """
    ctx = entry_ctx or {}
    cpd = deal_row.get("close_position_detail")
    pnl_net, pnl_basis = realised_pnl_net(deal_row)
    exit_price = deal_row.get("execution_price")
    if exit_price in (None, "", 0):
        exit_price = None
    reason, basis = classify_exit_reason(
        exit_price=exit_price,
        entry_price=ctx.get("entry_price"),
        sl_price=ctx.get("sl_price"),
        tp_price=ctx.get("tp_price"),
        manual=manual,
        has_close_detail=cpd is not None,
    )
    risk_amount = ctx.get("risk_amount")
    outcome_r = None
    if pnl_net is not None and risk_amount is not None:
        try:
            risk = float(risk_amount)
            if risk > 0:
                outcome_r = round(float(pnl_net) / risk, 6)
        except (TypeError, ValueError):
            outcome_r = None
    executed_ms = int(deal_row.get("executed_ms", 0) or 0)
    exit_ts = (
        datetime.fromtimestamp(executed_ms / 1000, tz=timezone.utc).isoformat()
        if executed_ms
        else now.isoformat()
    )
    position_id = deal_row.get("position_id")
    pid = str(position_id) if position_id not in (None, 0, "0", "") else None
    symbol = ctx.get("symbol") or (
        f"symbol_id:{deal_row.get('symbol_id')}" if deal_row.get("symbol_id") is not None
        else "unknown"
    )
    side_txt = str(deal_row.get("trade_side", ""))
    direction = -1 if side_txt.upper() == "SELL" else (
        1 if side_txt.upper() == "BUY" else ctx.get("direction")
    )
    # Closing deals carry the OPPOSITE side of the position they closed.
    if isinstance(direction, int) and cpd is not None:
        direction = -direction
    row_key = f"close:{pid}" if pid else f"close:deal:{deal_row.get('deal_id')}"
    trade_id = f"live/{pid}" if pid else f"live/deal/{deal_row.get('deal_id')}"
    lots = ctx.get("lots")
    row = build_close_row(
        row_key=row_key,
        trade_id=trade_id,
        symbol=symbol,
        pnl=pnl_net,
        run=run,
        now=now,
        direction=direction,
        entry_ts=ctx.get("entry_ts"),
        entry_price=ctx.get("entry_price"),
        sl_price=ctx.get("sl_price"),
        tp_price=ctx.get("tp_price"),
        exit_price=exit_price,
        strategy=ctx.get("strategy"),
        timeframe=ctx.get("timeframe", "unknown"),
        risk_amount=risk_amount,
        exit_reason=reason,
        position_id=pid,
        extra_fields={
            "exit_ledger": {
                "schema": EXIT_LEDGER_SCHEMA,
                "reconciled": bool(reconciled),
                "deal_id": deal_row.get("deal_id"),
                "position_id": pid,
                "exit_reason_basis": basis,
                "realised_pnl": pnl_net,
                "realised_pnl_basis": pnl_basis,
                "volume_raw": deal_row.get("filled_volume"),
                "volume_lots": lots,
                "volume_lots_reason": (
                    None if lots is not None else VOLUME_LOTS_UNRESOLVED_REASON
                ),
                "mfe_r": None,
                "mfe_r_reason": MFE_MAE_UNMEASURABLE_REASON,
                "mae_r": None,
                "mae_r_reason": MFE_MAE_UNMEASURABLE_REASON,
                "bars_held": None,
                "bars_held_reason": BARS_HELD_UNMEASURABLE_REASON,
                "risk_amount_basis": (
                    "tracked entry context" if risk_amount is not None
                    else "no tracked risk amount for this position"
                ),
            },
        },
    )
    row["exit_ts"] = exit_ts  # broker execution time, not reconcile time
    return row


# ---------------------------------------------------------------------------
# startup reconcile
# ---------------------------------------------------------------------------
def startup_reconcile(
    deals: list[dict[str, Any]],
    *,
    emitter: LiveTradeEmitter,
    entry_ctx_by_position: dict[str, dict[str, Any]] | None = None,
    manual_position_ids: frozenset[str] | set[str] = frozenset(),
    now: datetime | None = None,
) -> dict[str, Any]:
    """Recover exits that happened while the roster was down (AC2).

    For every EXECUTED closing deal in the broker ``deals-history`` pull:
    skip when ``close:<position_id>`` already landed (live close or a
    prior reconcile — exactly-once, restart-safe), otherwise emit the
    exit row through the emitter. Never silently drops: deals that cannot
    resolve a position id are counted LOUDLY in the summary.

    ``manual_position_ids`` marks positions the owner hand-closed during
    the down window (operator report / roster close log) → ``manual``.
    """
    now = now or datetime.now(timezone.utc)
    ctx_by_pos = entry_ctx_by_position or {}
    reconciled_pids: set[str] = set()
    summary: dict[str, Any] = {
        "deals_seen": len(deals),
        "closing_deals": 0,
        "reconciled": 0,
        "already_recorded": 0,
        "no_position_id": 0,
        "dropped": 0,
        "reconciled_position_ids": [],
    }
    for deal_row in deals:
        if not isinstance(deal_row, dict) or not is_closing_deal(deal_row):
            continue
        summary["closing_deals"] += 1
        pid = deal_row.get("position_id")
        pid_s = str(pid) if pid not in (None, 0, "0", "") else None
        if pid_s is None:
            summary["no_position_id"] += 1
            logger.error(
                "exit-ledger reconcile: executed closing deal_id=%s carries no "
                "position id — recording under the deal key (never silently "
                "dropped)", deal_row.get("deal_id"),
            )
        else:
            if emitter.has_row("close", f"close:{pid_s}"):
                summary["already_recorded"] += 1
                continue
        row = build_exit_row(
            deal_row,
            run=emitter._run,
            now=now,
            entry_ctx=ctx_by_pos.get(pid_s) if pid_s else None,
            manual=pid_s in manual_position_ids if pid_s else False,
            reconciled=True,
        )
        if emitter.emit_prebuilt("close", row):
            summary["reconciled"] += 1
            if pid_s:
                summary["reconciled_position_ids"].append(pid_s)
        else:
            summary["dropped"] += 1
        if pid_s:
            reconciled_pids.add(pid_s)
    # AC2 tail case: a hand close REPORTED (operator / roster close log) for
    # which the broker pull served NO closing deal — record it as unknown +
    # note, never silently dropped.
    for pid_s in sorted(set(manual_position_ids) - reconciled_pids):
        if emitter.has_row("close", f"close:{pid_s}"):
            summary["already_recorded"] += 1
            continue
        row = build_exit_row(
            {
                "deal_id": None,
                "position_id": pid_s,
                "executed_ms": 0,
                "execution_price": None,
                "trade_side": None,
                "deal_status": "FILLED",
                "close_position_detail": None,
            },
            run=emitter._run,
            now=now,
            entry_ctx=ctx_by_pos.get(pid_s),
            reconciled=True,
        )
        row["exit_reason"] = EXIT_REASON_UNKNOWN
        row["exit_ledger"]["manual_reported_no_deal_data"] = True
        row["exit_ledger"]["exit_reason_basis"] = (
            "manual close reported by the operator/roster close log; no broker "
            "deal data available in the pulled window"
        )
        if emitter.emit_prebuilt("close", row):
            summary["reconciled"] += 1
            summary["reconciled_position_ids"].append(pid_s)
            summary["manual_no_deal_data"] = summary.get("manual_no_deal_data", 0) + 1
        else:
            summary["dropped"] += 1
    if summary["reconciled"]:
        logger.info(
            "exit-ledger startup reconcile: %d exit(s) recovered from broker "
            "deal history (%d already recorded, %d closing deals seen)",
            summary["reconciled"], summary["already_recorded"],
            summary["closing_deals"],
        )
    return summary
