"""Risk-budget detail provider — broker positions → OpenPositionRisk rows.

Card 455dac59 (global concurrent risk-budget gate, owner 2026-11-26).
Bridges the CB1 broker IPC surface (``ctrader_broker.BrokerClient``) to the
``RiskAuthority`` per-position detail seam: each risk-budget check re-reads
LIVE positions, so a terminal close OR an SL→entry amendment (ladder L2
+0.5R rung, tier-1 profit, or any manual/broker SL move) releases that
position's budget slice same-tick — no parallel position tracking.

Fail-closed contract (mirrors RiskAuthority._open_positions):
  * any broker/wire fault raises — the authority treats a provider fault
    as budget exhausted and rejects (never opens on missing data);
  * a position WITHOUT a stop-loss is unbounded risk: counted AT RISK
    with risk_fraction 1.0 (full equity) until an SL exists;
  * an unknown symbol (no lot-size ground truth) raises — fail loud.

Risk math (fractions of equity):
  units        = lots × LOT_SIZE_UNITS[symbol]
                 (ground truth: config/engines/slot-a/symbol-lot-sizes.yaml,
                 card 0b27abc1 SEV-1 ruling — cTrader wire volume = lots ×
                 lotSize units; XAUUSD 100 oz/lot, XAGUSD 5000 oz/lot,
                 FX majors 100_000 units/lot)
  risk_quote   = |entry − SL| × units          (in the QUOTE currency)
  risk_usd     = risk_quote / entry            when the symbol STARTS with
                 USD (quote currency is the base-quoted pair's counter, e.g.
                 USDJPY: risk is JPY, converted at the entry price);
                 risk_quote unchanged           when the symbol ENDS with USD
                 (EURUSD, GBPUSD, XAUUSD, XAGUSD are USD-quoted);
                 otherwise raises (no conversion ground truth — fail loud).
  risk_fraction = risk_usd / equity

Equity basis: the broker account snapshot balance (AME convention while a
live floating-PnL equity feed is not wired; the balance supersedes seeds
once known, AME-5). Import discipline: this module NEVER imports the
cTrader adapter stack — it rides the broker client like every other
consumer (RULE #1, CB1).
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Iterable

from ame_risk import OpenPositionRisk

logger = logging.getLogger("ayumi.ame.risk.budget")

#: Units per 1.0 lot (card 0b27abc1 ground truth — symbol-lot-sizes.yaml).
LOT_SIZE_UNITS: dict[str, int] = {
    "XAUUSD": 100,
    "XAGUSD": 5000,
    "USDJPY": 100_000,
    "EURUSD": 100_000,
    "GBPUSD": 100_000,
}

#: Direction mapping (account_state.Position side → gate direction).
_SIDE_TO_DIRECTION = {"BUY": "LONG", "SELL": "SHORT"}


def position_risk_fraction(
    row: dict[str, Any], equity: float, *, no_sl_fraction: float = 1.0
) -> float:
    """Fraction of equity lost at SL for one broker position dict row.

    A row without an SL (or with SL on the WRONG side — already past entry
    is risk-free by the at-risk rule, not an error) is handled by the
    at-risk predicate; this function only prices the SL distance. A
    missing SL prices as ``no_sl_fraction`` (default 1.0 = full equity —
    fail-closed: unbounded risk consumes the whole budget).
    """
    symbol = str(row.get("symbol") or "").upper()
    sl = row.get("sl")
    if sl is None:
        logger.warning(
            "[AME Risk Budget] position %s (%s) has NO stop-loss — priced as "
            "full-equity risk (fail-closed, unbounded)",
            row.get("position_id"), symbol,
        )
        return float(no_sl_fraction)
    units = LOT_SIZE_UNITS.get(symbol)
    if units is None:
        raise ValueError(
            f"no lot-size ground truth for symbol {symbol!r} "
            "(symbol-lot-sizes.yaml card 0b27abc1) — fail loud"
        )
    entry = float(row["entry_price"])
    stop = float(sl)
    lots = float(row.get("volume_lots") or 0.0)
    distance = abs(entry - stop)
    risk_quote = distance * lots * units
    if symbol.startswith("USD"):
        risk_usd = risk_quote / entry  # quote-currency risk converted at entry
    elif symbol.endswith("USD"):
        risk_usd = risk_quote
    else:
        raise ValueError(
            f"no quote-currency conversion ground truth for {symbol!r} — fail loud"
        )
    return risk_usd / float(equity)


def broker_positions_detail_provider(
    client: Any, *, account_id: int | None = None
) -> Callable[[], Iterable[OpenPositionRisk]]:
    """Build a RiskAuthority detail provider over the broker IPC client.

    ``client`` is a ``ctrader_broker.BrokerClient`` (duck-typed: needs
    ``positions()`` and ``account()``). Every call re-reads live positions —
    close and SL→entry release budget same-tick by construction.

    Faults (BrokerUnavailableError / BrokerProtocolError / ValueError from
    the pricing path) propagate: the authority fails the check CLOSED.
    """
    def provider() -> Iterable[OpenPositionRisk]:
        snapshot = client.positions() or {}
        account = client.account() or {}
        equity = account.get("balance")
        if equity is None or float(equity) <= 0:
            raise ValueError(
                "risk-budget provider: no usable equity from broker account "
                f"snapshot (balance={equity!r}) — fail closed"
            )
        rows: list[OpenPositionRisk] = []
        for row in snapshot.get("positions") or []:
            side = str(row.get("side") or "").upper()
            direction = _SIDE_TO_DIRECTION.get(side)
            sl = row.get("sl")
            entry = float(row["entry_price"])
            if sl is None:
                # No SL = unbounded risk: force the at-risk predicate TRUE
                # (LONG at-risk iff SL < entry; SHORT iff SL > entry) by
                # parking the SL a hair beyond entry.
                if direction == "SHORT":
                    effective_sl = entry + 1e-6
                else:
                    direction = direction or "LONG"
                    effective_sl = entry - 1e-6
            else:
                effective_sl = float(sl)
            rows.append(
                OpenPositionRisk(
                    position_id=str(row.get("position_id")),
                    symbol=str(row.get("symbol") or "").upper(),
                    # Unknown side stays empty → OpenPositionRisk.is_at_risk
                    # treats it conservatively as at-risk.
                    direction=direction or "",
                    entry_price=entry,
                    stop_loss=effective_sl,
                    risk_fraction=position_risk_fraction(row, float(equity)),
                )
            )
        if rows:
            logger.info(
                "[AME Risk Budget] %d open position(s) priced against equity "
                "%.2f (account=%s)",
                len(rows), float(equity), account_id,
            )
        return rows

    return provider


__all__ = [
    "LOT_SIZE_UNITS",
    "broker_positions_detail_provider",
    "position_risk_fraction",
]
