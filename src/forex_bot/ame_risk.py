"""AME RiskAuthority — global FTMO caps across ALL slots combined (REQ AME-5).

Slice C (card 279bb0e1-6413-4d96-a4d7-3de530197b4f). Golden spec:
docs/specs/ayumi-engine-framework-1.1.0.md (workspace repo).

Check order (card m1): kill-switch -> global -> per-strategy -> execute.
Every rejection records WHICH gate rejected (:attr:`RiskDecision.gate`),
is journaled with full attribution (AME-7), and feeds the posture-A
consecutive-rejection latch (REQ AME-6).

Global caps (spec R1, canonical; fractions of initial balance):

- daily loss       3%   (``risk.ftmo_params.FTMO_DAILY_DD_LIMIT_PCT``)
- total drawdown  10%   (``risk.ftmo_params.FTMO_TOTAL_DD_LIMIT_PCT``)
- trades/day        4   (ALL slots combined)
- concurrent        2   (broker-derived registry — never slot-liveness)
- risk per trade  0.5%  (``risk.ftmo_params.FTMO_RISK_PER_TRADE_PCT``)

A6 formula (council R4) — implemented per FTMO's documented definition,
ftmo.com/en/trading-objectives (fetched 2026-11-04):

- Maximum Daily Loss (1-Step): a limit below which account EQUITY
  (Balance + Open Positions P/L +/- Swaps - Commissions) cannot drop.
  The limit equals the account BALANCE recorded at the start of the
  trading day minus 3% of the Initial Simulated Capital; on the first
  day the balance used is the Initial Simulated Capital itself.
- Maximum Loss (1-Step): an end-of-day TRAILING limit: the highest
  midnight balance across days (or the Initial, if higher) minus 10% of
  the Initial. It may rise but never fall.
- Both limits are EQUITY floors — floating P&L counts (test-proven).

Day boundary: the internal trading day rolls at America/Toronto midnight,
per ``risk.ftmo_guard`` (Owner ruling 2026-07-17) — the golden spec pins
"Trading-day boundary per ``risk.ftmo_guard``". FTMO's documented
boundary is 00:00 CE(S)T; the dollar math is identical and only the reset
timing diverges. That divergence is recorded here and in the A6 test
docstring: the internal budget resets on the Owner-ruled boundary while
FTMO's own reporting runs on CE(S)T ( Slice E schedules cutover at the
FTMO day boundary for exactly this reason, AME-17).

Day-caps continuity (AME-5): at boot, trades-used and realized-loss
accrual for the current trading day are SEEDED from broker deal history
(``seed_from_deals``), so a restart or cutover never resets the daily
budget mid-day. Until the first live equity update arrives, the seeded
realized loss stands in as the daily-loss estimate (the equity basis
supersedes it once known — equity already includes realized history).

Family-aware defaults (AME-5): enabled slots sharing a seed family
(symbol + timeframe) default to max 1 trade/day PER SLOT; a slot relaxes
its own cap only via a deliberate watched-config change
(``params.max_trades_per_day``, validated int >= 1) — sibling races may
not arbitrage the global budget by default.

Promo-gate telemetry (AME-15): clean-day count, closed-trade count, and
per-day cleanliness are computed from the SAME formula as the daily-loss
cap. "What un-cleans a day" is defined ONCE, here: a day is clean iff the
account equity never touched that day's Maximum Daily Loss floor —
day min-equity strictly above ``daily_loss_floor(day_start_balance)``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from risk.ftmo_params import (
    FTMO_DAILY_DD_LIMIT_PCT,
    FTMO_REFERENCE_ACCOUNT_SIZE,
    FTMO_RISK_PER_TRADE_PCT,
    FTMO_TOTAL_DD_LIMIT_PCT,
)

logger = logging.getLogger("ayumi.ame.risk")

#: Global caps (REQ AME-5; fractions of the initial balance).
DAILY_LOSS_CAP = FTMO_DAILY_DD_LIMIT_PCT       # 0.03
TOTAL_DD_CAP = FTMO_TOTAL_DD_LIMIT_PCT         # 0.10
RISK_PER_TRADE_CAP = FTMO_RISK_PER_TRADE_PCT   # 0.005
MAX_TRADES_PER_DAY = 4                         # all slots combined
MAX_CONCURRENT_POSITIONS = 2                   # broker-derived registry

#: FTMO reference account size (canonical constant; explicit override wins).
DEFAULT_INITIAL_BALANCE = FTMO_REFERENCE_ACCOUNT_SIZE

#: Family-aware per-slot default (AME-5): siblings sharing symbol+TF get 1.
FAMILY_DEFAULT_MAX_TRADES_PER_SLOT = 1

#: Trading-day boundary — mirrors risk.ftmo_guard (Owner ruling 2026-07-17).
_TRADING_TZ = ZoneInfo("America/Toronto")
#: FTMO's documented reporting boundary (00:00 CE(S)T) — recorded for A6.
_FTMO_REPORTING_TZ = ZoneInfo("Europe/Prague")

#: Bounded per-day cleanliness history (promo-gate telemetry).
MAX_TRACKED_DAYS = 90

#: Gate names (check order: kill-switch -> global -> per-strategy -> execute).
GATE_KILL_SWITCH = "kill_switch"
GATE_DAILY_LOSS = "daily_loss"
GATE_TOTAL_DD = "total_drawdown"
GATE_TRADES_PER_DAY = "trades_per_day"
GATE_MAX_CONCURRENT = "max_concurrent"
GATE_RISK_PER_TRADE = "risk_per_trade"
GATE_PER_STRATEGY_TRADES = "per_strategy_trades"
#: Card 455dac59: global concurrent risk-budget gate (owner 2026-11-26).
GATE_RISK_BUDGET = "risk_budget"

#: Float-comparison slack for the budget sum (fractions of equity).
_BUDGET_EPS = 1e-9


def trading_date(now: datetime | None = None) -> str:
    """Current America/Toronto trading date as ``YYYY-MM-DD``.

    Mirrors ``risk.ftmo_guard`` (Owner ruling 2026-07-17: engine and risk
    reset at Toronto midnight). FTMO's own documented boundary is CE(S)T —
    divergence recorded in the module docstring (A6).
    """
    if now is None:
        now = datetime.now(timezone.utc)
    return now.astimezone(_TRADING_TZ).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class RiskDecision:
    """Outcome of one ``RiskAuthority.check`` — gate attribution included."""

    allowed: bool
    gate: str | None  # WHICH gate rejected (None on approval)
    reason: str
    metrics: dict = field(default_factory=dict)


@dataclass(frozen=True)
class OpenPositionRisk:
    """One open broker position, as seen by the risk-budget gate (455dac59).

    ``risk_fraction`` is the fraction of equity lost if the position stops
    out (|entry - SL| position risk / equity). The gate counts a position
    against the budget ONLY while it is AT RISK (Owner ruling 2026-11-26):
    a stop-out would lose money. Once SL reaches/passes entry (tier-1
    profit / ladder L2 +0.5R rung, or any manual/broker SL move) the
    position is risk-free and releases its budget slice — the gate
    re-reads the live provider on every check, so the release is
    same-tick with the SL amendment and with terminal close.
    """

    position_id: str
    symbol: str
    direction: str  # "LONG" | "SHORT"
    entry_price: float
    stop_loss: float
    risk_fraction: float

    @property
    def is_at_risk(self) -> bool:
        """At-risk iff a stop-out loses money (mirrors the 4083ac2d rule).

        LONG  at-risk iff SL <  entry.
        SHORT at-risk iff SL >  entry.
        An unknown direction is conservatively AT RISK (fail-closed).
        """
        direction = (self.direction or "").upper()
        if direction == "LONG":
            return self.stop_loss < self.entry_price
        if direction == "SHORT":
            return self.stop_loss > self.entry_price
        return True


class RiskAuthority:
    """Global-first risk authority enforcing caps across ALL slots.

    Thread-safe: the engine calls ``check`` from slot routing, ``update_
    account_state`` from the health loop, and reconciliation runs on its
    own thread — one RLock governs all state.
    """

    def __init__(
        self,
        *,
        initial_balance: float,
        kill_switch=None,  # ame_kill_switch.KillSwitch
        journal=None,  # ame_journal.JournalBus
        positions_provider: Callable[[], int | None] | None = None,
        deals_provider: Callable[[], Iterable[dict]] | None = None,
        now: datetime | None = None,
        risk_budget_pct: float | None = None,
        open_positions_detail_provider: (
            Callable[[], Iterable[OpenPositionRisk] | None] | None
        ) = None,
    ) -> None:
        if initial_balance is None or initial_balance <= 0:
            raise ValueError(f"initial_balance must be positive, got {initial_balance!r}")
        # Card 455dac59: risk_budget_pct (fraction of equity, e.g. 0.02)
        # replaces the trades/day cap for budget-enabled accounts. None
        # (default) = unlimited = byte-inert current behavior. Fail-loud
        # misconfig: a budget without the detail provider can never be
        # evaluated, so it must never boot.
        if risk_budget_pct is not None:
            if not (0.0 < float(risk_budget_pct) <= 1.0):
                raise ValueError(
                    f"risk_budget_pct must be in (0, 1] as a fraction of equity, "
                    f"got {risk_budget_pct!r}"
                )
            if open_positions_detail_provider is None:
                raise ValueError(
                    "risk_budget_pct requires open_positions_detail_provider "
                    "(fail-loud misconfig: the budget cannot be evaluated "
                    "without per-position entry/SL/risk detail)"
                )
        self._risk_budget_pct = (
            float(risk_budget_pct) if risk_budget_pct is not None else None
        )
        self._detail_provider = open_positions_detail_provider
        self._lock = threading.RLock()
        self._initial = float(initial_balance)
        self._kill = kill_switch
        self._journal = journal
        self._positions_provider = positions_provider
        self._deals_provider = deals_provider
        now = now or datetime.now(timezone.utc)
        self._day = trading_date(now)
        # First day: the balance used for the daily limit is the Initial
        # Simulated Capital (FTMO documented definition).
        self._day_start_balance = float(initial_balance)
        self._midnight_high_water = float(initial_balance)
        self._equity = float(initial_balance)
        self._equity_seen = False
        self._realized_day_loss_seed = 0.0
        self._trades_today = 0
        self._slot_trades: dict[str, int] = {}
        self._slot_caps: dict[str, int | None] = {}
        self._day_min_equity = float(initial_balance)
        self._day_cleanliness: dict[str, bool] = {}
        self._closed_trades = 0

    # ── boot seeding (AME-5 day-caps continuity) ────────────────────────────

    def seed_from_deals(self, deals: Iterable[dict] | None, now: datetime | None = None) -> dict:
        """Seed today's caps usage from broker deal history (AME-5).

        Each deal: ``{"ts": <iso>, "pnl": <float>}`` (label optional). Deals
        inside the CURRENT trading day count toward trades-used and the
        realized-loss seed; all deals count toward the closed-trade promo
        counter. Restart/cutover therefore never resets the daily budget.
        """
        now = now or datetime.now(timezone.utc)
        today = trading_date(now)
        trades_today = 0
        realized_loss = 0.0
        closed = 0
        for deal in deals or ():
            closed += 1
            ts = self._parse_ts(deal.get("ts"))
            pnl = float(deal.get("pnl", 0.0))
            # Today's budget seeds from TODAY's deals only — older realized
            # losses belong to closed trading days, never to the current
            # daily budget (AME-5 day-caps continuity).
            if ts is not None and trading_date(ts) == today:
                trades_today += 1
                if pnl < 0:
                    realized_loss += -pnl
        with self._lock:
            self._trades_today = trades_today
            self._realized_day_loss_seed = realized_loss
            self._closed_trades = closed
        logger.info(
            "[AME Risk] seeded day caps from %d deals: trades_today=%d realized_loss=%.2f",
            closed, trades_today, realized_loss,
        )
        return {
            "deals_seen": closed,
            "trades_today": trades_today,
            "realized_day_loss_seed": realized_loss,
        }

    @staticmethod
    def _parse_ts(value) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            dt = value
        else:
            text = str(value)
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    # ── slot wiring (family-aware defaults, AME-5) ──────────────────────────

    def update_slots(self, configs: Iterable) -> dict:
        """Recompute per-strategy caps from slot configs (family rule).

        Enabled slots sharing (symbol, timeframe) default to
        ``FAMILY_DEFAULT_MAX_TRADES_PER_SLOT`` trade/day EACH; a slot
        relaxes its own cap only via ``params["max_trades_per_day"]``
        (deliberate config change, validated int >= 1 — misconfig fails
        loud, never silently). A slot with no family and no override gets
        no per-strategy gate (the global 4/day cap still binds).
        """
        cfgs = list(configs)
        family_sizes: dict[tuple[str, int], int] = {}
        for cfg in cfgs:
            if not getattr(cfg, "enabled", False):
                continue
            key = (cfg.symbol, int(cfg.timeframe))
            family_sizes[key] = family_sizes.get(key, 0) + 1
        caps: dict[str, int | None] = {}
        for cfg in cfgs:
            override = None
            params = getattr(cfg, "params", None) or {}
            if "max_trades_per_day" in params:
                override = params["max_trades_per_day"]
                if isinstance(override, bool) or not isinstance(override, int) or override < 1:
                    raise ValueError(
                        f"slot {cfg.slot_id}: params.max_trades_per_day must be an "
                        f"int >= 1 (deliberate relaxation), got {override!r}"
                    )
            key = (cfg.symbol, int(cfg.timeframe))
            shared = family_sizes.get(key, 0) > 1
            if override is not None:
                caps[cfg.slot_id] = override
            elif shared and getattr(cfg, "enabled", False):
                caps[cfg.slot_id] = FAMILY_DEFAULT_MAX_TRADES_PER_SLOT
            else:
                caps[cfg.slot_id] = None
        with self._lock:
            self._slot_caps = caps
        logger.info("[AME Risk] per-strategy caps: %s", caps)
        return dict(caps)

    # ── account state (A6 formula inputs) ───────────────────────────────────

    def update_account_state(
        self, *, equity: float, balance: float | None = None,
        now: datetime | None = None,
    ) -> dict:
        """Update equity metrics; roll the day at the trading-day boundary.

        ``equity`` is the FULL equity (balance + floating P&L) — the FTMO
        documented basis (A6). ``balance`` is the closed-trade balance; at a
        day roll it becomes the next day's start balance (balance at the
        boundary per FTMO's definition; equity used as a documented
        approximation when the broker balance feed is not wired yet).
        """
        now = now or datetime.now(timezone.utc)
        with self._lock:
            self._roll_day_if_needed(now, balance)
            self._equity = float(equity)
            self._equity_seen = True
            self._day_min_equity = min(self._day_min_equity, float(equity))
            metrics = self._metrics_locked()
        if self._kill is not None:
            self._kill.evaluate(
                daily_loss_fraction=metrics["daily_loss_pct"],
                total_dd_fraction=metrics["total_dd_pct"],
                now=now,
            )
        return metrics

    def _roll_day_if_needed(self, now: datetime, balance: float | None) -> None:
        today = trading_date(now)
        # Forward-only: the day rolls strictly forward, never sideways or
        # backwards — a stale/odd clock read cannot reset or double-roll a
        # live trading day.
        if today <= self._day:
            return
        # Close out the previous day's cleanliness from the SAME formula
        # (AME-15: one definition of "what un-cleans a day").
        floor = self.daily_loss_floor()
        self._day_cleanliness[self._day] = self._day_min_equity > floor
        if len(self._day_cleanliness) > MAX_TRACKED_DAYS:
            for stale in sorted(self._day_cleanliness)[:-MAX_TRACKED_DAYS]:
                del self._day_cleanliness[stale]
        self._day = today
        start = float(balance) if balance is not None else self._equity
        self._day_start_balance = start
        self._midnight_high_water = max(self._midnight_high_water, start)
        self._trades_today = 0
        self._slot_trades = {}
        self._day_min_equity = start
        logger.info(
            "[AME Risk] trading day rolled to %s: day_start_balance=%.2f "
            "max_loss_floor=%.2f", today, start, self.max_loss_floor(),
        )

    # ── A6 floors (FTMO documented definitions) ─────────────────────────────

    def daily_loss_floor(self, day_start_balance: float | None = None) -> float:
        """Maximum Daily Loss floor: day balance − 3% of initial (A6)."""
        start = float(day_start_balance) if day_start_balance is not None else self._day_start_balance
        return start - DAILY_LOSS_CAP * self._initial

    def max_loss_floor(self) -> float:
        """Maximum Loss floor (1-Step trailing): highest midnight balance
        (or initial, if higher) − 10% of initial (A6)."""
        return max(self._midnight_high_water, self._initial) - TOTAL_DD_CAP * self._initial

    # ── metrics ──────────────────────────────────────────────────────────────

    def _metrics_locked(self) -> dict:
        daily_loss = max(0.0, (self._day_start_balance - self._equity) / self._initial)
        dd_loss = max(0.0, (max(self._midnight_high_water, self._initial) - self._equity) / self._initial)
        if not self._equity_seen:
            # Deals-seeded estimate until the first equity update arrives.
            daily_loss = max(daily_loss, self._realized_day_loss_seed / self._initial)
        return {
            "daily_loss_pct": round(daily_loss, 6),
            "total_dd_pct": round(dd_loss, 6),
            "daily_loss_floor": round(self.daily_loss_floor(), 2),
            "max_loss_floor": round(self.max_loss_floor(), 2),
            "equity": round(self._equity, 2),
            "day_start_balance": round(self._day_start_balance, 2),
            "basis": "equity" if self._equity_seen else "seeded-deals",
        }

    def metrics(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        with self._lock:
            self._roll_day_if_needed(now, None)
            return self._metrics_locked()

    # ── the check (order: kill-switch -> global -> per-strategy -> execute) ──

    def check(
        self, *, strategy_id: str, symbol: str, tf: int, risk_fraction: float,
        now: datetime | None = None,
    ) -> RiskDecision:
        """Gate one order request; every rejection names its gate (AME-5).

        Every check journals a decision row and every rejection additionally
        journals a rejection row with the gate name (AME-7 attribution).
        Global/per-strategy rejections feed the posture-A consecutive
        latch; a fully-approved check resets that streak.
        """
        now = now or datetime.now(timezone.utc)
        if not strategy_id or not symbol or not tf or tf <= 0:
            raise ValueError(
                f"risk check requires attribution: strategy_id={strategy_id!r} "
                f"symbol={symbol!r} tf={tf!r}"
            )
        with self._lock:
            self._roll_day_if_needed(now, None)
            metrics = self._metrics_locked()

            # 1. kill switch (posture A: latched => no new entries)
            if self._kill is not None and self._kill.latched:
                return self._reject(
                    strategy_id, symbol, tf, GATE_KILL_SWITCH,
                    f"kill switch latched: {self._kill.status().get('reason', 'latched')}",
                    metrics, now, counts_as_rejection=False,
                )
            # 2. global caps — ALL slots combined
            if metrics["daily_loss_pct"] >= DAILY_LOSS_CAP:
                return self._reject(
                    strategy_id, symbol, tf, GATE_DAILY_LOSS,
                    f"daily loss {metrics['daily_loss_pct']:.4f} >= cap {DAILY_LOSS_CAP}",
                    metrics, now,
                )
            if metrics["total_dd_pct"] >= TOTAL_DD_CAP:
                return self._reject(
                    strategy_id, symbol, tf, GATE_TOTAL_DD,
                    f"total drawdown {metrics['total_dd_pct']:.4f} >= cap {TOTAL_DD_CAP}",
                    metrics, now,
                )
            if self._risk_budget_pct is not None:
                # Card 455dac59 (owner 2026-11-26): for risk-budget-enabled
                # accounts the trades/day cap is RETIRED as the mechanism
                # (supersedes the 4-vs-10 divergence, S6) — the global
                # concurrent budget below is the admission constraint.
                pass
            elif self._trades_today >= MAX_TRADES_PER_DAY:
                return self._reject(
                    strategy_id, symbol, tf, GATE_TRADES_PER_DAY,
                    f"trades today {self._trades_today} >= cap {MAX_TRADES_PER_DAY} "
                    "(ALL slots combined)",
                    metrics, now,
                )
            open_positions = self._open_positions()
            if open_positions >= MAX_CONCURRENT_POSITIONS:
                return self._reject(
                    strategy_id, symbol, tf, GATE_MAX_CONCURRENT,
                    f"open broker positions {open_positions} >= cap "
                    f"{MAX_CONCURRENT_POSITIONS} (broker-derived registry, AME-5)",
                    metrics, now,
                )
            # Card 455dac59: GLOBAL concurrent risk budget (all symbols on
            # the account combined). At-risk positions consume budget while
            # SL is beyond entry; close OR SL→entry releases immediately
            # (provider re-read is same-tick). Provider fault fails CLOSED.
            if self._risk_budget_pct is not None:
                used = self._at_risk_budget_used()
                if used is None:
                    return self._reject(
                        strategy_id, symbol, tf, GATE_RISK_BUDGET,
                        "risk-budget detail provider failed — fail-closed "
                        "(budget cannot be verified)",
                        metrics, now,
                    )
                if used + risk_fraction > self._risk_budget_pct + _BUDGET_EPS:
                    return self._reject(
                        strategy_id, symbol, tf, GATE_RISK_BUDGET,
                        f"{symbol}: at-risk {used:.4f} + new {risk_fraction:.4f} > "
                        f"budget {self._risk_budget_pct:.4f} of equity "
                        "(global concurrent risk budget, card 455dac59)",
                        metrics, now,
                    )
            if risk_fraction > RISK_PER_TRADE_CAP:
                return self._reject(
                    strategy_id, symbol, tf, GATE_RISK_PER_TRADE,
                    f"risk per trade {risk_fraction:.4f} > cap {RISK_PER_TRADE_CAP}",
                    metrics, now,
                )
            # 3. per-strategy caps (family-aware defaults)
            slot_cap = self._slot_caps.get(strategy_id)
            if slot_cap is not None and self._slot_trades.get(strategy_id, 0) >= slot_cap:
                return self._reject(
                    strategy_id, symbol, tf, GATE_PER_STRATEGY_TRADES,
                    f"slot trades today {self._slot_trades.get(strategy_id, 0)} >= "
                    f"per-strategy cap {slot_cap} (family-aware default, AME-5)",
                    metrics, now,
                )
            # 4. execute — fully approved: consecutive-rejection streak ends.
            if self._kill is not None:
                self._kill.reset_rejections(now=now)
            decision = RiskDecision(
                allowed=True, gate=None,
                reason="all gates passed", metrics=metrics,
            )
            self._journal_decision(decision, strategy_id, symbol, tf, now)
            return decision

    def _reject(
        self, strategy_id: str, symbol: str, tf: int, gate: str, reason: str,
        metrics: dict, now: datetime, *, counts_as_rejection: bool = True,
    ) -> RiskDecision:
        decision = RiskDecision(allowed=False, gate=gate, reason=reason, metrics=metrics)
        self._journal_decision(decision, strategy_id, symbol, tf, now)
        if self._journal is not None:
            self._journal.journal_rejection(
                strategy_id=strategy_id, symbol=symbol, tf=tf,
                reason=reason, gate=gate,
                detail={"metrics": metrics},
            )
        if counts_as_rejection and self._kill is not None:
            self._kill.note_rejection(now=now)
        logger.warning(
            "[AME Risk] REJECT gate=%s slot=%s %s:%s — %s",
            gate, strategy_id, symbol, tf, reason,
        )
        return decision

    def _journal_decision(
        self, decision: RiskDecision, strategy_id: str, symbol: str,
        tf: int, now: datetime,
    ) -> None:
        if self._journal is None:
            return
        self._journal.journal_decision(
            strategy_id=strategy_id, symbol=symbol, tf=tf,
            reason=decision.reason,
            decision="allow" if decision.allowed else "reject",
            gate=decision.gate,
            detail={"metrics": decision.metrics},
        )

    # ── risk-budget accounting (card 455dac59) ──────────────────────

    def _at_risk_budget_used(self) -> float | None:
        """Sum of at-risk risk fractions across ALL open positions.

        Provider faults return ``None`` — the caller fails CLOSED. A
        ``None`` provider result follows the AME-5 convention (treated as
        no open-position detail, i.e. 0.0).
        """
        try:
            positions = self._detail_provider()
        except Exception as exc:  # noqa: BLE001 — provider faults fail CLOSED
            logger.error(
                "[AME Risk] risk-budget detail provider failed (%s) — fail-closed", exc
            )
            return None
        if positions is None:
            return 0.0
        return float(
            sum(p.risk_fraction for p in positions if p.is_at_risk)
        )

    def _open_positions(self) -> int:
        """Broker-derived open-position count (AME-5 registry).

        A provider fault fails CLOSED (treated as at-cap) — never open.
        """
        if self._positions_provider is None:
            return 0
        try:
            count = self._positions_provider()
        except Exception as exc:  # noqa: BLE001 — provider faults fail CLOSED
            logger.error("[AME Risk] positions provider failed (%s) — treating as at-cap", exc)
            return MAX_CONCURRENT_POSITIONS
        if count is None:
            return 0
        return int(count)

    # ── fill bookkeeping ─────────────────────────────────────────────────────

    def record_trade(self, *, strategy_id: str, now: datetime | None = None) -> None:
        """Count one filled trade against the global + per-strategy caps."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            self._roll_day_if_needed(now, None)
            self._trades_today += 1
            self._slot_trades[strategy_id] = self._slot_trades.get(strategy_id, 0) + 1

    # ── status surfaces ──────────────────────────────────────────────────────

    def promo_counters(self, now: datetime | None = None) -> dict:
        """AME-15 promo-gate telemetry (clean days, closed trades, cleanliness).

        Cleanliness uses the SAME formula as the daily-loss cap: a day is
        clean iff its minimum equity stayed strictly above that day's
        Maximum Daily Loss floor.
        """
        now = now or datetime.now(timezone.utc)
        with self._lock:
            self._roll_day_if_needed(now, None)
            day_clean = self._day_min_equity > self.daily_loss_floor() if self._equity_seen else None
            cleanliness = dict(self._day_cleanliness)
            cleanliness[self._day] = day_clean if day_clean is not None else True
            return {
                "clean_day_count": sum(1 for v in cleanliness.values() if v),
                "closed_trade_count": self._closed_trades,
                "day_cleanliness": cleanliness,
                "clean_rule": (
                    "day min-equity strictly above daily_loss_floor "
                    "(same formula as the daily-loss cap, A6)"
                ),
            }

    def caps_usage(self, now: datetime | None = None) -> dict:
        """Status-snapshot section: caps usage + promo telemetry (AME-5/15)."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            self._roll_day_if_needed(now, None)
            metrics = self._metrics_locked()
            return {
                "initial_balance": round(self._initial, 2),
                "trading_day": self._day,
                "day_boundary": "America/Toronto midnight (risk.ftmo_guard convention)",
                "ftmo_reporting_boundary": "00:00 CE(S)T (documented; divergence recorded, A6)",
                "trades_used_today": self._trades_today,
                "trades_cap": MAX_TRADES_PER_DAY,
                "concurrent_cap": MAX_CONCURRENT_POSITIONS,
                "risk_per_trade_cap": RISK_PER_TRADE_CAP,
                "risk_budget_pct": self._risk_budget_pct,
                "risk_budget_used": (
                    self._at_risk_budget_used()
                    if self._risk_budget_pct is not None else None
                ),
                "per_strategy_caps": dict(self._slot_caps),
                "slot_trades_today": dict(self._slot_trades),
                "metrics": metrics,
                "promo": self.promo_counters(now=now),
            }
