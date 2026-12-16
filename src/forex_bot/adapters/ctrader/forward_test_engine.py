"""Forward Test Engine — wires cTrader live market data into the PaperTrader.

Bridges ``LiveMarketDataFeed`` (tick streaming) with ``PaperTrader`` (signal
processing / risk / P&L tracking) and ``cTraderLiveAdapter`` (strategy
evaluation) so the forward test runs on real market data end-to-end.

Usage::

    engine = ForwardTestEngine(config, strategies=[my_strategy])
    engine.start()
    ...
    engine.stop()
"""

import json
import logging
import os
import signal as sig_module
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .market_data_feed import LiveMarketDataFeed

from backtest.engine import Bar, MarketState
from backtest.strategies import ISignalStrategy
from backtest.types import SessionType, determine_session

# Confidence engine for live-fire gating
from confidence.engine import ConfidenceEngine
from confidence.gates import GateConfig
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOAOrderType,
    ProtoOATradeSide,
)

# Phase 1b: BehavioralPolicy — streak + drawdown cooldown size multiplier
# applied to live signals after KillCriteria and before _execute_signal_live.
from ctrader_broker.errors import WrongSideSLRefused
from policy.behavioral import BehavioralPolicy

# Phase 1c: KillCriteriaChecker — global+per-strategy criterion evaluator
# wired into the live-fire gate after the ConfidenceEngine pass.
from policy.kill_criteria import KillCriteriaChecker

# Import the canonical trading-date helper from risk.ftmo_guard.
# The daily reset boundary is 00:00 Europe/Prague (owner ruling 2026-12-06).
from risk.ftmo_guard import _trading_date

# Phase 0 forward-test diagnostics — see signal_engine/signal_stats.py
from signal_engine.signal_stats import SignalRecord, SignalStatsRecorder

# Lazy-import to avoid an import cycle at module load: api_client imports from
# open_api_spot_feed which itself has no circular dep, but keeping the import
# local lets tests patch the module path before the class is resolved.
from .api_client import cTraderAPIClient  # noqa: E402
from .connection_state import ConnectionState
from .credential_store import CredentialStore
from .kill_switch import DEFAULT_STATE_DIR, KillSwitchManager
from .market_data_feed import Tick
from .models import (
    CTraderTradeSignal,
    OrderStatus,
    TradeDirection,
    cTraderCredentials,
    get_symbol_info,
    resolve_symbol_pip_value_per_lot,
)
from .open_api_spot_feed import OpenApiSpotFeed
from .order_manager import PositionSizeConfig
from .paper_trader import PaperTrader
from .ladder import (
    CLOSE_TERMINAL,
    L1_OWNER_CONFIG,
    L2_DEFAULT_CONFIG,
    LadderConfig,
    LadderController,
    LadderRung,
    price_at_r,
    ReachGateShadow,
)
from .position_monitor import PositionMonitor
from .risk_guard import FTMOConfig
from .signal_adapter import cTraderLiveAdapter
from .token_lifecycle import TokenLifecycle
from .trade_logger import TradeLogger

logger = logging.getLogger("ayumi.forward_test")
PERIODIC_HEALTH_DIAGNOSTIC_INTERVAL_SEC = 60.0

_DEFAULT_RECONNECT_DELAY_SEC = 5.0
_DEFAULT_MAX_RECONNECT_DELAY_SEC = 120.0
_DEFAULT_STALE_TICK_THRESHOLD_SEC = 300.0
_DEFAULT_MAX_RECONNECT_ATTEMPTS = 20
# Card f37e7b74: sustained-tick gate for reconnect-success classification.
# cTrader sends exactly ONE snapshot spot event per ProtoOASubscribeSpotsReq,
# so a naive "any tick" reset condition lets a subscribed-but-silent broker
# farm one tick → counter reset → health-check fires → reconnect (flap loop).
# Gate: counter resets only after this many ticks arrive within
# _DEFAULT_SUSTAINED_TICKS_WINDOW_SEC seconds of a successful reconnect.
_DEFAULT_SUSTAINED_TICKS_REQUIRED = 3  # 7d3b535d iter2: 5 -> 3 (faster recovery from snapshot-only state)
_DEFAULT_SUSTAINED_TICKS_WINDOW_SEC = 60.0  # 7d3b535d iter2: 120 -> 60s (gate before 24m secondary flap)
# Proactive session rotation: cTrader Open API closes authenticated sessions on
# a server-side ~24h rolling window measured from auth time. Waiting for the
# server-side cap to land produces a chaotic reconnect storm (card 7d3b535d;
# 4 restart deaths observed Sep 8-10 at the 21:21 UTC + 21:45 UTC daily
# double-flap). Rotating proactively 30 min before the cap gives a clean,
# predictable exit so systemd's auto-restart is the only churn — no flap.
_DEFAULT_PROACTIVE_ROTATION_SEC = 23 * 3600 + 30 * 60  # 23h30m — well under the 24h server cap.
# PROJECT_ROOT mirrors .env resolution at line ~1000: Path(__file__).resolve().parents[4]
#   parents[0] = ctrader/  parents[1] = adapters/  parents[2] = forex_bot/
#   parents[3] = src/      parents[4] = <repo root>
_PROJECT_ROOT = Path(__file__).resolve().parents[4]

# Phase 7: live-mode validation gate.  Operator (Ava) creates this flag after
# remediation is validated; the launcher refuses live mode if it is absent.
# Absolute paths ensure auto-recreate works from any CWD (fixes PermissionError
# when the service is launched from a non-project working directory).
_REMEDIATION_VALIDATED_FLAG = str(_PROJECT_ROOT / "data" / "ayumi" / "remediation_validated.flag")
# Fallback: the audit doc is the source of truth. If the flag file is missing
# (e.g. deleted by git clean, systemd cleanup, or process restart) but the
# audit doc exists, the flag is auto-recreated with a warning instead of
# crashing. This makes the forward test survivable across unplanned restarts.
_REMEDIATION_AUDIT_DOC = str(_PROJECT_ROOT / "docs" / "audits" / "ayumi-live-remediation-session-audit-2026-06-30.md")


# Heartbeat writer defaults
_HEARTBEAT_FILE = "data/heartbeat_trading.json"
_HEARTBEAT_INTERVAL_SEC = 5.0  # piggybacks on health monitor loop

# Error rate monitor defaults
_ERROR_RATE_WINDOW_SEC = 60.0
_ERROR_RATE_THRESHOLD_PCT = 0.50  # >50% error rate in 60s window → freeze


def _hard_exit(code: int) -> None:
    """Patchable process-exit seam (card af0b0301 / AC3).

    Tests patch ``forward_test_engine._hard_exit`` so signal-handler
    regression tests never invoke a real ``os._exit``.
    """
    os._exit(code)


def _safe_attr(obj: object, attr: str, default):
    """Read ``obj.attr`` and fall back to ``default`` for unset / mock attrs.

    Card 0d64bec9: the heartbeat write must succeed on bare / partial
    engine instances (where ``ForwardTestEngine.__new__`` skips
    ``__init__``) and on MagicMock fixtures used by
    ``TestHeartbeatAtomicWrite``. Both cases raise ``TypeError`` on
    ``json.dumps`` because the values are either missing or are
    auto-created ``MagicMock`` instances that are not JSON-serializable.

    A plain ``getattr(obj, attr, default)`` is NOT sufficient because
    ``MagicMock`` auto-creates attributes on access — it never raises
    ``AttributeError`` so the default is never returned. We detect
    ``MagicMock`` (via the private ``_mock_name`` marker that all
    MagicMock instances carry, and via ``unittest.mock.Mock`` isinstance
    for the broader family) and fall back to the default.

    In production, ``_health`` is a real ``ForwardTestHealth`` dataclass
    instance whose attributes are concrete values, so this helper is a
    no-op pass-through. The defensive check exists purely so the
    heartbeat write never fails because of a missing or mock-typed field
    — which the watchdog would otherwise misread as a stale/missing file
    and fire a false ``heartbeat_stale`` kill.
    """
    try:
        from unittest.mock import Mock
    except ImportError:
        Mock = None  # type: ignore[assignment]
    try:
        val = getattr(obj, attr, default)
    except Exception:
        return default
    if Mock is not None and isinstance(val, Mock):
        return default
    # MagicMock exposes ``_mock_name`` on every instance; use it as a
    # belt-and-suspenders signal even if Mock import failed.
    if hasattr(val, "_mock_name") and hasattr(val, "_mock_methods"):
        return default
    return val

# Single source of truth for market-close detection lives in .market_hours.
from .market_hours import is_forex_market_closed


class _OwnedRLock:
    """Card a41fe19f rework R2/F2: engine-owned RLock WITH a public
    ownership query.

    A standard ``threading.RLock`` exposes no ownership query, so
    ``acquire(False)`` cannot tell "owned by me" from "unlocked" — the
    ownership detection Rin rejected. This wrapper composes a real RLock
    (identical blocking/re-entrancy semantics for every existing user:
    all engine uses are ``with self._lock:``; a scoped search found NO
    ``threading.Condition`` built on it) and records the owning thread id
    when the recursion depth goes 0 → 1, clearing it on the outermost
    release. ONE public query: ``is_owned_by_current_thread()``.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owner: Optional[int] = None
        self._depth = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        got = self._lock.acquire(blocking, timeout)
        if got:
            if self._depth == 0:
                self._owner = threading.get_ident()
            self._depth += 1
        return got

    def release(self) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
        self._lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    def is_owned_by_current_thread(self) -> bool:
        return self._owner == threading.get_ident()


@dataclass
class ForwardTestConfig:
    symbol: str = "GBPUSD"
    symbols: list[str] = None  # multi-symbol support; if None, defaults to [symbol]
    starting_balance: float = 100_000.0
    min_confidence: float = 0.50
    max_bars_per_symbol: int = 500
    min_bars_for_evaluation: int = 50
    quote_host: str = "live-uk-eqx-01.p.c-trader.com"
    quote_port: int = 5211
    use_ssl: bool = True
    quote_sender_sub_id: str = "QUOTE"
    quote_target_sub_id: Optional[str] = None
    log_dir: str = "logs/trades"
    stats_interval_sec: float = 60.0
    live_mode: bool = False
    execution_mode: str = "paper"  # "paper" | "live" — must be explicit
    live_fire_min_confidence: float = 0.55  # Lowered per Phase 4 — allow more signals through (was 0.65)
    trade_host: Optional[str] = None
    trade_port: Optional[int] = None
    evaluation_interval_sec: float = 1.0
    bar_period_minutes: int = 60
    # BQ-1335: Lowered from 900.0 to 60.0 so a stuck connection (no ticks) triggers reconnect
    # within 1 minute instead of 15 minutes. False reconnects during quiet markets are
    # acceptable trade-off — better than letting a connection stay dead for 15+ minutes.
    stale_tick_threshold_sec: float = 60.0
    reconnect_delay_sec: float = _DEFAULT_RECONNECT_DELAY_SEC
    max_reconnect_delay_sec: float = _DEFAULT_MAX_RECONNECT_DELAY_SEC
    max_reconnect_attempts: int = _DEFAULT_MAX_RECONNECT_ATTEMPTS
    # Card f37e7b74: sustained-tick gate thresholds. The reconnect counter
    # only resets once sustained_ticks_required ticks have arrived within
    # sustained_ticks_window_sec seconds of the last successful reconnect.
    # The single snapshot spot event from ProtoOASubscribeSpotsReq is
    # explicitly NOT enough — that is what allowed the reconnect-flap loop.
    sustained_ticks_required: int = _DEFAULT_SUSTAINED_TICKS_REQUIRED
    sustained_ticks_window_sec: float = _DEFAULT_SUSTAINED_TICKS_WINDOW_SEC
    # Card 7d3b535d (rework of f37e7b74 INSUFFICIENT verdict): proactive
    # 24h session rotation. The cTrader Open API closes server-side
    # sessions on a 24h rolling window; rotating 30 min before the cap
    # is the primary mitigation against the 21:21 UTC daily primary flap.
    proactive_rotation_sec: float = _DEFAULT_PROACTIVE_ROTATION_SEC
    health_monitor_interval_sec: float = 5.0  # Runs every 5s for heartbeat + error monitoring
    clear_stuck_positions_on_start: bool = False
    reset_on_start: bool = False
    # Card 06e90a1a: SL/TP amend on LATE fills. Default OFF — 568cdccf AC4
    # froze late-path attach behavior (order-level SL/TP already protects
    # those positions); the propagated positionId is used for mapping /
    # close-path / sizer release and live emission only. Flipping this to
    # True enables the amend branch — an explicit orchestrator decision,
    # pinned by tests/unit/execution/test_late_fill_id_propagation.py.
    late_fill_attach_sl_tp: bool = False
    # Card 05b0d356: 'late fill' classification is gated on MEASURED
    # latency (fill application minus dispatch), not on the tracker's
    # timeout event. A callback-resolved fill inside this window is
    # ON-TIME (the synchronous classifier cannot observe it because
    # BrokerSpotFeed.new_order is non-blocking — classification precedes
    # the verdict by construction). Default mirrors the broker feed's
    # 30s order timeout window; genuine late fills (latency over the
    # threshold) keep the late label and the latency is recorded.
    late_fill_threshold_s: float = 30.0
    strategy_timeframes: dict[str, int] = (
        None  # strategy_name -> period_minutes; empty/None = all use bar_period_minutes
    )
    use_openapi_feed: bool = False  # True = Open API spot feed, False = FIX feed
    openapi_host: str = "demo.ctraderapi.com"
    openapi_port: int = 5035
    preload_bar_count: int = 200  # bars fetched per symbol/timeframe on startup
    # ── CB3 broker-feed glue (card b9f08e6f) ─────────────────────────────
    # True = engine rides the connection-broker IPC (RULE #1): ticks AND
    # orders flow through BrokerSpotFeed/BrokerFeedClient on THE single
    # owned cTrader session. No OpenApiSpotFeed, no direct _api_client,
    # no credential custody in this process (broker owns both).
    broker_feed: bool = False
    broker_socket: str | None = None  # default: ctrader_broker.default_socket_path()
    # Card 0b27abc1 r3: per-symbol lot sizes (units per 1.0 lot; e.g.
    # XAUUSD=100, EURUSD=100_000) forwarded to BrokerSpotFeed so the
    # engine's lots→wire-volume math matches the broker's
    # ProtoOASymbolsListRes lotSize (wire = lots × lotSize).
    symbol_lot_sizes: dict[str, int] | None = None
    # ── Scaled-exit ladder (card 7ca2d6d2, design ecf8b949) ─────────────
    # None = disabled (F1-family baseline, fully inert — paired-cell
    # baseline arm). "L2" selects LadderConfig L2_DEFAULT_CONFIG (50% off
    # @+0.5R → SL entry; 25% @+1R → SL +0.5R; tail @3R). Broker slice/amend
    # executors wire at certification time; without them the controller
    # classifies + logs only (no live behavior change, AC3).
    ladder_variant: Optional[str] = None
    # ── Kill switch enforcement (card d3bf8456, owner ruling 2026-12-03) ─
    # Per-roster kill switch arming. Default False preserves today's
    # behavior EXACTLY (all activations suppressed — Owner directive
    # Jun 27 class default). Only rosters that set ``kill_switch_enforce:
    # true`` arm FTMO trip enforcement (slot B; slot A stays disabled).
    kill_switch_enforce: bool = False
    # REQUIRED (fail-loud in run_wave5_paper_demo) when
    # ``kill_switch_enforce`` is true: an ABSOLUTE per-roster state dir so
    # two rosters can never share global.state and cross-kill (Ava council
    # 2026-12-03 22:42Z; DEFAULT_STATE_DIR is relative today). None keeps
    # the legacy default dir for non-enforcing rosters.
    kill_switch_state_dir: Optional[str] = None
    # Card 42c968e7 arm (owner ruling 2026-12-01 14:10Z): optional per-cell
    # rung override from the roster yaml. ``ladder_rungs`` is a list of
    # {trigger_r, close_pct, sl_r} dicts replacing the selected variant's
    # rungs (LadderConfig invariants re-validated fail-loud);
    # ── Stale-order hourly check (card a41fe19f, child 2/3) ──────────────
    # Default OFF preserves today's behavior exactly: no thread, no
    # registry read, no log line, no jsonl row, no cancel. When enabled,
    # ``stale_order_check_mode`` must be exactly "dry" or "enforce"
    # (validated fail-loud below); when disabled the mode is not checked.
    stale_order_check_enabled: bool = False
    stale_order_check_mode: str = "dry"
    # Card a41fe19f rework R2/F2: bounded wait for the ONE shared
    # engine-owned evaluate worker (seconds). Default 30.0 s — the slowest
    # roster strategy is the HTF family at about 328 closed bars, whose
    # evaluate is pure-python indicator arithmetic measured in
    # milliseconds; 30 s is ~2 orders of magnitude of headroom while
    # bounding how long a hung evaluator delays ONE record (never the
    # engine lock — the worker never touches it). On timeout the record is
    # an irrevocable keep (`evaluate_timeout`).
    stale_order_evaluate_timeout: float = 30.0
    # Roster family map: label -> family string, built for EVERY roster
    # entry in run_wave5_paper_demo (same key shape as
    # strategy_timeframes). Consumed by the stale-order check to resolve
    # each record's family minimum; validated against registered strategy
    # names in ForwardTestEngine.__init__.
    strategy_families: Optional[dict] = None
    # ``ladder_far_tp_r`` overrides the tail TP level. Both require
    # ladder_variant to be set; ignored otherwise.
    ladder_rungs: Optional[list] = None
    ladder_far_tp_r: Optional[float] = None
    # Card 42c968e7 phase 2d KILL SWITCH (safety-d): False reverts the
    # ladder to classifying-only (no slice closes, no SL amends) with a
    # config change only — no code change, no redeploy of code.
    ladder_executors_enabled: bool = True
    ladder_state_path: Optional[str] = None  # restart-idempotency snapshot
    # ── Per-account routing (card 3ebc5f12) ──────────────────────────────
    # Broker account this roster trades on: a slot alias token
    # (``ACCT_SLOT_*``) or a numeric account id. ``None`` keeps the
    # legacy wire shape (broker default = primary account). Resolution
    # order: this field, then env ``AYUMI_ROSTER_ACCOUNT`` (set by the
    # per-account systemd unit). Slot aliases resolve via
    # ``forex_bot.slot_accounts.resolve_account`` (fail-closed on a
    # missing gitignored local config). A resolved id is ENFORCED by the
    # feed's fail-closed binding guard (BrokerSpotFeed._verify_account_binding)
    # before any subscribe/order — never a silent primary fallback.
    account: Optional[str] = None

    def __post_init__(self):
        # Consistency check: live_mode=True implies execution_mode="live"
        if self.live_mode and self.execution_mode != "live":
            self.execution_mode = "live"
        if self.strategy_timeframes is None:
            self.strategy_timeframes = {}
        if self.symbols is None:
            self.symbols = [self.symbol]
        # Card a41fe19f: fail-loud on an enabled stale-order check with a
        # mode that is not exactly "dry" or "enforce". Disabled → not
        # validated (the mode is inert).
        if self.stale_order_check_enabled and self.stale_order_check_mode not in (
            "dry",
            "enforce",
        ):
            raise ValueError(
                f"stale_order_check_enabled=true requires mode 'dry' or 'enforce', "
                f"got {self.stale_order_check_mode!r}"
            )
        if self.strategy_families is None:
            self.strategy_families = {}


@dataclass
class ForwardTestHealth:
    connected: bool = False
    last_tick_at: Optional[datetime] = None
    ticks_received: int = 0
    ticks_per_second: float = 0.0
    signals_generated: int = 0
    signals_traded: int = 0
    signals_rejected: int = 0
    uptime_sec: float = 0.0
    evaluation_errors: int = 0
    reconnection_attempts: int = 0
    reconnection_successes: int = 0
    # Last reconnect failure reason (set by the health monitor before
    # _attempt_reconnect so diagnostic logs can surface why we're
    # retrying). Added for card ecbecd01 reconnect instrumentation.
    last_error: Optional[str] = None
    bars_built: int = 0
    # Card 0b27abc1: warmup visibility. ``strategy_evals_total`` sums the
    # per-strategy eval counters the [S1 Health] printer uses;
    # ``strategies_in_warmup`` counts strategies still below
    # ``min_bars_for_evaluation`` (primary-symbol bars at their tf).
    strategy_evals_total: int = 0
    strategies_in_warmup: int = 0
    consecutive_risk_rejections: int = 0
    # T1/T2/T7 — counters distinguishing sent / pending / filled / failed live
    # orders. ``signals_traded`` is retained as a backwards-compatible alias
    # for the FILLED count.
    signals_sent: int = 0
    signals_failed_live: int = 0
    signals_pending: int = 0
    signals_cancelled: int = 0
    # Card ce6de98d (B): indeterminate timeout counter. Incremented when
    # the spot feed's event.wait expires (event.wait returned False) but
    # the order may still arrive via late_fill_registry. Distinct from
    # signals_sent (genuine SENT awaiting ack) and signals_failed_live
    # (terminal REJECTED). Operators see this as a diagnostic for
    # "broker has not yet acknowledged" — late-fill callbacks downgrade
    # indeterminate to FILLED if the order eventually confirms.
    signals_indeterminate: int = 0
    # Card bd99ac11: set when the startup preflight positions read failed
    # after retries — sizer seed / ladder reconcile / rehydrate were
    # SKIPPED and live positions are UNTRACKED. None on a clean read.
    preflight_skipped: Optional[str] = None
    # Card 51f6e373 (D4): post-fill server-truth SL verification. Incremented
    # ONLY on verified-missing server SL (positive evidence — broker-down
    # paths log loudly but never fabricate a failure). Persistent (not in
    # the daily-reset family): a naked-position confirmation must stay
    # visible until a human resolves it.
    post_fill_sl_verify_missing: int = 0
    signals_accepted: int = 0  # blend runner accepted the signal (T2)
    # Card 0d7d7557 (iter2): NOT_CONNECTED attempts (broker unreachability,
    # pre- or post-contact). Distinct from signals_failed_live (broker
    # rejection: REJECTED / CANCELLED outcomes), so the B5 warning can
    # tell operators "broker unreachable" vs "broker rejected" instead
    # of conflating both into the rejected bucket. Counted in the daily
    # reset family — operators want to see per-trading-day unreachability
    # churn, and reset_daily_counters zeroes it alongside signals_sent
    # and signals_failed_live.
    signals_unreachable: int = 0
    # Card 0d7d7557: regime-gate rejection counter. Bumped by the
    # eval loop in scripts/launch_blend_forward_test.py when the
    # regime-gate check rejects a strategy emit (choppy / trending
    # mismatch). IS a daily-reset counter — it is read-path
    # observability for the B5 health line and reset_daily_counters
    # zeroes it alongside the rest of the daily family, so operators
    # can see per-trading-day gate churn. (Card 0d7d7557 iter2 L4: the
    # original comment incorrectly said "NOT a daily-reset counter";
    # this field IS in the daily-reset family.)
    signals_filtered_by_regime_gate: int = 0
    symbol_resolution_failures: int = 0  # total failed symbol resolutions (Task 2)
    # Phase 1d wiring — diagnostics for KillCriteria + BehavioralPolicy gates.
    # ``signals_killed_by_criteria`` counts signals blocked by any
    # ``KillCriterion.triggered=True`` rule (spread / macro / per-strategy).
    # ``behavioral_adjustments`` counts signals whose size was reduced below
    # 1.0× by ``BehavioralPolicy.evaluate`` (streak or DD cooldown).
    # ``last_kill_reasons`` and ``last_behavioral_multiplier`` snapshot the
    # most recent gate decision for live-dashboard / log scrapers.
    signals_killed_by_criteria: int = 0
    behavioral_adjustments: int = 0
    last_kill_reasons: list = field(default_factory=list)
    last_behavioral_multiplier: float = 1.0
    # Health-observability fields (cards 45aad19f / 2bb667ce / a8a757c4).
    # ``live_fills`` counts every confirmed fill (synchronous or late-callback),
    # replacing the ad-hoc ``_live_fill_count`` attribute.  ``seeded_positions``
    # counts carry-over positions discovered at startup via broker reconcile.
    # ``last_rejection_errorcode`` and ``rejection_breakdown`` surface the
    # broker's errorCode so operators don't have to grep 30K+ log lines.
    live_fills: int = 0
    seeded_positions: int = 0
    last_rejection_errorcode: str = ""
    rejection_breakdown: dict[str, int] = field(default_factory=dict)
    # Last trading-day observed for daily counter reset. Reset to None on
    # process restart; the B5 health loop resets the daily counters when
    # this lags the current trading day (midnight Europe/Prague boundary —
    # risk.trading_day).
    _last_health_trading_day: Optional[date] = field(default=None, repr=False, compare=False)

    def reset_daily_counters(self) -> None:
        """Reset per-trading-day counters to zero.

        Mirrors the canonical trading-day boundary (midnight
        Europe/Prague — risk.trading_day). Counters touched (in order of declaration):
        signals_sent, signals_failed_live, signals_pending,
        signals_cancelled, signals_accepted, signals_unreachable,
        signals_filtered_by_regime_gate, signals_rejected,
        signals_traded.

        NOTE: signals_generated is intentionally NOT reset — it is a
        lifetime diagnostic of strategy productivity across the session,
        not a daily guardrail metric. See BQ-1175 follow-up discussion.

        Card 0d7d7557 iter2 L4: docstring previously omitted
        ``signals_filtered_by_regime_gate`` (the comment on the field
        even incorrectly said it was NOT a daily-reset counter). Both
        ``signals_filtered_by_regime_gate`` (regime-gate churn) and
        ``signals_unreachable`` (broker unreachability churn) are reset
        here so operators see per-trading-day gate/unreachability
        counters in the B5 health line, not session-lifetime totals.
        """
        self.signals_sent = 0
        self.signals_failed_live = 0
        self.signals_pending = 0
        self.signals_cancelled = 0
        self.signals_accepted = 0
        self.signals_unreachable = 0
        self.signals_filtered_by_regime_gate = 0
        self.signals_rejected = 0
        self.signals_traded = 0
        # Card ce6de98d (B): reset the new indeterminate counter alongside
        # the other daily counters so operators see per-trading-day
        # indeterminate churn in the B5 health line (rather than
        # session-lifetime totals that conflate today's broker stalls
        # with last week's).
        self.signals_indeterminate = 0


class LiveExecutionStatus(Enum):
    """Terminal state of a live order placement attempt.

    Used by ``_execute_signal_live`` to disambiguate the failure modes of
    ``OpenApiSpotFeed.new_order``. The status is what the caller should
    use to decide whether to count the attempt as a fill, a sent-but-pending
    acknowledgement, or a definitive failure.

    Values:
        FILLED        — cTrader confirmed the execution event and the order
                        is filled. Caller should increment the live-fills
                        counter and release the correlation gate.
        SENT          — the order was sent to cTrader but no execution event
                        has arrived yet. The engine should NOT count this as
                        a fill. Late events are delivered via the spot feed's
                        ``on_order_filled`` / ``on_order_rejected`` /
                        ``on_order_cancelled`` callbacks (see ``_wire_live_fill_callbacks``).
        REJECTED      — cTrader explicitly rejected the order (or the spot
                        feed was not operational). Caller should log a
                        warning and release correlation + risk.
        TIMEOUT       — the order was sent but no execution event arrived
                        within the spot feed's ``_ORDER_TIMEOUT_SEC`` window.
                        Caller should log a warning and release correlation + risk.
        NOT_CONNECTED — the spot feed was not operational at send time.
                        Caller should log a warning and release correlation + risk.
        CANCELLED     — cTrader sent ``ORDER_CANCELLED`` (manual cancel, GTD
                        expiry, etc). Caller should log a warning and release
                        correlation + risk.
        SKIPPED       — pre-flight failure (no feed, unknown symbol, zero
                        volume). The caller does not get an outcome object;
                        ``_execute_signal_live`` returns ``None`` directly.
    """

    FILLED = "filled"
    SENT = "sent"
    REJECTED = "rejected"
    TIMEOUT = "timeout"
    NOT_CONNECTED = "not_connected"
    CANCELLED = "cancelled"


@dataclass
class LiveExecutionOutcome:
    """Result of a single ``_execute_signal_live`` invocation.

    Attributes:
        status: The terminal status — see :class:`LiveExecutionStatus`.
        order: The Order object returned by ``OpenApiSpotFeed.new_order``.
                May be ``None`` if the order could not be constructed at all
                (e.g. unknown symbol). The caller can log ``order.order_id``
                and ``order.comment`` for traceability.
        symbol: The trade symbol (for late-callback correlation).
        direction: BUY or SELL (for late-callback correlation).
        strategy_id: The strategy that produced the signal (for late-callback).
        reason: A human-readable reason — e.g. ``"timeout_awaiting_event"``
                or the broker's ``errorCode``. Empty string if unknown.
    """

    status: LiveExecutionStatus
    order: Optional[object] = None
    symbol: str = ""
    direction: str = ""
    strategy_id: str = ""
    reason: str = ""


# ── Card c95c4d22 r1: cwd-independent credential store anchor ────────────


def _canonical_root() -> Path:
    """Canonical checkout root: AYUMI_BROKER_ROOT override, else repo root.

    Same semantics as ``run_wave5_paper_demo._canonical_root()`` (C1/CB1
    anchor): the credential store anchors HERE — to the canonical root,
    never the process cwd — so a systemd unit whose WorkingDirectory is a
    different checkout still reads the one canonical store (RULE #2).
    """
    repo_root = Path(__file__).resolve().parents[4]
    # Empty-string guard (card b9756d79, rin r1 c95c4d22 delta): an env
    # var set to "" must not degrade to Path("") == cwd — that silently
    # reintroduces the cwd-anchored-store bug this anchor removes.
    override = os.environ.get("AYUMI_BROKER_ROOT", "").strip()
    return Path(override) if override else Path(repo_root)


def _canonical_credential_store() -> CredentialStore:
    """CredentialStore anchored to the canonical root (cwd-independent).

    ``CredentialStore(".env")`` resolves ``data/.credentials`` relative to
    the .env path, i.e. the process cwd — wrong under systemd where cwd is
    the service worktree. Anchor both paths to ``_canonical_root()``.
    """
    root = _canonical_root()
    return CredentialStore(root / ".env", root / "data" / ".credentials")


class SuccessfulEmptyPositions:
    """Card d27e80e2 (council-bound): TYPED successful-empty IPC result.

    A distinct successful-empty value at the positions-IPC boundary —
    NOT ``None``, NOT ``[]`` (which a disconnected feed also replies),
    NOT an exception. Only this sentinel proves the broker ANSWERED a
    sanctioned read with ZERO open positions. Identity-checked with
    ``is EMPTY_POSITIONS``; never compared by value.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return "EMPTY_POSITIONS(successful-empty)"


EMPTY_POSITIONS = SuccessfulEmptyPositions()


class _EmptyReadGate:
    """Card d27e80e2 (council-bound) two-consecutive-read state machine.

    ``allow_zero_book_reconcile`` becomes True only after TWO CONSECUTIVE
    typed successful-empty observations. Any non-success observation
    (``None`` — error/disconnect/exception-derived — or a non-empty row
    list) RESETS the streak: a transient single empty read, an error, or
    a disconnect reply keeps tracked ladder entries FAIL-CLOSED (kept).
    """

    def __init__(self) -> None:
        self._streak = 0

    @property
    def streak(self) -> int:
        return self._streak

    @property
    def allow_zero_book_reconcile(self) -> bool:
        return self._streak >= 2

    def observe(self, result: object) -> bool:
        """Feed one classified read result; returns the updated verdict."""
        if result is EMPTY_POSITIONS:
            self._streak += 1
        else:
            # Non-empty rows, None (error/disconnect), or anything else:
            # the empty streak is broken — fail-closed reset.
            self._streak = 0
        return self.allow_zero_book_reconcile


# Card 1eb3a391: startup exit-reconcile lookback window (hours). The
# reconcile recovers exits that happened while the roster was DOWN (the
# broker keeps the truth; the local ledger only has what this process
# emitted). The window is bounded and generous enough to cover a restart
# or a weekend gap — the reconcile is exactly-once (the emitter's row-key
# set), so a wide window never duplicates a row.
_STARTUP_EXIT_RECONCILE_LOOKBACK_H = 72


class ForwardTestEngine:
    # INVARIANT: Strategy evaluation only occurs on CLOSED bars.
    # - self._bars contains finalized bars only
    # - self._current_bar contains the FORMING bar (excluded from evaluation)
    # - Evaluation triggers ONLY when _bar_completed flag is set (bar just finalized)
    # - Never pass self._current_bar into MarketState or strategy evaluation

    # Allowed timeframe whitelist
    # card 1225a417: M5 (5) added for kz-trend EURUSD paper qualifiers;
    # feed PERIOD_MAP already maps 5 -> cTrader M5 trendbars.
    _ALLOWED_TIMEFRAMES = {5, 15, 60, 240}

    # Card dcc7817d (3/3): ticks-flow-but-bars-static watchdog threshold.
    # 20 minutes per Satsuki's M15-boundary correction (15 min would
    # fire at every M15 close under low tick rate). Class-level constant
    # so the health-monitor loop, the heartbeat writer, and any future
    # watchdog consumer read the same value.
    _BARS_STATIC_THRESHOLD_SEC = 1200.0
    # Rate-limit between consecutive BARS STATIC WARNINGs (s).
    _BARS_STATIC_WARN_INTERVAL_SEC = 300.0

    @staticmethod
    def _bar_key(symbol: str, period_minutes: int) -> str:
        return f"{symbol}:{period_minutes}"

    def __init__(
        self,
        config: ForwardTestConfig,
        strategies: list[ISignalStrategy],
        ftmo_config: Optional[FTMOConfig] = None,
        position_config: Optional[PositionSizeConfig] = None,
        credentials: Optional[cTraderCredentials] = None,
        *,
        blend_mode: bool = False,
        slot_tracker: Optional[Callable[[str, float], None]] = None,
    ):
        self._config = config
        self._strategies = strategies
        self._ftmo_config = ftmo_config
        self._position_config = position_config
        self._blend_mode = blend_mode
        # Card 4083ac2d-...: optional observer for live SL amendments.
        # Stored on the engine and forwarded to PositionMonitor in
        # _build_components so the per-symbol at-risk cap stays accurate
        # after each successful broker amend. Mirrors the slot_tracker
        # constructor arg on PositionMonitor.
        self._slot_tracker = slot_tracker
        self._running = False
        # Card 5e9afde7 (b): stop() teardown flags. ``_ever_started`` keeps
        # stop() a no-op for never-started engines (previous behavior);
        # ``_stopped`` keeps it idempotent while ALLOWING the full teardown
        # (bar finalization + final heartbeat) when the engine stopped
        # ITSELF (rotation / circuit-breaker) — those paths set _running=False
        # from the health-monitor thread and rely on the launcher to run
        # stop(), which previously early-returned and skipped teardown.
        self._ever_started = False
        self._stopped = False
        self._lock = _OwnedRLock()
        self._eval_semaphore = threading.Semaphore(1)

        # Derive required timeframes. Card 2079fe09 F1 (Rin r1): the base
        # bar_period_minutes must ALWAYS be in the required set — entries
        # without an explicit per-strategy tf (strategy_tf_map default) ride
        # the base bars, so a map that only carries e.g. an M15 entry must
        # not starve the base-tf bar builder/evaluator.
        self._strategy_timeframes: dict[str, int] = config.strategy_timeframes or {}
        # Card a41fe19f: roster family map (label -> family), stored beside
        # the timeframe map and validated the same way below.
        self._strategy_families: dict[str, str] = config.strategy_families or {}
        self._stale_order_check_thread: Optional[threading.Thread] = None
        self._stop_stale_order_check = threading.Event()
        # Card a41fe19f rework R2/F2: the ONE shared evaluate worker is
        # created lazily by the checker ONLY when the stale-order check is
        # enabled; stop() releases it (bounded join, daemon thread).
        self._stale_evaluate_worker = None
        self._required_timeframes: set[int] = (
            set(self._strategy_timeframes.values()) | {config.bar_period_minutes}
            if self._strategy_timeframes
            else {config.bar_period_minutes}
        )

        # Startup config fail-fast: whitelist check.
        # These were previously ``assert`` statements but asserts are stripped
        # under ``python -O``. Misconfigured timeframes/strategies must crash
        # at startup on every Python invocation, not only debug runs — converted
        # to explicit raises so the fail-fast gate survives optimization.
        for tf in self._required_timeframes:
            if tf not in self._ALLOWED_TIMEFRAMES:
                raise ValueError(
                    f"Timeframe {tf} not in allowed whitelist {self._ALLOWED_TIMEFRAMES}"
                )

        # Startup config fail-fast: every key in strategy_timeframes must
        # match a registered strategy .name
        if self._strategy_timeframes:
            registered_names = {s.name for s in strategies}
            for stg_name in self._strategy_timeframes:
                if stg_name not in registered_names:
                    raise ValueError(
                        f"strategy_timeframes key '{stg_name}' does not match any registered "
                        f"strategy .name property. Registered: {sorted(registered_names)}"
                    )

        # Card a41fe19f: same fail-fast for the family map.
        if self._strategy_families:
            registered_names_f = {s.name for s in strategies}
            for fam_name in self._strategy_families:
                if fam_name not in registered_names_f:
                    raise ValueError(
                        f"strategy_families key '{fam_name}' does not match any registered "
                        f"strategy .name property. Registered: {sorted(registered_names_f)}"
                    )

        self._bars: dict[str, list[Bar]] = {}  # key = _bar_key(symbol, period_minutes)
        # Card a41fe19f rework F2: non-repeating identity of the bar cache.
        # Bumped under ``self._lock`` on EVERY accepted cache write (live
        # ``_store_bar`` and ``preload_bars``); readers capture it in the
        # same critical section as their snapshot so a stale snapshot can
        # never produce a stale-order cancel.
        self._bar_cache_generation = 0
        self._current_bar: dict[str, Optional[Bar]] = {}  # same key scheme
        self._paper_trader: Optional[PaperTrader] = None
        self._position_monitor: Optional[PositionMonitor] = None
        # Scaled-exit ladder (card 7ca2d6d2): None unless ladder_variant set.
        self._ladder: Optional[LadderController] = None
        # Card bdc30c8f: the engine's existing ladder amend_sl_tp executor
        # closure (wired in _setup_ladder) — reused by the startup far-tp
        # normalization pass so there is exactly ONE amend path.
        self._ladder_amend_executor: Optional[Callable[[str, float, float], bool]] = None
        self._reach_gate: Optional[ReachGateShadow] = None
        self._token_lifecycle: Optional[TokenLifecycle] = None
        self._market_feed: Optional[LiveMarketDataFeed] = None
        self._collector: Optional["MarketDataCollector"] = None
        self._live_adapter: Optional[cTraderLiveAdapter] = None
        self._trade_logger: Optional[TradeLogger] = None
        self._live_client = None
        self._api_client = None  # T4: cTraderAPIClient wrapper (None in paper mode)
        self._preload_complete: bool = False  # T2: blocks evaluation until bars loaded
        self._credentials = credentials

        self._start_time: Optional[datetime] = None
        self._tick_timestamps: list[datetime] = []
        self._tick_rate_window_sec = 10.0

        self._callbacks: list[tuple[str, "Callable"]] = []
        self._health = ForwardTestHealth()
        # Per-subscription freshness: reconnect only when every subscribed
        # pair is silent (Craig's ruling), not when one quiet pair is stale.
        self._last_tick_by_symbol: dict[str, datetime] = {}
        self._last_feed_quiet_warning_at: float = 0.0
        # Consecutive stats recording failures (resets on success).
        self._stats_fail_count: int = 0
        # Cached confidence from last successful stats recording.
        self._last_known_good_confidence: Optional[float] = None

        # Retry configuration for stats recording (env-overridable)
        self._stats_retry_max: int = int(os.environ.get("STATS_RETRY_MAX", "3"))
        self._stats_retry_base_delay: float = float(os.environ.get("STATS_RETRY_BASE_DELAY", "2.0"))

        self._last_evaluation_at: float = 0.0

        # Card dcc7817d (2/3): Capture the process-init monotonic clock so
        # per-strategy ``_strategy_last_eval`` can be seeded from it. The
        # health monitor reads ``time.monotonic() - last_eval`` to compute
        # ``last_eval_ago``; a seed of ``0.0`` would yield ``uptime``
        # (~13.3d observed) before the first eval lands, polluting the
        # S1 health log and the ``last_eval_ago_sec`` state field. With a
        # monotonic-at-init seed the first health tick reads ~0s and the
        # value becomes accurate the moment the first eval updates the
        # entry at :func:`_evaluate_strategies`.
        self._strategy_init_monotonic: float = time.monotonic()

        # Card dcc7817d (3/3): ticks-flow-but-bars-static watchdog state.
        # ``_last_bar_built_at`` is updated inside ``_store_bar`` whenever
        # a new bar finalizes; ``_ticks_at_last_bar_built`` is the
        # ``ticks_received`` counter snapshot at the same moment. The
        # health monitor compares (now - _last_bar_built_at) against the
        # 20-minute threshold and gates on
        # ``ticks_received > _ticks_at_last_bar_built`` so M15 boundary
        # tick-only periods (no new bar) don't false-positive.
        self._last_bar_built_at: float = self._strategy_init_monotonic
        self._ticks_at_last_bar_built: int = 0
        # Rate-limit the watchdog WARNING the same way the existing
        # total_bars==0 detector does (300s between warnings).
        self._last_bars_static_warning_time: float = 0.0
        # Threshold lives at class-level — see _BARS_STATIC_THRESHOLD_SEC.

        # Bar-completion flags: set when a bar is finalized for a timeframe
        # key = _bar_key(symbol, timeframe), value = True when new bar completed
        self._bar_completed: dict[str, bool] = {}

        # Phase 6A: position_id → signal_id mapping for close() wiring.
        # Populated in _on_trade_executed when PaperTrader creates a position
        # from a blend_runner signal, consumed in _on_position_closed.
        self._position_id_to_signal_id: dict[str, str] = {}

        # Phase 6B: track last daily-reset date for day-boundary detection.
        self._last_reset_date: Optional[str] = None

        # Rejection circuit breaker (T5)
        self._consecutive_risk_rejections: int = 0
        self._rejection_cooldown_until: float = 0.0  # monotonic timestamp
        # Card b761beaf rin-r1 MEDIUM-1: warn ONCE per (strategy, symbol)
        # when the per-bar evaluation path finds no adapter (was DEBUG —
        # silent dead evaluation hid the strict-pairing blast radius).
        self._warned_missing_adapters: set[tuple[str, str]] = set()
        self._reconnect_delay: float = config.reconnect_delay_sec
        self._last_reconnect_attempt_at: float = 0.0
        # BQ-1335: Track when spot feed entered a stuck non-operational state.
        # When the feed has been RECONNECTING/FAILED for >60s, force a reconnect
        # regardless of backoff or tick freshness, so a stuck connection doesn't
        # persist for hours (the previous behavior with stale_tick_threshold=900s).
        self._reconnect_stuck_at: Optional[float] = None
        self._stuck_reconnect_threshold_sec: float = 60.0
        # Card f37e7b74: sustained-tick gate state. Set when a reconnect
        # attempt succeeds; cleared when the gate either passes (counter
        # reset) or expires (window elapsed without enough ticks). Window
        # uses engine-side monotonic time, not feed timestamps, so clock
        # skew between broker and engine cannot widen or shrink the gate.
        self._post_reconnect_at: Optional[float] = None
        self._post_reconnect_ticks: list[float] = []
        # Card 7d3b535d (rework of f37e7b74 INSUFFICIENT verdict): engine
        # monotonic-start timestamp used for proactive 24h session rotation.
        # Set in :meth:`start` after a successful feed bring-up; consulted
        # by :meth:`_health_monitor_loop` to log + trigger a clean exit
        # before the server-side 24h cap lands. ``None`` before start.
        self._start_monotonic: Optional[float] = None
        self._health_monitor_thread: Optional[threading.Thread] = None
        self._stop_health_monitor = threading.Event()
        self._current_spread: float = 0.0
        self._current_bid: float = 0.0
        self._current_ask: float = 0.0
        # Card d27e80e2 (council-bound): two-consecutive-successful-empty
        # read state machine guarding the zero-open-positions ladder drop
        # path. Persists across preflights so error-then-empty NEVER drops
        # (a non-success observation resets the streak, fail-closed).
        self._empty_read_gate = _EmptyReadGate()
        # Card 42efeb37: every successful open-position sweep replaces these
        # diagnostic sets. Invalid rows are UNMANAGED; valid rows that fail
        # gate A are DEFERRED (tracked, but not managed).
        self._unmanaged_position_ids: dict[str, str] = {}
        self._deferred_position_ids: dict[str, str] = {}
        # Card 42efeb37 r1 F3: retryable registration errors — distinct
        # from terminal UNMANAGED; retried on every successful sweep.
        self._retryable_registration_ids: dict[str, str] = {}

        # Kill switch — global safety system (card d3bf8456: per-roster
        # arming + per-roster state dir; default keeps today's behavior —
        # disabled, legacy relative state dir).
        _ks_state_dir = self._config.kill_switch_state_dir or DEFAULT_STATE_DIR
        _ks_disabled = not self._config.kill_switch_enforce
        self._kill_switch = KillSwitchManager(
            state_dir=_ks_state_dir,
            disabled=_ks_disabled,
        )
        if self._config.kill_switch_enforce:
            logger.info(
                "STARTUP: Kill switch ARMED (roster kill_switch_enforce=true, "
                "state_dir=%s)",
                _ks_state_dir,
            )
        else:
            logger.info(
                "STARTUP: Kill switch SUPPRESSED "
                "(roster kill_switch_enforce unset/false — activations are "
                "suppressed no-ops)"
            )
        if self._kill_switch.is_globally_killed():
            logger.warning(
                "STARTUP: Kill switch ACTIVE (%s) — orders will be BLOCKED",
                self._kill_switch.get_status().get("reason", "unknown"),
            )
        else:
            logger.info("STARTUP: Kill switch CLEAR — enforcement active")

        # Card eb92edda: one startup line per roster — LATE-FILL ATTACH ON
        # or OFF — so the late-fill SL/TP attach posture is visible at
        # boot the same way the kill-switch arming is.
        if self._config.late_fill_attach_sl_tp:
            logger.info(
                "STARTUP: LATE-FILL ATTACH ON (roster late_fill_attach_sl_tp=true — "
                "late fills attach the signal's SL/TP; a failed attach falls through "
                "to the deferred server-truth SL verify)"
            )
        else:
            logger.info(
                "STARTUP: LATE-FILL ATTACH OFF (roster late_fill_attach_sl_tp unset/false — "
                "deferred server-truth SL verify only, card 51f6e373 D4)"
            )

        # Heartbeat writer
        self._heartbeat_file = _HEARTBEAT_FILE
        # Card 8a5394f9: wave-5 demo-judge subsystem (trades.jsonl + demotion
        # judge). Activates ONLY for the non-blend live engine running with
        # the wave-5 demo log_dir (see forex_bot.demo_judge.demo_gate) — the
        # blend engine and every other context keep the legacy heartbeat path
        # and zero demo overhead. Fail-safe: any init error leaves the engine
        # with its exact pre-card behavior.
        self._demo_judge = None
        try:
            from forex_bot.demo_judge import demo_gate, init_demo_runtime, load_demo_config

            _demo_cfg = load_demo_config()
            if demo_gate(self._config, blend_mode, _demo_cfg):
                self._demo_judge = init_demo_runtime(_demo_cfg)
                if self._demo_judge is not None:
                    self._heartbeat_file = self._demo_judge.heartbeat_path
        except Exception as _demo_exc:
            logger.warning("demo-judge init skipped (non-fatal): %s", _demo_exc)
        self._heartbeat_pid = os.getpid()

        # Error rate monitor — rolling 60s window
        self._eval_timestamps: deque[float] = deque()  # monotonic timestamps of evaluations
        self._eval_errors: deque[float] = deque()  # monotonic timestamps of errors
        self._feed_disconnect_frozen = False  # track if we already froze for feed disconnect

        # S1: Per-strategy diagnostic counters
        self._strategy_eval_counts: dict[str, int] = {s.name: 0 for s in strategies}
        self._strategy_no_signal_counts: dict[str, int] = {s.name: 0 for s in strategies}
        self._strategy_last_eval: dict[str, float] = {s.name: self._strategy_init_monotonic for s in strategies}

        # B5 Pipeline warning: rate-limit + grace period
        self._last_pipeline_warning_time: float = 0.0
        _PIPELINE_GRACE_SEC = 1200  # 20 minutes

        # Symbol resolution diagnostics (Task 2)
        self._symbol_resolution_failures: dict[int, int] = {}
        self._symbol_resolution_last_warn: dict[int, float] = {}

        # Precompute normalized config symbols for fast comparison (Task 3)
        self._cfg_symbols_normalized: set[str] = {s.upper().replace("/", "") for s in self._config.symbols}

        # Confidence engine for live-fire gating.  Only used when live_mode
        # is active — paper mode bypasses the engine entirely so existing
        # behaviour is unchanged.
        self._confidence_engine: Optional[ConfidenceEngine] = None
        if self._config.live_mode:
            self._confidence_engine = ConfidenceEngine(gate_config=GateConfig())
            logger.info(
                "ConfidenceEngine initialised for live-fire gating (min_confidence=%.2f)",
                self._config.live_fire_min_confidence,
            )

        # Phase 1d: KillCriteriaChecker — global+per-strategy criterion
        # evaluator. Stateless across calls; built once at startup. Only
        # wired into the live-fire path (paper mode bypasses it).
        self._kill_criteria_checker: Optional[KillCriteriaChecker] = None
        if self._config.live_mode:
            self._kill_criteria_checker = KillCriteriaChecker(global_config={"max_spread_bps": 2.0})
            logger.info(
                "KillCriteriaChecker initialised for live-fire gating (max_spread_bps=2.0)",
            )

        # Phase 1d: BehavioralPolicy — streak + drawdown cooldown size
        # multiplier. Applied to live signals after KillCriteria pass.
        self._behavioral_policy: Optional[BehavioralPolicy] = None
        if self._config.live_mode:
            self._behavioral_policy = BehavioralPolicy()
            logger.info("BehavioralPolicy initialised for live-fire sizing")

        # Track consecutive losses (resets on win) for BehavioralPolicy
        # context. Reset semantics:
        #   - incremented on a losing position close
        #   - zeroed on a winning position close
        # Updated in ``_on_position_closed`` so the live-fire gate sees
        # the freshest streak when sizing the next signal.
        self._consecutive_losses: int = 0

    @property
    def health(self) -> ForwardTestHealth:
        with self._lock:
            return ForwardTestHealth(
                connected=self._market_feed.is_running if self._market_feed else False,
                last_tick_at=self._health.last_tick_at,
                ticks_received=self._health.ticks_received,
                ticks_per_second=self._health.ticks_per_second,
                signals_generated=self._health.signals_generated,
                signals_traded=self._health.signals_traded,
                signals_rejected=self._health.signals_rejected,
                uptime_sec=self._health.uptime_sec,
                evaluation_errors=self._health.evaluation_errors,
                reconnection_attempts=self._health.reconnection_attempts,
                reconnection_successes=self._health.reconnection_successes,
                bars_built=self._health.bars_built,
                # Card 0b27abc1: warmup visibility on the heartbeat
                # snapshot — total strategy evals + how many strategies
                # are still below the evaluation threshold (bars are
                # read under the property's lock, held above). r2 (rin
                # MEDIUM-1): ``.get(key, [])`` — a broker-mode cold start
                # has NO bars keyed yet (transport skips historical
                # preloading); the bare ``.get(key)`` raised TypeError
                # (len(None)) before the first bar was stored, mirroring
                # the correct defaults in _emit_s1_health_lines.
                strategy_evals_total=sum(self._strategy_eval_counts.values()),
                strategies_in_warmup=sum(
                    1
                    for sname in self._strategy_eval_counts
                    if len(self._bars.get(
                        self._bar_key(
                            self._config.symbol,
                            self._strategy_timeframes.get(
                                sname, self._config.bar_period_minutes
                            ),
                        ),
                        [],
                    )) < self._config.min_bars_for_evaluation
                ),
                consecutive_risk_rejections=self._health.consecutive_risk_rejections,
                signals_sent=self._health.signals_sent,
                signals_failed_live=self._health.signals_failed_live,
                signals_pending=self._health.signals_pending,
                signals_cancelled=self._health.signals_cancelled,
                signals_accepted=self._health.signals_accepted,
                signals_unreachable=self._health.signals_unreachable,
                signals_filtered_by_regime_gate=self._health.signals_filtered_by_regime_gate,
                signals_indeterminate=self._health.signals_indeterminate,
                signals_killed_by_criteria=self._health.signals_killed_by_criteria,
                behavioral_adjustments=self._health.behavioral_adjustments,
                last_kill_reasons=list(self._health.last_kill_reasons),
                last_behavioral_multiplier=self._health.last_behavioral_multiplier,
                live_fills=self._health.live_fills,
                seeded_positions=self._health.seeded_positions,
                last_rejection_errorcode=self._health.last_rejection_errorcode,
                rejection_breakdown=dict(self._health.rejection_breakdown),
            )

    @property
    def paper_trader(self) -> Optional[PaperTrader]:
        return self._paper_trader

    @property
    def is_running(self) -> bool:
        return self._running

    def _preflight_fetch_positions(self, feed) -> list:
        """Card bd99ac11 r2: fetch open positions for the startup preflight.

        Prefers reconcile_positions (BrokerSpotFeed — dict rows, sanctioned
        `positions` IPC read); falls back to reconcile (OpenApiSpotFeed —
        Position objects, passed through unchanged as the legacy path did).
        Dict rows are normalized to SimpleNamespace so the Position-shaped
        consumers (seed / ladder / rehydrate) work unbranched.

        Retry semantics: 3 attempts, 0/2/4s backoff, 30s per call; raises
        the final exception so the caller takes the loud-skip path.
        """
        fn = getattr(feed, "reconcile_positions", None)
        use_timeout_s = True
        if not callable(fn):
            fn = getattr(feed, "reconcile", None)
            use_timeout_s = False
        positions: list = []
        last_exc: Exception | None = None
        for _backoff in (0.0, 2.0, 4.0):
            if _backoff:
                time.sleep(_backoff)
            try:
                if use_timeout_s:
                    positions = list(fn(timeout_s=30.0) or [])
                else:
                    positions = list(fn(timeout=30.0) or [])
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001 — retried, then loud
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        return [
            p if not isinstance(p, dict) else SimpleNamespace(**p)
            for p in positions
        ]

    def _classify_positions_read(
        self, feed, rows: list
    ) -> object:
        """Card d27e80e2 (council-bound): classify a SUCCESSFUL (non-raising)
        positions read into EMPTY_POSITIONS (typed successful-empty) or the
        row list. An empty list from a feed whose IPC client is disconnected
        (BrokerSpotFeed replies [] when ``_client`` is None) is a DISCONNECT
        reply, not a successful read — classified ``None`` (fail-closed:
        keeps every tracked ladder entry)."""
        if rows:
            return rows
        if hasattr(feed, "_client") and getattr(feed, "_client", None) is None:
            return None
        return EMPTY_POSITIONS

    def _read_positions_typed(self, feed) -> object:
        """Card d27e80e2 (council-bound) typed positions read for the
        empty-read confirmation pass. Returns EMPTY_POSITIONS, a row list,
        or ``None`` (accessor absent, IPC raised, or a disconnect reply).
        Never raises; never returns a bare ``[]``-as-success."""
        fn = getattr(feed, "reconcile_positions", None)
        use_timeout_s = True
        if not callable(fn):
            fn = getattr(feed, "reconcile", None)
            use_timeout_s = False
        if not callable(fn):
            return None
        try:
            if use_timeout_s:
                rows = list(fn(timeout_s=30.0) or [])
            else:
                rows = list(fn(timeout=30.0) or [])
        except Exception:  # noqa: BLE001 — a failed read is never a success
            return None
        return self._classify_positions_read(feed, rows)

    def start(self) -> bool:
        if self._running:
            logger.warning("ForwardTestEngine already running")
            return True

        # Phase 7B: live-mode validation gate — refuse to start against real
        # broker until remediation has been validated.
        #
        # Survivable check: if the flag file is missing but the audit doc
        # exists, auto-recreate the flag and continue with a warning. This
        # prevents crashes/kill-9/OOM from permanently killing the forward
        # test when the underlying validation has already been done.
        self._enforce_remediation_gate(self._config.live_mode)

        # CB3 (card b9f08e6f): broker-feed mode carries NO credential
        # custody — credentials belong to the connection broker (RULE #1).
        # The OAuth-store gate below is a direct-transport concern only.
        if getattr(self._config, "broker_feed", False):
            logger.info("broker-feed transport: credential gate skipped "
                        "(credentials owned by the connection broker)")
        elif not self._validate_credentials():
            logger.error("Invalid credentials — aborting start")
            return False

        self._build_components()
        self._wire_callbacks()

        # Card 631e2c1f: rehydrate the stale-order registry on engine
        # start. Read-only against the registry file; a truncated last
        # line is skipped and logged; a failure never blocks start.
        try:
            from .stale_orders import rehydrate_stale_orders

            rehydrated = rehydrate_stale_orders(self)
            logger.info(
                "stale-order registry rehydrated: %d open, %d closed",
                len(rehydrated.get("open", [])),
                len(rehydrated.get("closed", [])),
            )
        except Exception as exc:  # noqa: BLE001 — registry is best-effort
            logger.warning("stale-order registry rehydrate failed: %s", exc)

        if self._config.clear_stuck_positions_on_start and self._paper_trader:
            cleared = self._paper_trader.clear_stuck_positions()
            logger.info("Cleared %d stuck position(s) on start", cleared)

        if self._config.reset_on_start and self._paper_trader:
            self._paper_trader.reset()
            logger.info("Paper trader reset on start")

        if not self._start_market_feed():
            logger.error("Failed to start market data feed")
            return False

        # T2: Preload bars from API after feed is connected
        self._preload_complete = False
        if isinstance(self._market_feed, OpenApiSpotFeed):
            self._preload_historical_bars()
        else:
            # Card 032fd09e: broker-mode startup has no OpenApiSpotFeed
            # preload path (the 4-5h dead-time seam) — seed bar state from
            # the ayumi_market snapshot when AYUMI_WARMUP_SEED is set.
            # Unset/falsy keeps byte-identical legacy behavior (zero reads,
            # zero logs); any gate/parity/snapshot failure logs loudly and
            # aborts honestly to the live warmup below with self._bars
            # untouched. Runs before _running=True so no evaluation can
            # observe a half-seeded state.
            try:
                from .warmup_seed import try_seed_engine

                try_seed_engine(self)
            except Exception as exc:  # defensive backstop; try_seed_engine already swallows
                logger.warning("Warmup seeding failed: %s", exc)

        # Phase 7A: preflight — reconcile open broker positions and seed risk.
        # Only applies when running through the blend pipeline (has _blend_runner).
        # Card bd99ac11: capability gate, not an isinstance gate — any feed
        # exposing a callable read-only positions accessor qualifies:
        # reconcile_positions (BrokerSpotFeed's sanctioned `positions` IPC
        # read, dict rows) OR reconcile (OpenApiSpotFeed, Position objects).
        # A feed with NEITHER logs a loud UNTRACKED warning and skips.
        blend_runner = getattr(self, "_blend_runner", None)
        _positions_fn = getattr(self._market_feed, "reconcile_positions", None)
        _openapi_reconcile_fn = getattr(self._market_feed, "reconcile", None)
        _has_accessor = callable(_positions_fn) or callable(_openapi_reconcile_fn)
        if blend_runner is not None and _has_accessor:
            positions: list = []
            _preflight_error: Exception | None = None
            try:
                positions = self._preflight_fetch_positions(self._market_feed)
            except Exception as exc:  # noqa: BLE001 — retried, then loud
                _preflight_error = exc
            if _preflight_error is None:
                logger.info("preflight: %d open position(s) considered", len(positions))
                try:
                    self._seed_existing_positions(positions, blend_runner._sizer)
                except Exception as exc:
                    logger.warning("Preflight reconcile failed: %s", exc)
                    positions = []
                    # Card d27e80e2: the seed crash zeroed ``positions``
                    # dishonestly — that is NOT a successful-empty read.
                    # Reset the streak so the zero-book drop path can never
                    # run off a crashed seed (fail-closed).
                    self._empty_read_gate.observe(None)
            else:
                # Card bd99ac11 loud path: a failed read must never silently
                # pretend the book is empty. Continue startup, but say why
                # the sizer/ladder/rehydrate were skipped.
                _skip_reason = f"{type(_preflight_error).__name__}: {_preflight_error}"
                logger.warning(
                    "preflight positions read failed after retries — sizer seed / "
                    "ladder reconcile / rehydrate SKIPPED; live positions "
                    "UNTRACKED: %s",
                    _skip_reason,
                )
                try:
                    self._health.preflight_skipped = _skip_reason
                except Exception:  # noqa: BLE001 — health is best-effort
                    pass
                positions = []
                # Card d27e80e2: a failed read is a NON-SUCCESS observation —
                # the empty-read streak resets (fail-closed; an error can
                # never leave a stale streak behind for the next preflight).
                self._empty_read_gate.observe(None)
            # Ladder restart reconciliation (phase 2d, safety-b): correct
            # provisionally-restored states against the LIVE broker volume
            # truth (closed-while-down positions are dropped, never
            # resurrected; fired rungs are never re-fired). Skipped entirely
            # when the preflight read failed (card bd99ac11 loud path).
            # Card d27e80e2 (council-bound): the zero-open-positions drop
            # path requires a TYPED successful-empty result (EMPTY_POSITIONS,
            # not None/error/exception) confirmed on TWO CONSECUTIVE
            # successful reads. A transient single empty read, an error, or
            # a disconnect reply keeps every tracked ladder entry
            # FAIL-CLOSED (kept).
            if _preflight_error is None and self._ladder is not None:
                try:
                    _classified = self._classify_positions_read(
                        self._market_feed, positions
                    )
                    self._empty_read_gate.observe(_classified)
                    if _classified is EMPTY_POSITIONS \
                            and not self._empty_read_gate.allow_zero_book_reconcile:
                        # Successful-empty read #1 (or a streak reset to 1):
                        # run the council confirmation read before ANY drop.
                        time.sleep(1.0)
                        _confirm = self._read_positions_typed(self._market_feed)
                        self._empty_read_gate.observe(_confirm)
                        if isinstance(_confirm, list):
                            # Book repopulated between reads — the newer
                            # rows are the authoritative live book (same
                            # dict→SimpleNamespace normalization as the
                            # preflight fetch, for the Position-shaped
                            # downstream consumers).
                            positions = [
                                p if not isinstance(p, dict)
                                else SimpleNamespace(**p)
                                for p in _confirm
                            ]
                            _classified = _confirm
                    if self._empty_read_gate.allow_zero_book_reconcile \
                            and _classified is EMPTY_POSITIONS:
                        # TWO consecutive successful empties → the broker
                        # book is verifiably zero-open: full-coverage empty
                        # reconcile starts absence tracking (states drop
                        # only past LADDER_ABSENT_DROP_BOUND_S — bounded,
                        # never immediate).
                        logger.info(
                            "preflight ladder reconcile: TWO consecutive "
                            "successful empty reads — zero-open book "
                            "confirmed, full-coverage empty reconcile"
                        )
                        self._ladder.reconcile_volumes({}, full_coverage=True)
                    elif _classified is EMPTY_POSITIONS or _classified is None:
                        logger.info(
                            "preflight ladder reconcile: empty/unconfirmed "
                            "read (streak=%d, classified=%s) — fail-closed, "
                            "ladder states KEPT",
                            self._empty_read_gate.streak,
                            type(_classified).__name__,
                        )
                    else:
                        live_vols = {
                            str(getattr(p, "position_id")): float(
                                getattr(p, "volume", 0.0) or 0.0
                            )
                            for p in (positions or [])
                            if getattr(p, "position_id", None) is not None
                        }
                        # Card 1bd53508 R1(a): this is a FULL-COVERAGE read
                        # (the complete open-positions list, preflight-OK) —
                        # an absent pid is genuinely closed once past the
                        # bounded absence window; the controller still keeps
                        # state for the first LADDER_ABSENT_DROP_BOUND_S.
                        self._ladder.reconcile_volumes(
                            live_vols, full_coverage=True
                        )
                except Exception:  # noqa: BLE001 — reconcile must not kill startup
                    logger.exception("ladder reconcile_volumes failed (non-fatal)")

            # Startup rehydration (card 25059e0b-fbd0-4fb7-a71d-80ce0c480227):
            # ONE read-only pass over the OPEN broker positions fetched
            # above (same sanctioned read-only reconcile IPC class),
            # feeding (a) ladder geometry registration via the C1 seam
            # and (b) the blend runner's _open_positions + position→signal
            # map rebuild. Runs ONLY here — after the broker feed attached
            # and reconcile() returned — never on a second session.
            # Skipped when the preflight read failed (card bd99ac11).
            if _preflight_error is None:
                try:
                    registered = self._rehydrate_startup_positions(
                        positions or []
                    )
                    # Card 051109bb: loud rehydrate outcome at the call site.
                    # Returns the count of NEWLY ladder-registered positions
                    # (per-position failures are already logged inside).
                    logger.info(
                        "preflight rehydrate: %d considered", len(positions or [])
                    )
                    # Card 051109bb: the registered count rides a second
                    # INFO line — the legacy exact message stays stable for
                    # the sibling preflight-gate assertions (out of this
                    # card's allowed_files).
                    logger.info(
                        "preflight rehydrate: %d registered", registered
                    )
                except Exception:  # noqa: BLE001 — rehydration must not kill startup
                    logger.exception("startup rehydration failed (non-fatal)")
            # Card bdc30c8f: normalize each tracked position's broker TP to
            # the ladder's far_tp (ONE TP-only amend via the existing
            # executor). After rehydrate so freshly-registered positions
            # are covered; skipped when the preflight read failed (the
            # bd99ac11 loud path already skipped sizer/ladder/rehydrate).
            if _preflight_error is None:
                try:
                    self._normalize_tracked_far_tp(positions or [])
                except Exception:  # noqa: BLE001 — normalization must not kill startup
                    logger.exception("far-tp normalization failed (non-fatal)")
        elif blend_runner is not None:
            # Card bd99ac11 r2 loud path: a feed with no positions accessor
            # must never silently pretend the book is empty.
            _feed_type = type(self._market_feed).__name__
            logger.warning(
                "preflight: feed exposes no positions accessor (%s) — sizer "
                "seed / ladder reconcile / rehydrate SKIPPED; live positions "
                "UNTRACKED",
                _feed_type,
            )
            try:
                self._health.preflight_skipped = (
                    f"{_feed_type}: no reconcile_positions/reconcile accessor"
                )
            except Exception:  # noqa: BLE001 — health is best-effort
                pass

        # Card 1eb3a391: startup exit reconcile — recover the exits that
        # happened while this process was DOWN (broker deal history) so
        # close rows carry realised P&L and a non-null ``outcome_r``. Runs
        # AFTER the preflight/rehydrate (the blend runner's durable
        # position-context store is the risk source) and is LOUD-not-fatal.
        try:
            broker_open_positions = {
                str(getattr(position, "position_id")): {
                    "volume": getattr(position, "volume", 0.0),
                }
                for position in (positions or [])
                if getattr(position, "position_id", None) is not None
            }
            self._startup_reconcile_exits(
                broker_open_positions=broker_open_positions,
            )
        except Exception:  # noqa: BLE001 — reconcile must not kill startup
            logger.exception("startup exit reconcile failed (non-fatal)")

        # Card 8244b118 (far-TP gate C): per-session pre-arm smoke — coarse
        # circuit breaker BEFORE the ladder variant is enabled for the session.
        # Read-only: reuses the sanctioned reconcile_positions IPC accessor and
        # startup-seeded position count; no broker writes, no config mutation.
        # Any unmet condition runs the session with the variant DISABLED, loud.
        # Gate C failing disables the whole variant for the session; gate A
        # (per-trade E1+E2+E3) still governs individual positions when C passes.
        if self._config.ladder_variant is not None:
            self._run_ladder_prearm_smoke()

        # Sync live balance from cTrader after feed connects (two-balance model)
        if isinstance(self._market_feed, OpenApiSpotFeed):
            self._sync_live_balance()
        elif callable(getattr(self._market_feed, "account_balance", None)):
            # Card 051109bb: broker-mode equivalent, capability-gated on the
            # feed's sanctioned read-only `account` IPC accessor (same
            # duck-typed pattern as reconcile_positions). BrokerSpotFeed has
            # no .connection/.ctid_account_id, so the direct get_balance path
            # stays OpenApi-only; this accessor is the broker-mode balance
            # read. Same two-balance model as _sync_live_balance.
            self._sync_broker_balance()

        self._running = True
        self._ever_started = True
        self._start_time = datetime.now(timezone.utc)
        # Card 7d3b535d: monotonic-start anchor for proactive 24h session
        # rotation. Must be set AFTER the feed bring-up succeeds so we
        # measure from a healthy state, not from a half-wired start that
        # immediately entered a reconnect storm.
        self._start_monotonic = time.monotonic()

        # Phase 6B: Initialize daily reset tracker using trading date.
        # Midnight Europe/Prague is the canonical daily reset boundary.
        self._last_reset_date = _trading_date(self._start_time)

        self._stop_health_monitor.clear()
        self._health_monitor_thread = threading.Thread(
            target=self._health_monitor_loop,
            name="forward-test-health-monitor",
            daemon=True,
        )
        self._health_monitor_thread.start()

        # Card a41fe19f: hourly stale-order check thread — only when the
        # flag is enabled (off: no thread at all). Daemon; never blocks or
        # delays this start path.
        self._maybe_start_stale_order_check()

        try:
            sig_module.signal(sig_module.SIGINT, self._on_shutdown)
            sig_module.signal(sig_module.SIGTERM, self._on_shutdown)
        except (ValueError, RuntimeError):
            logger.debug("Signal handler registration not available (subprocess/thread context)")

        logger.info(
            "Forward test started: symbols=%s strategies=%s mode=%s eval_interval=%.1fs bar_period=%dm",
            self._config.symbols,
            [s.name for s in self._strategies],
            "LIVE" if self._config.live_mode else "PAPER",
            self._config.evaluation_interval_sec,
            self._config.bar_period_minutes,
        )

        # B5: Startup diagnostic
        logger.info("[B5 Startup] Strategy list: %s", [s.name for s in self._strategies])
        logger.info("[B5 Startup] Symbols: %s", self._config.symbols)
        logger.info("[B5 Startup] Bar period: %dm", self._config.bar_period_minutes)
        logger.info("[B5 Startup] Min confidence: %.2f", self._config.min_confidence)
        logger.info(
            "[B5 Startup] Min bars for evaluation: %d",
            self._config.min_bars_for_evaluation,
        )
        logger.info(
            "[B5 Startup] Strategy timeframes: %s",
            self._strategy_timeframes or {s.name: self._config.bar_period_minutes for s in self._strategies},
        )
        logger.info(
            "[B5 Startup] Required timeframes: %s",
            sorted(self._required_timeframes),
        )
        return True

    # ------------------------------------------------------------------
    # Startup exit reconcile (card 1eb3a391)
    # ------------------------------------------------------------------
    def _pull_startup_deals(self, *, lookback_hours: int | None = None) -> list[dict]:
        """Pull broker deal history for the startup exit reconcile.

        READ-ONLY over the sanctioned broker IPC socket (the broker owns
        THE cTrader session — RULE #1; this opens NO cTrader session and
        sends NO write order). Uses the SAME typed ``deals_history``
        client the deal-history exporter uses.

        Returns the as-served deal rows (snake_case wire shape). Any
        failure returns an EMPTY list: the reconcile is best-effort and
        must never take the startup path down.
        """
        hours = lookback_hours or _STARTUP_EXIT_RECONCILE_LOOKBACK_H
        try:
            from ctrader_broker.client import BrokerClient
            from ctrader_broker.config import default_socket_path

            socket_path = (
                getattr(self._config, "broker_socket", None)
                or default_socket_path()
            )
            client = BrokerClient(socket_path)
            now_ms = int(time.time() * 1000)
            from_ms = now_ms - int(hours * 3600 * 1000)
            account_id = None
            try:
                account_id = self._resolve_broker_account_id()
            except Exception as exc:  # noqa: BLE001 — fail-closed
                logger.warning(
                    "startup exit reconcile: broker account id unresolved "
                    "(%r) — reconcile SKIPPED (no cross-account pulls)",
                    exc,
                )
                return []
            if not account_id:
                # Fail-closed: an UNRESOLVED account id must never reach
                # ``deals_history`` — a None account_id makes the broker
                # fall back to its default/primary account (cross-account
                # pull). Treat "resolved to None" exactly like the
                # exception path above: loud, non-fatal, and SKIPPED.
                logger.warning(
                    "startup exit reconcile: broker account id unresolved "
                    "(None) — reconcile SKIPPED (no cross-account pulls)",
                )
                return []
            reply = client.deals_history(
                from_ms, now_ms, account_id=account_id,
            )
            deals = reply.get("deals") if isinstance(reply, dict) else None
            return list(deals) if isinstance(deals, list) else []
        except Exception as exc:  # noqa: BLE001 — never into startup
            logger.warning(
                "startup exit reconcile: deal-history pull failed (non-fatal): %r",
                exc,
            )
            return []

    def _startup_reconcile_exits(
        self, *, broker_open_positions: dict[str, object] | None = None,
    ) -> dict:
        """Recover exits that happened while the roster was DOWN.

        Card 1eb3a391: the production startup path now calls the exit
        ledger's startup reconcile over the broker's deal history, so a
        close that happened while this process was not running lands as a
        close row WITH realised P&L and (with a tracked risk denominator)
        a non-null ``outcome_r`` — the R multiple was structurally
        unreachable before this wiring.

        The reconcile is exactly-once (the emitter's ``close:<position_id>``
        row-key set), so re-running it never duplicates a row. Failures
        are LOUD and never fatal — startup continues.
        """
        blend_runner = getattr(self, "_blend_runner", None)
        if blend_runner is None:
            return {"reconcile_skipped": "no blend runner attached"}
        if not hasattr(blend_runner, "reconcile_exits_from_deals"):
            return {"reconcile_skipped": "blend runner has no reconcile seam"}
        try:
            deals = self._pull_startup_deals()
            if not deals:
                return {"reconcile_skipped": "no deals served in window"}
            summary = blend_runner.reconcile_exits_from_deals(
                deals, broker_open_positions=broker_open_positions,
            )
            logger.info(
                "startup exit reconcile: %s", summary,
            )
            return summary
        except Exception as exc:  # noqa: BLE001 — never into startup
            logger.error(
                "startup exit reconcile FAILED (non-fatal, startup continues): %r",
                exc,
            )
            return {"reconcile_error": repr(exc)}

    @staticmethod
    def _enforce_remediation_gate(live_mode: bool) -> None:
        """Enforce the remediation validation gate for live mode.

        Returns silently when:
          - ``live_mode`` is False (paper mode is always allowed); or
          - the flag file already exists; or
          - the flag is missing BUT the audit doc (source of truth) exists —
            in which case the flag is auto-recreated from the audit doc with
            a warning. This makes the forward test survivable across crashes,
            kill -9, OOM, or ``git clean``.

        Raises ``RuntimeError`` only when ``live_mode`` is True AND both the
        flag and the audit doc are missing.
        """
        if not live_mode:
            return
        if os.path.exists(_REMEDIATION_VALIDATED_FLAG):
            return
        if os.path.exists(_REMEDIATION_AUDIT_DOC):
            logger.warning(
                "remediation_validated.flag missing but audit doc exists "
                "(%s) — auto-recreating flag. This is expected after "
                "crashes, kill -9, OOM, or git clean.",
                _REMEDIATION_AUDIT_DOC,
            )
            _flag_content = (
                f"auto-recreated {time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
                f"source: {_REMEDIATION_AUDIT_DOC}\n"
                f"reason: flag was missing on startup; audit doc is "
                f"source of truth.\n"
            )
            os.makedirs(os.path.dirname(_REMEDIATION_VALIDATED_FLAG), exist_ok=True)
            with open(_REMEDIATION_VALIDATED_FLAG, "w") as f:
                f.write(_flag_content)
            return
        raise RuntimeError(
            "Refusing to start in live mode: remediation not validated (flag and audit doc both missing)"
        )

    def stop(self):
        # Card 5e9afde7 (b): run the FULL teardown for self-stopped engines
        # (rotation / circuit-breaker set _running=False from the health
        # monitor thread to avoid the self-join deadlock and rely on the
        # LAUNCHER to call stop() here — bar finalization + the final
        # engine_running=False heartbeat must still happen). Never-started
        # engines and double stops remain no-ops via the flags below.
        # getattr defaults keep bare ``__new__`` fixtures (sigterm-seam
        # tests) on the previous contract: a not-running engine no-ops.
        stopped = getattr(self, "_stopped", False)
        ever_started = getattr(self, "_ever_started", self._running)
        if stopped or not ever_started:
            return
        self._stopped = True
        self._running = False
        self._stop_health_monitor.set()

        # Card a41fe19f: stop the stale-order check thread (best-effort,
        # same shape as the health monitor).
        self._stop_stale_order_check_thread()

        if self._health_monitor_thread is not None:
            self._health_monitor_thread.join(timeout=10.0)
            self._health_monitor_thread = None

        with self._lock:
            for key in list(self._current_bar.keys()):
                self._finalize_and_store_bar(key)

        if self._collector is not None:
            try:
                self._collector.stop()
            except Exception as exc:
                logger.error("collector stop failed: %s", type(exc).__name__)
            self._collector = None

        if self._market_feed:
            self._market_feed.stop()

        # Write final heartbeat with engine_running=false (clean shutdown signal)
        self._write_heartbeat()

        self._update_health()
        stats = self._paper_trader.get_stats() if self._paper_trader else None
        if stats:
            logger.info(
                "Forward test stopped: balance=%.2f trades=%d pnl=%.2f errors=%d reconnects=%d",
                stats.current_balance,
                stats.trades_executed,
                stats.current_balance - stats.starting_balance,
                self._health.evaluation_errors,
                self._health.reconnection_attempts,
            )

    def _sync_live_balance(self) -> None:
        """Fetch live balance from cTrader and sync to RiskGuard + PaperTrader.

        Implements the two-balance model (Owner, Jul 2026):
        - current_balance → live cTrader balance (position sizing, risk checks)
        - starting_balance → $10K prop-firm baseline (DD%, daily stop)

        Called once after feed connects and periodically from the health loop.
        """
        if not isinstance(self._market_feed, OpenApiSpotFeed):
            return
        try:
            from .account_state import get_balance

            live_balance = get_balance(
                self._market_feed.connection,
                self._market_feed.ctid_account_id,
                timeout=5.0,
            )
            if live_balance is not None:
                self._apply_live_balance(float(live_balance))
            else:
                logger.warning("[Balance Sync] cTrader returned None balance — using starting balance")
        except Exception as exc:
            logger.warning("[Balance Sync] Failed to fetch live balance: %s", exc)

    def _sync_broker_balance(self) -> None:
        """Card 051109bb: broker-mode balance sync via the feed's sanctioned
        read-only `account` IPC accessor (BrokerSpotFeed.account_balance).

        Applies the SAME two-balance model as _sync_live_balance:
        current_balance ← live broker balance; starting_balance (prop-firm
        DD baseline) untouched. Fail-soft: any failure logs a loud named
        warning and startup continues on the starting balance — never a
        naive enable that dereferences .connection/.ctid_account_id on
        BrokerSpotFeed. Runs ONCE at startup (same cadence as the OpenApi
        path); periodic re-sync remains the health loop's OpenApi concern.
        """
        try:
            live_balance = self._market_feed.account_balance(timeout_s=15.0)
            if live_balance is None:
                logger.warning(
                    "[Balance Sync] broker `account` IPC returned no balance "
                    "(not connected or unanswered) — using starting balance"
                )
                return
            self._apply_live_balance(float(live_balance))
        except Exception as exc:
            logger.warning(
                "[Balance Sync] broker-mode balance fetch failed: %s", exc
            )

    def _apply_live_balance(self, live_balance: float) -> None:
        """Two-balance model application, shared by both balance paths:
        current_balance ← live; starting_balance untouched."""
        self._live_balance = live_balance
        # Update RiskGuard current balance (starting_balance stays at prop-firm baseline)
        if self._paper_trader and hasattr(self._paper_trader, "_risk_guard"):
            rg = self._paper_trader._risk_guard
            rg.update_balance(live_balance)
            # Reset daily_start_balance on new trading day (not just first-ever sync).
            # The old condition (_daily_trade_count == 0 AND _total_trades == 0) only
            # fired once ever; after any trade, mid-day restarts loaded a stale
            # daily_start_balance from the state file, causing daily P&L drift.
            today = rg._current_trading_day()
            if rg._current_day != today:
                if rg._current_day is not None:
                    rg._record_daily_stats()
                rg._current_day = today
                rg._daily_start_balance = live_balance
                rg._daily_trade_count = 0
                rg._save_state()
                logger.info(
                    "[Balance Sync] New trading day: daily_start_balance reset to $%.2f",
                    live_balance,
                )
            dd_pct = rg.current_drawdown_pct * 100
            logger.info(
                "[Balance Sync] RiskGuard synced: live=$%.2f starting=$%.2f dd_from_start=%.2f%%",
                live_balance,
                rg._starting_balance,
                dd_pct,
            )

        # Update PaperTrader internal balance
        if self._paper_trader:
            self._paper_trader._current_balance = live_balance

    def register_callback(self, event: str, callback: Callable):
        self._callbacks.append((event, callback))

    def _validate_credentials(self) -> bool:
        """Credential gate for engine start.

        RULE #2 (card a5f8db22; owner ruling 2026-11-18 16:12Z, card
        c95c4d22): the canonical ``data/.credentials`` store is the single
        credential source. OpenAPI (default) transport requires only the
        store's OAuth fields — client_id/client_secret/access_token plus
        account_id — and must NOT require legacy username/password env
        vars (CTRADER_ACCOUNT/CTRADER_PASSWORD). Username/password checks
        apply only to the deprecated FIX feed path.
        """
        use_fix = getattr(self._config, "use_fix_feed", False)
        if use_fix:
            # Deprecated FIX path: quote credentials from env remain the
            # transport's own auth surface (username/password required).
            # NOTE (card b9756d79, rin r1 c95c4d22): host sourcing differs
            # by design — this branch takes host from _build_quote_credentials
            # (CTRADER_HOST env overlay over config.quote_host), while the
            # OpenAPI branch below validates self._config.quote_host
            # directly (no env overlay; the OpenAPI host is config-pinned).
            creds = self._build_quote_credentials()
            if not creds.host:
                logger.error("Credential validation: host is empty")
                return False
            if not creds.username:
                logger.error("Credential validation: username (CTRADER_ACCOUNT) is empty")
                return False
            if not creds.password:
                logger.error("Credential validation: password (CTRADER_PASSWORD) is empty")
                return False
            if not creds.sender_comp_id:
                logger.warning("Credential validation: sender_comp_id is empty — may cause FIX logon failure")
            return True

        # OpenAPI transport: validate against the canonical store fields.
        if not self._config.quote_host:
            logger.error("Credential validation: host is empty")
            return False
        missing = self._describe_missing_live_creds()
        if missing:
            logger.error(
                "Credential validation: missing canonical store fields "
                "(data/.credentials): %s",
                ", ".join(missing),
            )
            return False
        return True

    def _build_live_credentials(self) -> dict | None:
        """Build kwargs dict for the cTrader Open API spot feed."""
        try:
            store = _canonical_credential_store()
            # Sprint 024 (card 591cbfe6): inject the engine's KillSwitchManager
            # so the kill-switch re-arm in TokenLifecycle can dispatch to it
            # after ``auth_failure_threshold`` consecutive auth failures.
            lifecycle = TokenLifecycle(
                store,
                kill_switch=getattr(self, "_kill_switch", None),
            )
            access_token = lifecycle.ensure_valid()
            creds = store.get()
        except Exception as exc:
            logger.error("Failed to load cTrader credentials: %s", exc)
            return None

        if not access_token:
            logger.error("cTrader access token is empty after credential load")
            return None

        # Store lifecycle on the engine so it persists for the engine's lifetime.
        self._token_lifecycle = lifecycle

        # Ownership chain: OpenApiSpotFeed holds lifecycle via self._token_lifecycle.
        # ForwardTestEngine holds it via self._token_lifecycle. CredentialStore is held
        # by lifecycle._store. Neither will be GC'd while the engine is alive.
        return {
            "ctid_account_id": creds.account_id,
            "client_id": creds.client_id,
            "client_secret": creds.client_secret,
            "access_token": access_token,
            "refresh_token": creds.refresh_token or None,
            "host": self._config.openapi_host,
            "port": self._config.openapi_port,
            "token_lifecycle": lifecycle,
        }

    # Canonical credential fields the live spot feed requires. Used by
    # ``_describe_missing_live_creds`` to build actionable error messages on
    # startup failures. RULE #2 (card a5f8db22): these come from the
    # canonical data/.credentials store — never from os.environ.
    _REQUIRED_LIVE_CRED_FIELDS = (
        "client_id",
        "client_secret",
        "access_token",
        "account_id",
    )

    def _describe_missing_live_creds(self) -> list[str]:
        """Return the subset of ``_REQUIRED_LIVE_CRED_FIELDS`` missing or
        empty in the canonical credential store (data/.credentials).

        RULE #2 (card a5f8db22): the store is the only credential source,
        so the fails-closed check inspects the store — not the process
        environment. An unreadable store (missing/corrupt/dual-source)
        reports every field as missing so the loud failure still fires.
        """
        try:
            creds = _canonical_credential_store().load()
        except Exception:  # noqa: BLE001 — any load failure = all fields missing
            return list(self._REQUIRED_LIVE_CRED_FIELDS)
        missing = []
        for field in self._REQUIRED_LIVE_CRED_FIELDS:
            value = getattr(creds, field, None)
            if field == "account_id":
                if not value:  # 0/None/"" all mean unset
                    missing.append(field)
            elif value is None or not str(value).strip():
                missing.append(field)
        return missing

    def _default_fill_single_symbol_strategies(self) -> list[str]:
        """Default-fill ``.symbols`` on symbol-less strategies (rin-r1
        MEDIUM-1) — called in ``_build_components`` BEFORE
        ``cTraderLiveAdapter`` construction.

        SINGLE-SYMBOL engines (``len(symbols) == 1``): a strategy without
        a truthy ``.symbols`` cannot be mispaired (exactly one symbol
        exists), so it is filled with that symbol — otherwise production
        launchers passing raw strategies (no ``.symbols`` declared)
        silently evaluated ZERO strategies under AC3-1 strict pairing.

        MULTI-SYMBOL engines: NO fill (fail-closed preserved — filling
        would reintroduce the mispair root). Symbol-less strategies keep
        zero adapters; the adapter constructor logs the ERROR and
        ``_evaluate_strategies`` warns once per strategy.

        Returns the names of strategies that were filled.
        """
        symbols = list(self._config.symbols or [])
        if len(symbols) != 1:
            return []
        only = symbols[0]
        filled: list[str] = []
        for strategy in self._strategies:
            if getattr(strategy, "symbols", None):
                continue
            try:
                strategy.symbols = [only]
            except AttributeError:
                # Read-only property / __slots__: keep fail-closed (no
                # adapter) rather than crash the build.
                logger.error(
                    "single-symbol engine (%s): cannot default-fill .symbols "
                    "on %r (read-only) — strategy stays unpaired (fail-closed)",
                    only, getattr(strategy, "name", strategy),
                )
                continue
            filled.append(str(getattr(strategy, "name", strategy)))
        if filled:
            logger.info(
                "single-symbol engine (%s): default-filled .symbols=%r for "
                "strategies without declared symbols: %s",
                only, [only], filled,
            )
        return filled

    def _build_components(self):
        cfg = self._config
        ftmo = self._ftmo_config or FTMOConfig()
        pos_cfg = self._position_config or PositionSizeConfig()

        # T4: lazily-resolved api_client wrapper.  If we build a live spot
        # feed we wrap it in cTraderAPIClient so ``PaperTrader.is_live_mode``
        # flips True and the ``OrderManager._wire_live_callbacks`` path is
        # triggered.
        api_client = None
        if cfg.live_mode and getattr(cfg, "broker_feed", False):
            # Card 627d8c9f: broker transport owns the wire (RULE #1). The
            # direct OpenApiSpotFeed/cTraderAPIClient stack is intentionally
            # NOT constructed in broker mode — credentials are broker-
            # custodied and a second cTrader session is structurally
            # forbidden. _start_broker_feed() builds the only feed
            # (BrokerSpotFeed); orders ride broker IPC from there.
            logger.info(
                "broker_feed=True: direct OpenApiSpotFeed/cTraderAPIClient stack "
                "intentionally absent (credentials broker-custodied, RULE #1) — "
                "orders will ride BrokerSpotFeed via broker IPC"
            )
        elif cfg.live_mode:
            live_creds = self._build_live_credentials()
            if live_creds is None:
                # T5: Loud failure — instead of a silent early-return that
                # leaves the engine in a half-built state (``_paper_trader=None``
                # AND ``_market_feed=None``), raise a RuntimeError that lists
                # every missing canonical credential field. This makes "I
                # forgot to set the OpenAPI credentials" fail in 5 seconds
                # with an actionable message rather than after 15 minutes of
                # "no fills" warnings.
                missing = self._describe_missing_live_creds()
                msg = (
                    "live_mode=True but OpenAPI credentials are missing or invalid. "
                    "Canonical credential fields (data/.credentials): "
                    + ", ".join(self._REQUIRED_LIVE_CRED_FIELDS)
                    + "."
                )
                if missing:
                    msg += " Missing: " + ", ".join(missing) + "."
                msg += " If you intended paper mode, omit --live (or pass --paper-only)."
                logger.error(msg)
                raise RuntimeError(msg)

            self._market_feed = OpenApiSpotFeed(**live_creds)
            self._market_feed.validate_wiring()
            self._market_feed.set_kill_switch(self._kill_switch)
            from .execution_permission import ExecutionPermissionPolicy

            policy = ExecutionPermissionPolicy(kill_switch=self._kill_switch)
            self._market_feed.set_permission_policy(policy)
            api_client = cTraderAPIClient(**live_creds)
            api_client.set_permission_policy(policy)  # Phase 6: close defense-in-depth gap
            self._api_client = api_client
            logger.info("OpenApiSpotFeed + cTraderAPIClient constructed for live_mode")

        self._paper_trader = PaperTrader(
            # Card d3bf8456: carry the roster kill-switch decision into the
            # paper trader + risk guard so ALL three construction sites are
            # consistent (Ava council 2026-12-03 22:42Z).
            kill_switch_enforce=self._config.kill_switch_enforce,
            kill_switch_state_dir=self._config.kill_switch_state_dir,
            ftmo_config=ftmo,
            position_config=pos_cfg,
            starting_balance=cfg.starting_balance,
            api_client=api_client,
        )

        self._default_fill_single_symbol_strategies()
        self._live_adapter = cTraderLiveAdapter(
            paper_trader=self._paper_trader,
            strategies=self._strategies,
            symbols=cfg.symbols,
            # In live mode we return signals from the adapter and execute them
            # directly against the OpenApiSpotFeed so the engine controls real
            # order placement instead of relying on the paper-trader chain.
            blend_mode=self._blend_mode or cfg.live_mode,
        )

        strategy_names = "+".join(s.name for s in self._strategies)
        self._trade_logger = TradeLogger(
            log_dir=cfg.log_dir,
            strategy_name=strategy_names,
        )

        # Card 51f6e373 (D4): post-fill server-truth SL verification state.
        # Alerts share the watchdog ops stream (source=forward_test_engine);
        # overridable via env for tests/isolated runs.
        self._position_sl_alerts_path = Path(
            os.environ.get(
                "AYUMI_POSITION_SL_ALERTS",
                "data/ops/position_sl_watchdog_alerts.jsonl",
            )
        )
        self._post_fill_sl_verified: set[int] = set()
        self._post_fill_sl_lock = threading.Lock()

        self._paper_trader.register_callback("on_trade_executed", self._on_trade_executed)
        self._paper_trader.register_callback("on_position_closed", self._on_position_closed)

        # Position monitor — centralized lifecycle tracking
        self._position_monitor = PositionMonitor(
            order_manager=self._paper_trader._order_manager,
            risk_guard=self._paper_trader._risk_guard,
            kill_switch=self._kill_switch,
            # Sprint Task 1.5 (card a7b8e896): wire the live spot feed so
            # PositionMonitor.check_tp_levels can amend the broker SL/TP when
            # price crosses TP2/TP3 (ratcheting).  In paper mode the feed is
            # still constructed (no live creds required) but amend_sl_tp is
            # a no-op against the local PaperTrader so it's safe to wire.
            market_feed=self._market_feed,
            # Card 4083ac2d-...: forward the engine's slot_tracker so the
            # per-symbol at-risk cap is updated after each successful ratchet.
            slot_tracker=self._slot_tracker,
        )

        # Share kill switch with risk guard so circuit breaker uses
        # the same instance (avoids creating a new KillSwitchManager
        # that writes to production state from tests)
        self._paper_trader._risk_guard.set_kill_switch(self._kill_switch)

        # Scaled-exit ladder (card 7ca2d6d2): variant-lane activation is
        # config-gated (ForwardTestConfig.ladder_variant); the default
        # None leaves the F1-family baseline arm fully inert (AC3: no
        # live behavior change without certification).
        if self._config.ladder_variant is not None:
            self._setup_ladder()

    def _setup_ladder(self):
        """Build the ladder controller for the configured variant cell.

        Executors are injected when a broker surface exists; without one
        the controller still classifies close events + logs telemetry, but
        sends nothing (``_drive_one`` treats a None executor as send-failed
        → no state change, retry next tick). Reach gate runs SHADOW only
        (design §6.5): it observes entries and blocks nothing.
        """
        variant = self._config.ladder_variant
        configs = {"L1": L1_OWNER_CONFIG, "L2": L2_DEFAULT_CONFIG}
        if variant not in configs:
            raise ValueError(
                f"unknown ladder_variant {variant!r} — supported: {sorted(configs)}"
            )
        ladder_config: LadderConfig = configs[variant]
        # Card 42c968e7 (owner ruling 2026-12-01): rungs/percentages/far-TP
        # overridable per cell from the roster yaml. Validation is LadderConfig
        # itself — a bad override raises before the controller is built.
        if self._config.ladder_rungs:
            rungs = tuple(
                LadderRung(
                    trigger_r=float(r["trigger_r"]),
                    close_pct=float(r["close_pct"]),
                    sl_r=float(r.get("sl_r", 0.0)),
                )
                for r in self._config.ladder_rungs
            )
            far_tp = (
                float(self._config.ladder_far_tp_r)
                if self._config.ladder_far_tp_r is not None
                else ladder_config.far_tp_r
            )
            ladder_config = LadderConfig(
                name=ladder_config.name, rungs=rungs, far_tp_r=far_tp
            )
            logger.info(
                "ladder rung override applied for variant %s: %s far_tp_r=%s",
                variant,
                [(r.trigger_r, r.close_pct, r.sl_r) for r in rungs],
                far_tp,
            )

        def _slice_closer(position_id: str, volume: float,
                          symbol: str | None = None) -> bool:
            feed = getattr(self, "_market_feed", None)
            closer = getattr(feed, "close_position", None)
            if closer is None:
                return False
            sym = symbol
            if not sym:
                # d23d3180: symbol unknown (old-schema restore) — ONE
                # read-only positions() lookup for this pid.
                try:
                    for row in feed.reconcile_positions():
                        if str(row.get("position_id")) == str(position_id):
                            sym = row.get("symbol")
                            break
                except Exception:  # noqa: BLE001 — lookup failure retries next tick
                    logger.exception(
                        "ladder slice symbol lookup failed for %s", position_id
                    )
            if not sym:
                # Fail-closed loud: NEVER call close_position without a
                # symbol (the relay needs it to reach the position).
                logger.critical(
                    "ladder slice close for %s (%.4f): symbol UNKNOWN after "
                    "lookup — fail-closed, no close_position sent (will "
                    "retry next tick)",
                    position_id, volume,
                )
                return False
            try:
                return bool(closer(position_id, volume, symbol=sym))
            except Exception:  # noqa: BLE001 — a failed slice retries next tick
                logger.exception("ladder slice close failed for %s", position_id)
                return False

        # c25adf0c Rework 2: startup placeholder-symbol resolver. Built
        # lazily on first need; configured symbols come from the engine
        # config. A broken import/init disables resolution (fail-closed
        # as before) without touching startup.
        _resolver = None
        _resolver_broken = False

        def _get_resolver():
            nonlocal _resolver, _resolver_broken
            if _resolver is None and not _resolver_broken:
                try:
                    from adapters.ctrader.placeholder_symbol_resolver import (
                        PlaceholderSymbolResolver,
                    )

                    _resolver = PlaceholderSymbolResolver(
                        getattr(self, "_market_feed", None),
                        getattr(self._config, "symbols", None) or [],
                    )
                except Exception:  # noqa: BLE001 — resolver is an enhancer, never a startup blocker
                    logger.exception(
                        "placeholder-symbol resolver init failed — amend "
                        "stays fail-closed without it"
                    )
                    _resolver_broken = True
            return _resolver

        def _sl_amender(position_id: str, sl: float, tp: float) -> bool:
            feed = getattr(self, "_market_feed", None)
            amender = getattr(feed, "amend_sl_tp", None)
            if amender is None:
                return False
            # c25adf0c (d23d3180 pattern): the pid may be rehydrated — no
            # order event this run — so the feed has no tracked symbol.
            # Fallback chain (Rework 2 design, binding): ladder-state
            # symbol (real) → resolver cache → reconcile row (if real) →
            # resolver (placeholder row only). On empty/placeholder symbol
            # or lookup failure: fail closed LOUD, retry next tick.
            symbol: str | None = None
            direction = None
            _tracked = getattr(feed, "_tracked_positions", None)
            if isinstance(_tracked, dict):
                try:
                    _key = int(position_id)
                except (TypeError, ValueError):
                    _key = None
                if _key is not None:
                    entry = _tracked.get(_key) or {}
                    known = str(entry.get("symbol") or "").strip()
                    if known and not known.isdigit() \
                            and not known.upper().startswith("SYMBOL_"):
                        symbol = known
                        direction = entry.get("direction")
            if symbol is None:
                resolver = _get_resolver()
                if resolver is not None:
                    cached_symbol, cached_dir, cache_stale = resolver.cached(
                        position_id
                    )
                    if cached_symbol and not cache_stale:
                        symbol = cached_symbol
                        direction = cached_dir
            if symbol is None:
                try:
                    for row in (feed.reconcile_positions() or []):
                        if str(row.get("position_id")) == str(position_id):
                            row_sym = str(row.get("symbol") or "").strip()
                            if (row_sym and not row_sym.isdigit()
                                    and not row_sym.upper().startswith("SYMBOL_")):
                                symbol = row_sym
                                direction = row.get("direction")
                            elif row_sym:
                                # Placeholder row: honor any symbol_id flip
                                # a later reconcile observed for this pid.
                                resolver = _get_resolver()
                                if resolver is not None:
                                    try:
                                        resolver.invalidate(
                                            position_id,
                                            observed_symbol_id=row.get("symbol_id"),
                                            observed_symbol=row_sym or None,
                                        )
                                    except (TypeError, ValueError):
                                        pass
                            break
                except Exception:  # noqa: BLE001 — lookup failure retries next tick
                    logger.exception(
                        "ladder SL amend symbol lookup failed for %s", position_id
                    )
            if symbol is None:
                # Placeholder row and no cache entry → trigger the
                # resolver (bounded: once per pid per backoff window).
                resolver = _get_resolver()
                if resolver is not None:
                    try:
                        symbol = resolver.resolve(position_id)
                        if symbol and not direction:
                            _, direction, _stale = resolver.cached(position_id)
                    except Exception:  # noqa: BLE001 — resolution failure retries after backoff
                        logger.exception(
                            "placeholder-symbol resolution failed for %s",
                            position_id,
                        )
                        symbol = None
            if not symbol:
                logger.critical(
                    "ladder SL amend for %s (sl=%s tp=%s): symbol UNKNOWN "
                    "after lookup — fail-closed, no amend sent (will retry "
                    "next tick)",
                    position_id, sl, tp,
                )
                return False
            try:
                return bool(
                    amender(
                        position_id, sl, tp,
                        symbol=symbol, direction=direction,
                    )
                )
            except WrongSideSLRefused:
                # Card 0afb8779 r2 (Rin MEDIUM): typed refusal must reach
                # ladder.py's back-off branch — never swallow it here.
                raise
            except Exception:  # noqa: BLE001 — failed amend retries next tick
                logger.exception("ladder SL amend failed for %s", position_id)
                return False

        # Card 68254338 r2 (Rin M1): wire the read-only volume-truth
        # accessor so per-tick fill confirmation is operational in
        # production. Same sanctioned reconcile IPC class the startup
        # preflight uses (reconcile_positions / reconcile); volume is
        # returned in the SAME units as remaining_volume (lots — the
        # identical rows reconcile_volumes consumes). Raise/None-safe:
        # any failure returns None and the controller fails closed
        # (stay pending, no re-send).
        # One WARNING per position per outage (card 882bb953 AC2):
        # deduped while the outage lasts, cleared by the next valid read.
        unknown_volume_warned: dict[str, str] = {}

        def _live_position_volume(position_id: str) -> float | None:
            feed = getattr(self, "_market_feed", None)
            if feed is None:
                return None
            fn = getattr(feed, "reconcile_positions", None)
            if not callable(fn):
                fn = getattr(feed, "reconcile", None)
            if not callable(fn):
                return None
            try:
                rows = list(fn() or [])
            except Exception:  # noqa: BLE001 — feed down ⇒ fail-closed
                logger.warning(
                    "ladder live-volume read failed for %s (fail-closed)",
                    position_id,
                )
                return None
            matched_row = None
            for row in rows:
                row = row if not isinstance(row, dict) else SimpleNamespace(**row)
                if str(getattr(row, "position_id", "")) != str(position_id):
                    continue
                matched_row = row
                break
            if matched_row is not None:
                try:
                    volume = float(getattr(matched_row, "volume", 0.0) or 0.0)
                except (TypeError, ValueError):
                    return None
                unknown_volume_warned.pop(position_id, None)
                return volume
            # RCA 2026-12-03 (slice-verification failure, acct 46877902):
            # a SUCCESSFUL reconcile read that lacks the pid is broker
            # truth — the position is CLOSED broker-side (volume 0.0),
            # not "truth unavailable". Returning None here stranded
            # confirmed-closed positions in needs_verification forever
            # (fail-closed on a fact we demonstrably hold). Exceptions
            # above still return None (feed down ⇒ fail-closed).
            #
            # Card 882bb953 (card F): ONLY a read from a CONNECTED feed
            # is that truth. BrokerSpotFeed.reconcile_positions replies
            # [] while its IPC client is None (feed loss / pre-connect)
            # — a DISCONNECT reply, not a successful-empty. Serving 0.0
            # there made feed loss read as "closed broker-side
            # externally" and dropped live positions' exit management.
            # UNKNOWN ⇒ None (ladder fails closed: no leg cancelled, no
            # state dropped, no close row); broker truth resumes on the
            # next valid read after recovery, and the periodic readopt
            # sweep re-adopts anything already lost.
            if not rows:
                if self._classify_positions_read(feed, rows) is None:
                    if position_id not in unknown_volume_warned:
                        unknown_volume_warned[position_id] = "feed disconnected"
                        logger.warning(
                            "ladder live-volume read for %s is UNKNOWN "
                            "(feed disconnected, empty reply) — fail-closed: "
                            "no external-close verdict, exit management kept",
                            position_id,
                        )
                    return None
                conn = getattr(feed, "is_connected", True)
                if callable(conn):
                    try:
                        conn_ok = bool(conn())
                    except Exception:  # noqa: BLE001 — unknown conn state ⇒ UNKNOWN
                        conn_ok = False
                else:
                    conn_ok = bool(conn)
                if not conn_ok:
                    if position_id not in unknown_volume_warned:
                        unknown_volume_warned[position_id] = "feed not connected"
                        logger.warning(
                            "ladder live-volume read for %s is UNKNOWN (feed "
                            "reports not connected, empty reply) — fail-closed: "
                            "no external-close verdict, exit management kept",
                            position_id,
                        )
                    return None
            unknown_volume_warned.pop(position_id, None)
            return 0.0

        def _gate_row_reader(position_id: str) -> dict | None:
            feed = getattr(self, "_market_feed", None)
            if feed is None:
                return None
            fn = getattr(feed, "reconcile_positions", None)
            if not callable(fn):
                return None
            try:
                rows = list(fn() or [])
            except Exception:  # noqa: BLE001 — feed down ⇒ fail-closed
                logger.warning(
                    "ladder gate row read failed for %s (fail-closed)",
                    position_id,
                )
                return None
            for row in rows:
                if (isinstance(row, dict)
                        and str(row.get("position_id", "")) == str(position_id)):
                    return row
            return None

        self._ladder = LadderController(
            ladder_config,
            _slice_closer if self._config.ladder_executors_enabled else None,
            _sl_amender if self._config.ladder_executors_enabled else None,
            telemetry=self._ladder_telemetry,
            persist_hook=self._persist_ladder_state,
            positions_accessor=(
                _live_position_volume if self._config.ladder_executors_enabled else None
            ),
            # Card 1e954c2e (far-TP gate A): broker-truth row reader for the
            # deferred-position E2 recheck. Same sanctioned reconcile IPC
            # class the startup preflight / volume accessor use. Returns the
            # reconcile_positions row dict for the pid, or None (empty read,
            # missing row, feed down ⇒ E2-unknown, fail-closed).
            gate_row_reader=(
                _gate_row_reader if self._config.ladder_executors_enabled else None
            ),
        )
        self._reach_gate = ReachGateShadow()  # shadow: never gates (§6.5)
        # AC3: close-verdict rows carry per-rung attribution via the blend
        # runner's provider seam.
        _blend = getattr(self, "_blend_runner", None)
        if _blend is not None and hasattr(_blend, "set_ladder_attribution_provider"):
            _controller = self._ladder
            _blend.set_ladder_attribution_provider(
                lambda pid: (
                    _controller.rung_actions(pid) if _controller is not None else []
                )
            )
        # Card bdc30c8f: keep the ONE amend executor reachable for the
        # startup far-tp normalization pass (None when executors disabled).
        self._ladder_amend_executor = (
            _sl_amender if self._config.ladder_executors_enabled else None
        )
        # Card 1e954c2e: keep the gate row reader reachable for the
        # registration-time E2 evaluation (None when executors disabled).
        self._ladder_gate_row_reader = (
            _gate_row_reader if self._config.ladder_executors_enabled else None
        )
        self._restore_ladder_state()
        executors_mode = (
            "lazy-bound (activated when the broker feed attaches)"
            if self._config.ladder_executors_enabled
            else "none (classifying only — ladder_executors_enabled=false)"
        )
        logger.info(
            "Scaled-exit ladder enabled: variant=%s rungs=%s far_tp_r=%s "
            "(executors: %s)",
            variant,
            [(r.trigger_r, r.close_pct, r.sl_r) for r in ladder_config.rungs],
            ladder_config.far_tp_r,
            executors_mode,
        )

    def _ladder_state_path(self):
        """Ladder-state snapshot path — PER ACCOUNT (card 0d5597f6).

        Before this card the path was ``<RSI_V2_LIVE_ARTIFACTS_DIR or
        data/rsi_v2/live>/ladder_state.json`` — a SHARED file for every
        roster that shares the working directory, so slot-B restored
        slot-A's ladder snapshot (cross-account contamination) and slot-B
        (whose unit sets no artifacts dir) wrote into slot-A's tree.

        Now:
        * an explicit ``ladder_state_path`` in the roster config wins
          verbatim (operator pin);
        * an ``RSI_V2_LIVE_ARTIFACTS_DIR`` env pin wins verbatim (the
          deployment that owns the historic dir keeps its history
          readable — the legacy fallback);
        * otherwise the path is derived per account:
          ``data/rsi_v2/live/<account_scope>/ladder_state.json``.
        """
        import os
        from pathlib import Path
        explicit = self._config.ladder_state_path
        if explicit:
            return Path(explicit)
        base = (os.environ.get("RSI_V2_LIVE_ARTIFACTS_DIR") or "").strip()
        if base:
            return Path(base) / "ladder_state.json"
        scope = self._account_scope_key()
        if scope:
            return Path("data/rsi_v2/live") / scope / "ladder_state.json"
        return Path("data/rsi_v2/live/ladder_state.json")

    def _account_scope_key(self) -> str | None:
        """Resolve this engine's per-account artifact scope key.

        Card 0d5597f6. Resolution order: the roster config's ``account``
        (a slot alias or a numeric id), then the per-account unit's env
        ``AYUMI_ROSTER_ACCOUNT``. A slot alias resolves to the real id via
        the gitignored local config; an unresolvable alias degrades to the
        sanitized alias token — still per-account unique, never shared.
        Mirrors the launcher-side resolution in
        ``run_wave5_paper_demo.attach_live_blend_runner`` so both sides
        pick the SAME account scope.
        """
        import os
        import re as _re
        from pathlib import Path as _Path

        raw = str(getattr(self._config, "account", "") or "").strip()
        if not raw:
            raw = (os.environ.get("AYUMI_ROSTER_ACCOUNT") or "").strip()
        if not raw:
            return None
        if raw.upper().startswith("ACCT_SLOT_"):
            token = raw.upper()
            try:
                from forex_bot.slot_accounts import resolve_account

                root = _Path(__file__).resolve().parents[4]
                resolved = str(resolve_account(root, token) or "").strip()
            except Exception as exc:  # noqa: BLE001 — fail-closed, loud
                logger.warning(
                    "slot alias %s unresolved for the ladder-state scope (%r) "
                    "— scope key falls back to the alias token (card 0d5597f6)",
                    token, exc,
                )
                resolved = ""
            raw = resolved or token
        if not _re.fullmatch(r"[A-Za-z0-9_-]+", raw):
            return None
        return raw

    def _persist_ladder_state(self):
        """Snapshot ladder states for restart idempotency (safety-b).
        Atomic write; failures logged, never raised. Skipped under pytest
        (the workspace data/ guard forbids test writes; persistence is a
        production-runtime concern)."""
        import json
        import os
        import tempfile
        if "PYTEST_CURRENT_TEST" in os.environ:
            return
        controller = self._ladder
        if controller is None:
            return
        path = self._ladder_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Card 201f3f93 (persist race fix): a FIXED shared tmp name let two
        # concurrent writers collide — one writer's os.replace saw a tmp
        # already renamed away by the other (FileNotFoundError) and the
        # pending flag was silently lost on disk. Unique mkstemp tmp per
        # write, atomic os.replace, tmp unlinked on any failure.
        fd, tmp = tempfile.mkstemp(
            dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"snapshots": controller.snapshot()}, fh)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _restore_ladder_state(self):
        """Restore ladder states saved by a previous process (safety-b:
        never re-fire a rung after a roster restart). The live broker
        volume reconciles remaining_volume at the preflight reconcile."""
        import json
        controller = self._ladder
        if controller is None:
            return
        path = self._ladder_state_path()
        if not path.exists():
            return
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            controller.restore(data.get("snapshots", []), live_volumes={})
        except Exception:  # noqa: BLE001 — a corrupt snapshot must not kill startup
            logger.exception("ladder state restore failed — starting fresh")

    def _ladder_telemetry(self, row: dict):
        """R4 zero-tolerance seam telemetry (design §4.2/§7): every close
        classification and ladder action lands in the ops log stream."""
        logger.info("[LADDER] %s", row)

    def _register_ladder_position(self, result):
        """Register a freshly filled position with the ladder controller
        (risk_dist = |entry − SL| in price units, design §2.3 R math)."""
        controller = self._ladder
        if controller is None:
            return
        position = getattr(result, "position", None)
        if position is None:
            return
        entry = float(getattr(position, "entry_price", 0.0) or 0.0)
        sl = getattr(position, "stop_loss", None)
        volume = float(getattr(position, "volume", 0.0) or 0.0)
        direction = getattr(position, "direction", None)
        side = getattr(direction, "value", None) or str(direction or "")
        side = side.lower()
        if entry <= 0 or volume <= 0 or sl is None or side not in ("long", "short"):
            logger.warning(
                "ladder: cannot register position %s (entry=%s sl=%s side=%s "
                "volume=%s) — falls back to F1 exit geometry",
                getattr(position, "position_id", "?"), entry, sl, side, volume,
            )
            return
        risk_dist = abs(entry - float(sl))
        if risk_dist <= 0:
            logger.warning(
                "ladder: zero risk distance for position %s — falls back "
                "to F1 exit geometry", getattr(position, "position_id", "?"),
            )
            return
        try:
            controller.register(
                str(getattr(position, "position_id", "")), entry, risk_dist,
                side, volume,
                symbol=getattr(position, "symbol", None),
            )
        except TypeError:
            # legacy controller register() without the symbol kwarg
            controller.register(
                str(getattr(position, "position_id", "")), entry, risk_dist,
                side, volume,
            )

    def _seed_ladder_reconcile_identity(self, position_id, position) -> None:
        """Seed broker absence reconciliation for every managed ladder leg."""
        feed = getattr(self, "_market_feed", None)
        track = getattr(feed, "track_position_for_reconcile", None)
        if track is None:
            return
        try:
            track(
                int(position_id),
                symbol=getattr(position, "symbol", None),
                entry_price=getattr(position, "entry_price", None),
                direction=getattr(position, "direction", None),
            )
        except (TypeError, ValueError):
            logger.warning("ladder: cannot seed reconcile identity for %r", position_id)

    @staticmethod
    def evaluate_ladder_prearm(
        *, reconcile_ok, seeded_count, dispatch_count, relocation_count,
        positions_read=None,
    ):
        """Card 8244b118 (far-TP gate C): evaluate pre-arm conditions.

        ALL must hold for the ladder variant to run this session:
          1. reconcile_positions read succeeded (non-error; a disconnect
             reply or IPC exception is NOT a success — card d27e80e2).
          2. when positions were seeded, 'ladder entry TP relocated' wire
             evidence exists for ALL
             current-session variant-lane dispatches (a resumed/re-started
             session that dispatched without relocation evidence must not
             arm the ladder).
             A successful reconcile with zero seeded positions is a flat book,
             not a failed smoke.
        Returns the list of failed-condition descriptions (empty = PASS).
        """
        failed = []
        if not reconcile_ok:
            failed.append(
                "reconcile_positions read failed (error/disconnect reply)"
            )
        elif positions_read is not EMPTY_POSITIONS and seeded_count == 0:
            failed.append(
                "broker positions returned but none were seeded "
                "(fail closed; not a flat book)"
            )
        if seeded_count > 0 and (relocation_count < dispatch_count or (
            dispatch_count > 0 and relocation_count == 0
        )):
            failed.append(
                "missing 'ladder entry TP relocated' wire evidence for "
                f"current-session dispatches "
                f"({relocation_count}/{dispatch_count})"
            )
        return failed

    def _run_ladder_prearm_smoke(self):
        """Card 8244b118 (far-TP gate C): startup pre-arm smoke (R3).

        Read-only: one typed reconcile_positions read through the REAL feed
        accessor (existing IPC only), the startup seed count recorded by
        _seed_existing_positions, and the per-session wire-evidence
        counters. ANY failed condition tears down the just-built ladder
        controller (still before _running=True, so no tick has observed
        it) and logs a LOUD startup line naming the failed conditions;
        the session then runs with the ladder variant disabled (_ladder is
        None → _live_entry_tp falls back to take_profit_1, no rung/slice/
        SL-amend machinery is ever registered). Never silently manage.
        Gate A interplay: with C passing, nothing changes for the per-trade
        gate; with C failing, the variant is absent entirely, so gate A has
        nothing to govern — the disable is strictly more conservative.
        """
        read = self._read_positions_typed(self._market_feed)
        failed = self.evaluate_ladder_prearm(
            reconcile_ok=read is not None,
            seeded_count=getattr(self._health, "seeded_positions", 0),
            dispatch_count=getattr(self, "_ladder_session_dispatches", 0),
            relocation_count=getattr(self, "_ladder_session_relocations", 0),
            positions_read=read,
        )
        if failed:
            self._ladder_session_disabled = True
            self._ladder = None
            logger.error(
                "FAR-TP GATE C: ladder variant %s DISABLED for this session — "
                "pre-arm smoke FAILED: %s",
                self._config.ladder_variant,
                "; ".join(failed),
            )
        else:
            self._ladder_session_disabled = False
            if read is EMPTY_POSITIONS:
                logger.info(
                    "FAR-TP GATE C: flat book at startup — ladder variant %s "
                    "enabled for this session; per-trade gate A governs",
                    self._config.ladder_variant,
                )
            else:
                logger.info(
                    "far-TP gate C: pre-arm smoke PASSED — ladder variant %s "
                    "enabled for this session",
                    self._config.ladder_variant,
                )

    def _live_entry_tp(self, signal):
        """Card 5ffe2472 C3: entry inline TP level (NEW entries only).

        Default (``ladder_variant`` unset): ``signal.take_profit_1`` —
        byte-identical to the pre-C3 behavior (inert by default). When
        ``ladder_variant`` is set, ``take_profit_1`` is tp1_rr×risk = +1R,
        the SAME level as ladder rung 1, so the broker TP fills
        server-side and always wins the race against the tick-polled rung
        check. The TP instead goes at the ladder far_tp level
        (``price_at_r(entry, risk_dist, side, far_tp_r)``).

        Fail-safe: the far_tp is computed only when entry + SL give a
        positive risk distance and the side is known; otherwise (and on
        any error) it falls back to ``take_profit_1``. Never touches
        existing open positions/orders — this runs only on the new-entry
        dispatch path.
        """
        tp1 = signal.take_profit_1 if signal.take_profit_1 else None
        if getattr(self._config, "ladder_variant", None) is None:
            return tp1
        # Card 8244b118 (far-TP gate C): per-session wire-evidence counters.
        # Every variant-lane dispatch increments the dispatch counter; each
        # successful relocation log line increments the relocation counter.
        # The pre-arm smoke (start seam) requires relocation evidence for ALL
        # current-session dispatches before the variant stays enabled.
        self._ladder_session_dispatches = (
            getattr(self, "_ladder_session_dispatches", 0) + 1
        )
        controller = getattr(self, "_ladder", None)
        if controller is None:
            return tp1
        try:
            entry = float(getattr(signal, "entry_price", 0.0) or 0.0)
            sl = getattr(signal, "stop_loss", None)
            if entry <= 0 or sl is None or float(sl) <= 0:
                return tp1
            risk_dist = abs(entry - float(sl))
            if risk_dist <= 0:
                return tp1
            # The wire TP is the strategy-owned target, not a ladder preset.
            target_r = (abs(float(tp1) - entry) / risk_dist
                        if tp1 is not None else controller.config.far_tp_r)
            if target_r <= 0:
                return tp1
            direction = getattr(signal, "direction", None)
            side = (getattr(direction, "value", None) or str(direction or "")).lower()
            if side not in ("long", "short"):
                return tp1
            far_tp = price_at_r(entry, risk_dist, side, target_r)
            # Card 8244b118 (far-TP gate C): wire-evidence counter — this log
            # line IS the 'ladder entry TP relocated' evidence the pre-arm
            # smoke checks for current-session dispatches.
            self._ladder_session_relocations = (
                getattr(self, "_ladder_session_relocations", 0) + 1
            )
            logger.info(
                "ladder entry TP relocated: tp1=%.5f -> far_tp=%.5f (far_tp_r=%s)",
                float(tp1) if tp1 is not None else 0.0,
                far_tp,
                controller.config.far_tp_r,
            )
            return far_tp
        except Exception:  # noqa: BLE001 — TP selection must never block dispatch
            logger.exception(
                "ladder entry-TP relocation failed — falling back to take_profit_1"
            )
            return tp1

    def _evaluate_ladder_gate(
        self, signal, position_id, wire_tp=None,
        snapshot_tp=None, snapshot_symbol=None,
    ):
        """Card 1e954c2e (far-TP gate A): per-trade E1+E2+E3 evidence.

        Evaluates, for THIS position_id, whether the far-TP state actually
        reached the broker before the ladder may manage it (design:
        ayumi-far-tp-reachability-evidence-design.md, Option A):

        E1 (wire evidence): the dispatched wire TP (the same value that
        lands in the ledger fill row ``tp_price`` per card 87a0d80a, and
        the 'ladder entry TP relocated' dispatch log) equals far_tp within
        ``0.5 × risk_dist``. Missing/unparsable wire TP ⇒ E1-unknown.
        E2 (server truth): the reconcile_positions row for this pid shows
        broker TP within the same tolerance. Empty read, missing row,
        ``SYMBOL_<id>`` placeholder (a1407a58) or non-numeric TP ⇒
        E2-unknown, fail-closed. Option B per-symbol gating stays
        PAPER-ONLY by design.
        E3 (geometry): entry + SL present so rung levels are computable.

        ``snapshot_tp``/``snapshot_symbol`` (rehydrate branch) substitute
        the startup preflight row for the live reconcile read.

        Returns ``(granted, reason, far_tp, e2_clean_reads)``. Never
        raises — evidence gathering must never break order dispatch.
        """
        controller = self._ladder
        try:
            entry = float(getattr(signal, "entry_price", 0.0) or 0.0)
            sl = getattr(signal, "stop_loss", None)
            direction = getattr(signal, "direction", None)
            side = (
                getattr(direction, "value", None) or str(direction or "")
            ).lower()
            if entry <= 0 or sl is None or float(sl) <= 0 or side not in (
                "long", "short"
            ):
                return (False, "sl_missing", None, 0)  # E3: geometry
            risk_dist = abs(entry - float(sl))
            if risk_dist <= 0:
                return (False, "sl_missing", None, 0)  # E3: geometry
            # Card 75ed54f7: take_profit_1 must EXIST on the signal-like
            # namespace. The periodic read-opt sweep used to build one
            # WITHOUT the field, and this direct dereference raised
            # AttributeError — which the generic except below swallowed
            # into a "gate_error" DEFERRED, so the defect ran silently
            # for hours. A MISSING field is now its own loud, specific
            # DEFERRED (never a GRANTED); a field that is present but
            # None keeps the far_tp_r fallback (rehydrate semantics
            # unchanged).
            if not hasattr(signal, "take_profit_1"):
                logger.warning(
                    "ladder gate: position %s has NO take_profit_1 on the "
                    "signal-like namespace — fail-closed DEFERRED "
                    "(missing take_profit_1)",
                    position_id,
                )
                return (False, "take_profit_1_missing", None, 0)
            tp1_raw = getattr(signal, "take_profit_1", None)
            try:
                tp1 = float(tp1_raw) if tp1_raw is not None else None
            except (TypeError, ValueError):
                logger.warning(
                    "ladder gate: position %s has an unreadable "
                    "take_profit_1 (%r) — fail-closed DEFERRED "
                    "(invalid take_profit_1)",
                    position_id, tp1_raw,
                )
                return (False, "take_profit_1_invalid", None, 0)
            target_r = (
                abs(tp1 - entry) / risk_dist
                if tp1 is not None
                else controller.config.far_tp_r
            )
            far_tp = price_at_r(entry, risk_dist, side, target_r)
            tolerance = 0.5 * risk_dist

            # E1 — wire evidence (dispatch log + ledger fill row source).
            e1_ok = False
            if wire_tp is not None:
                try:
                    e1_ok = abs(float(wire_tp) - far_tp) <= tolerance
                except (TypeError, ValueError):
                    e1_ok = False

            # E2 — server truth. Rehydrate: the preflight snapshot row;
            # live fills: one reconcile_positions read via the injected
            # reader (existing IPC surface only).
            e2_tp = snapshot_tp
            symbol = snapshot_symbol
            if e2_tp is None and symbol is None:
                reader = getattr(self, "_ladder_gate_row_reader", None)
                row = reader(str(position_id)) if callable(reader) else None
                if isinstance(row, dict):
                    e2_tp = row.get("take_profit")
                    symbol = row.get("symbol")
            if symbol is not None and str(symbol).startswith("SYMBOL_"):
                return (False, "e2_unknown_placeholder", far_tp, 0)
            try:
                e2_val = (
                    float(str(e2_tp).strip())
                    if e2_tp is not None else None
                )
            except (TypeError, ValueError):
                e2_val = None
            if e2_val is None:
                return (False, "e2_unknown", far_tp, 0)
            if abs(e2_val - far_tp) > tolerance:
                return (False, "e2_mismatch", far_tp, 0)
            if not e1_ok:
                # Rehydrate branch: no wire evidence exists for a
                # pre-restart fill. Clean E2 from the snapshot counts as
                # the FIRST clean recheck read; one live read promotes.
                if snapshot_tp is not None:
                    return (False, "e1_unknown_rehydrate", far_tp, 1)
                return (False, "e1_unknown", far_tp, 0)
            return (True, "granted", far_tp, 0)
        except Exception:  # noqa: BLE001 — never break dispatch
            logger.exception(
                "ladder gate evaluation failed for position %s — "
                "fail-closed DEFERRED",
                position_id,
            )
            return (False, "gate_error", None, 0)

    def _register_ladder_position_live(
        self, signal, position_id, filled_volume=None,
        wire_tp=None, gate_snapshot_tp=None, gate_snapshot_symbol=None,
    ):
        """Card 562710ed: register a LIVE-mode fill with the ladder.

        In live broker mode the paper trader is bypassed, so
        ``_on_trade_executed`` (the paper-mode registration seam) never
        fires and LadderController tracks zero live positions. This helper
        is called from each live FILLED branch, right alongside
        ``_register_blend_position_mapping``.

        Card 1e954c2e (far-TP gate A): before the ladder may MANAGE this
        position, the per-trade E1+E2+E3 gate is evaluated. Fail → the
        position is registered with ``ladder_managed=False`` (tracked but
        NOT managed — no slices, no SL amends) and a loud
        ``ladder gate: DEFERRED pid=… reason=…`` line; the controller's
        amortized E2 recheck promotes it after two consecutive clean
        broker-truth reads. ``wire_tp`` is the inline/amended TP the
        broker actually received (E1 source; None ⇒ E1-unknown).

        Geometry comes from the signal (entry_price / stop_loss / direction);
        volume prefers the broker-side filled volume and falls back to the
        signal volume. Guards mirror ``_register_ladder_position``: bad
        geometry logs the F1-fallback warning and returns — the position
        simply keeps F1 exit geometry. The whole body is wrapped defensively
        so a registration bug can never break order dispatch.
        """
        controller = self._ladder
        if controller is None:
            return
        try:
            try:
                pid_int = int(position_id)
            except (TypeError, ValueError):
                pid_int = 0
            # Mirror the blend mapping contract: only a real non-zero int
            # cTrader positionId (order.position_id) wires the ladder.
            if not isinstance(position_id, int) or isinstance(position_id, bool) or pid_int == 0:
                return
            entry = float(getattr(signal, "entry_price", 0.0) or 0.0)
            sl = getattr(signal, "stop_loss", None)
            raw_volume = (
                filled_volume
                if filled_volume is not None
                else getattr(signal, "volume", 0.0)
            )
            try:
                volume = float(raw_volume or 0.0)
            except (TypeError, ValueError):
                volume = 0.0
            direction = getattr(signal, "direction", None)
            side = getattr(direction, "value", None) or str(direction or "")
            side = side.lower()
            if entry <= 0 or volume <= 0 or sl is None or side not in ("long", "short"):
                logger.warning(
                    "ladder: cannot register position %s (entry=%s sl=%s side=%s "
                    "volume=%s) — falls back to F1 exit geometry",
                    pid_int, entry, sl, side, volume,
                )
                return
            risk_dist = abs(entry - float(sl))
            if risk_dist <= 0:
                logger.warning(
                    "ladder: zero risk distance for position %s — falls back "
                    "to F1 exit geometry", pid_int,
                )
                return
            try:
                # Card 1e954c2e (far-TP gate A): per-trade E1+E2+E3 evidence
                # before the ladder may manage this position. Fail-closed:
                # any missing/unknown evidence registers DEFERRED.
                granted, reason, far_tp, gate_reads = self._evaluate_ladder_gate(
                    signal, str(pid_int),
                    wire_tp=wire_tp,
                    snapshot_tp=gate_snapshot_tp,
                    snapshot_symbol=gate_snapshot_symbol,
                )
                ladder_managed = granted
                if granted:
                    logger.info(
                        "ladder gate: GRANTED pid=%s far_tp=%.5f wire_tp=%.5f "
                        "(E1 wire + E2 broker truth)",
                        pid_int, far_tp, float(wire_tp),
                    )
                else:
                    logger.warning(
                        "ladder gate: DEFERRED pid=%s reason=%s far_tp=%s "
                        "wire_tp=%s (fail-closed: tracked, not managed — "
                        "E2 recheck promotes after two clean reads)",
                        pid_int, reason, far_tp, wire_tp,
                    )
                # Card 75ed54f7: attribute-safe target_r derivation — the
                # signal-like namespace may lack take_profit_1 (the
                # read-opt sweep used to build one without it), so read it
                # defensively: a missing/unreadable field degrades to
                # None (the ladder default), never raises.
                tp1_raw = getattr(signal, "take_profit_1", None)
                try:
                    target_r = (
                        abs(float(tp1_raw) - entry) / risk_dist
                        if tp1_raw is not None else None
                    )
                except (TypeError, ValueError):
                    target_r = None
                controller.register(
                    str(pid_int), entry, risk_dist, side, volume,
                    symbol=getattr(signal, "symbol", None),
                    ladder_managed=ladder_managed,
                    gate_e2_clean_reads=gate_reads,
                    target_r=target_r,
                )
                # A fill event is not guaranteed for rehydrated/late-fill
                # positions.  Seed the broker adapter's reconcile identity so
                # two consecutive absent open-set reads can use the same
                # close-surfacing path as ordinary fills.
                feed = getattr(self, "_market_feed", None)
                track = getattr(feed, "track_position_for_reconcile", None)
                if track is not None:
                    track(
                        pid_int,
                        symbol=getattr(signal, "symbol", None),
                        entry_price=entry,
                        direction=side,
                    )
            except TypeError:
                # legacy controller register() without the symbol kwarg
                controller.register(str(pid_int), entry, risk_dist, side, volume)
        except Exception:  # noqa: BLE001 — registration must never break dispatch
            logger.exception(
                "ladder: live registration failed for position %s (non-fatal)",
                position_id,
            )

    def _rehydrate_startup_positions(self, positions):
        """Card 25059e0b-fbd0-4fb7-a71d-80ce0c480227: one READ-ONLY startup
        rehydration pass over OPEN broker positions.

        (a) blend: delegate to ``blend_runner.rehydrate_open_positions``
        so close paths can pop what the restart wiped.
        (b) ladder: register pre-restart geometry (entry/SL/side/volume)
        via the C1 seam ``_register_ladder_position_live`` — but ONLY for
        positions the ladder does not already manage (persisted snapshot
        restored), so a double rehydrate can never double-register or
        reset rung progress. Read-only IPC only; every per-position
        failure is logged and skipped.

        Card 051109bb: returns the number of positions NEWLY managed by
        the ladder controller after this pass (0 when the ladder is
        absent). Purely informational — never gates startup.
        """
        blend_runner = getattr(self, "_blend_runner", None)
        if blend_runner is not None:
            try:
                blend_runner.rehydrate_open_positions(positions)
            except Exception:  # noqa: BLE001 — blend side is non-fatal
                logger.exception("blend rehydrate_open_positions failed (non-fatal)")
        controller = self._ladder
        if controller is None:
            return 0
        registered_count = 0
        unmanaged: dict[str, str] = {}
        deferred: dict[str, str] = {}
        for pos in list(positions or []):
            try:
                pid_raw = getattr(pos, "position_id", None)
                if pid_raw is None or str(pid_raw) == "":
                    continue
                try:
                    pid_int = int(str(pid_raw))
                except (TypeError, ValueError):
                    logger.warning(
                        "rehydrate: non-numeric broker position id %r — ladder skipped",
                        pid_raw,
                    )
                    continue
                if pid_int == 0:
                    unmanaged[str(pid_raw)] = "invalid_position_id"
                    continue
                # Idempotency: already-managed positions (restored snapshot
                # or registered earlier in this pass) are never re-registered.
                if controller.is_managed(str(pid_int)):
                    self._seed_ladder_reconcile_identity(pid_int, pos)
                    state = controller.state(str(pid_int))
                    if state is not None and not state.ladder_managed:
                        deferred[str(pid_int)] = "gate_a_deferred"
                    continue
                entry = float(getattr(pos, "entry_price", 0.0) or 0.0)
                sl = getattr(pos, "stop_loss", None)
                volume = float(getattr(pos, "volume", 0.0) or 0.0)
                direction = getattr(pos, "direction", None)
                if direction is not None:
                    sl_val = float(sl) if sl is not None else 0.0
                    symbol = getattr(pos, "symbol", None)
                    if (entry <= 0 or volume <= 0 or sl_val <= 0
                            or not symbol or str(symbol).startswith("SYMBOL_")):
                        logger.warning(
                            "rehydrate: position %s is UNMANAGED — incomplete "
                            "geometry or unknown symbol",
                            pid_int,
                        )
                        unmanaged[str(pid_int)] = "incomplete_geometry_or_symbol"
                        continue
                    # Broker Position shape → signal-like namespace so the
                    # C1 seam does the geometry guards + registration.
                    signal_like = SimpleNamespace(
                        entry_price=entry,
                        stop_loss=sl_val,
                        direction=direction,
                        volume=volume,
                        symbol=symbol,
                        # Preserve the strategy's live TP as state.target_r;
                        # startup must not fall back to variant far_tp_r.
                        take_profit_1=getattr(pos, "take_profit", None),
                    )
                    self._register_ladder_position_live(
                        signal_like, pid_int, filled_volume=volume,
                        # Card 1e954c2e (far-TP gate A, R2 rehydrate seam):
                        # no wire evidence exists for a pre-restart fill —
                        # E2 comes from the startup preflight snapshot row;
                        # a clean snapshot TP seeds the recheck streak and
                        # one live clean read promotes (fail-closed).
                        wire_tp=None,
                        gate_snapshot_tp=getattr(pos, "take_profit", None),
                        gate_snapshot_symbol=getattr(pos, "symbol", None),
                    )
                    # Card 051109bb: count only if the controller now
                    # manages the id (registration itself may have
                    # failed non-fatally inside the seam).
                    if controller.is_managed(str(pid_int)):
                        registered_count += 1
                        state = controller.state(str(pid_int))
                        if state is not None and not state.ladder_managed:
                            deferred[str(pid_int)] = "gate_a_deferred"
                    else:
                        unmanaged[str(pid_int)] = "registration_rejected"
                else:
                    unmanaged[str(pid_int)] = "missing_direction"
            except Exception:  # noqa: BLE001 — registration must never break startup
                logger.exception(
                    "rehydrate: ladder registration failed for %r (non-fatal)",
                    getattr(pos, "position_id", None),
                )
                if pid_raw is not None:
                    unmanaged[str(pid_raw)] = "registration_exception"
        self._unmanaged_position_ids = unmanaged
        self._deferred_position_ids = deferred
        return registered_count

    def _periodic_readopt_ladder_positions(self) -> None:
        """Card 42efeb37 r1 F1: the periodic half of AC1 re-adoption.

        Every health-monitor diagnostic cycle runs ONE read-only
        full-coverage positions sweep (the sanctioned
        ``reconcile_positions`` IPC) through the existing C1 seam
        ``_register_ladder_position_live``, so a position whose ladder
        state was dropped MID-RUN (e.g. the 310447598 unknown-volume
        terminal-close seam) is re-adopted without waiting for a
        restart. Idempotent: already-managed positions are never
        re-registered or reset. Gate A stays fail-closed — the seam's
        E1+E2+E3 evaluation governs every re-adoption exactly as at
        startup; nothing is force-granted.

        Card 42efeb37 r1 F3: registration EXCEPTIONS and seam
        rejections are RETRYABLE, never terminal UNMANAGED facts. They
        are recorded in ``_retryable_registration_ids`` and retried on
        the next successful sweep (the id is still not managed, so the
        next cycle attempts it again). Only true invalid
        geometry/symbol is a terminal UNMANAGED label.

        Diagnostics are refreshed ONLY after a successful sweep: a
        failed ``reconcile_positions`` call leaves the previous
        UNMANAGED/DEFERRED sets untouched (fail-closed, never a
        silent clean bill).
        """
        controller = self._ladder
        if controller is None:
            return
        feed = getattr(self, "_market_feed", None)
        reconcile = getattr(feed, "reconcile_positions", None)
        if reconcile is None:
            return
        try:
            rows = reconcile() or []
        except Exception:  # noqa: BLE001 — the sweep never kills the health loop
            logger.exception(
                "readopt: reconcile_positions sweep failed (diagnostics "
                "unchanged, retry next cycle)"
            )
            return
        unmanaged: dict[str, str] = {}
        deferred: dict[str, str] = {}
        retryable: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            pid_raw = row.get("position_id")
            if pid_raw is None or str(pid_raw) == "":
                continue
            try:
                pid_int = int(str(pid_raw))
            except (TypeError, ValueError):
                logger.warning(
                    "readopt: non-numeric broker position id %r — skipped",
                    pid_raw,
                )
                continue
            if pid_int == 0:
                unmanaged[str(pid_raw)] = "invalid_position_id"
                continue
            if controller.is_managed(str(pid_int)):
                self._seed_ladder_reconcile_identity(pid_int, SimpleNamespace(
                    symbol=row.get("symbol"),
                    entry_price=row.get("entry_price"),
                    direction=row.get("direction"),
                ))
                state = controller.state(str(pid_int))
                if state is not None and not state.ladder_managed:
                    deferred[str(pid_int)] = "gate_a_deferred"
                continue
            entry = float(row.get("entry_price") or 0.0)
            sl = row.get("stop_loss")
            sl_val = float(sl) if sl is not None else 0.0
            volume = float(row.get("volume") or 0.0)
            symbol = row.get("symbol")
            direction = row.get("direction")
            if (entry <= 0 or volume <= 0 or sl_val <= 0
                    or not symbol or str(symbol).startswith("SYMBOL_")
                    or direction is None):
                # F3: true invalid geometry/symbol is TERMINAL — never
                # guessed, surfaced as UNMANAGED until it closes.
                logger.warning(
                    "readopt: position %s is UNMANAGED — incomplete "
                    "geometry or unknown symbol",
                    pid_int,
                )
                unmanaged[str(pid_int)] = "incomplete_geometry_or_symbol"
                continue
            signal_like = SimpleNamespace(
                entry_price=entry,
                stop_loss=sl_val,
                direction=direction,
                volume=volume,
                symbol=symbol,
                # Card 75ed54f7: the read-opt namespace must carry
                # take_profit_1 exactly like the rehydrate branch does.
                # The row's broker TP is already read as gate_snapshot_tp
                # below; carry the same value here so the field ALWAYS
                # EXISTS (None when the row has no TP) and the gate's
                # target_r derivation matches the rehydrate branch.
                take_profit_1=row.get("take_profit"),
            )
            try:
                self._register_ladder_position_live(
                    signal_like, pid_int, filled_volume=volume,
                    wire_tp=None,
                    gate_snapshot_tp=row.get("take_profit"),
                    gate_snapshot_symbol=symbol,
                )
            except Exception:  # noqa: BLE001 — F3: transient, retried next sweep
                logger.exception(
                    "readopt: registration raised for %s — RETRYABLE "
                    "(attempted again next successful sweep)",
                    pid_int,
                )
                retryable[str(pid_int)] = "registration_exception"
                continue
            if controller.is_managed(str(pid_int)):
                state = controller.state(str(pid_int))
                if state is not None and not state.ladder_managed:
                    deferred[str(pid_int)] = "gate_a_deferred"
            else:
                # F3: the seam declined to register despite a valid
                # row — treated as RETRYABLE, not a terminal fact.
                retryable[str(pid_int)] = "registration_rejected"
        self._unmanaged_position_ids = unmanaged
        self._deferred_position_ids = deferred
        self._retryable_registration_ids = retryable

    def _normalize_tracked_far_tp(self, positions: list) -> None:
        """Card bdc30c8f: startup far-TP normalization for ladder-tracked
        positions.

        After the rehydrate pass, every ladder-tracked position must carry
        the ladder's far_tp as its broker TP (P1: ONE TP at entry). A
        pre-restart entry TP (e.g. +1R) contradicts the ladder geometry, so
        for each tracked position the broker TP from the preflight rows
        (typed floats) is compared against the ladder's OWN far-tp target
        (``price_at_r(entry, risk_dist, side, config.far_tp_r)`` — reused,
        never re-derived, so the two can never disagree).

        Off-target → ONE TP-only amend through the EXISTING engine amend
        executor (SL passed unchanged = current broker SL).

        Tolerance (documented choice): ``0.5 × risk_dist`` (half an R).
        Broker prices are quantized to symbol digits and round-trip as
        strings, so an exact-equality skip would re-amend every restart;
        a TP within half an R of far_tp is behaviorally equivalent for the
        rung machinery, while real mismatches (entry TP +1R vs far_tp ≥3R)
        differ by ≥1R and always amend.

        Serialization per position: a pending slice close or pending SL
        amend for that pid defers normalization (INFO names the pid) — the
        existing rung machinery / next startup retries it. An amend
        rejection keeps the existing LOUD retry semantics — never silent.
        Never gates startup; per-position failures are logged and skipped.
        """
        controller = self._ladder
        if controller is None:
            return
        if not getattr(self._config, "ladder_executors_enabled", False):
            return
        amender = self._ladder_amend_executor
        if not callable(amender):
            return
        by_pid: dict[str, object] = {}
        for pos in list(positions or []):
            pid_raw = getattr(pos, "position_id", None)
            if pid_raw is not None and str(pid_raw) != "":
                by_pid[str(pid_raw)] = pos
        amended = at_target = deferred = 0
        for pid in controller.managed_ids():
            state = controller.state(pid)
            if state is None or state.risk_dist <= 0:
                deferred += 1
                logger.info(
                    "far-tp normalization: %s deferred — no usable ladder "
                    "geometry (risk_dist <= 0)",
                    pid,
                )
                continue
            if state.pending_slice is not None or state.pending_amend is not None:
                deferred += 1
                logger.info(
                    "far-tp normalization: %s deferred — slice close or SL "
                    "amend pending; retried by the rung machinery or the "
                    "next startup",
                    pid,
                )
                continue
            pos = by_pid.get(pid)
            if pos is None:
                deferred += 1
                logger.info(
                    "far-tp normalization: %s deferred — not in the "
                    "preflight positions snapshot",
                    pid,
                )
                continue
            try:
                broker_tp_raw = getattr(pos, "take_profit", None)
                broker_tp = (
                    float(broker_tp_raw) if broker_tp_raw is not None else 0.0
                )
                sl_raw = getattr(pos, "stop_loss", None)
                if sl_raw is None:
                    deferred += 1
                    logger.info(
                        "far-tp normalization: %s deferred — broker SL "
                        "unknown; refusing to amend TP without the "
                        "current SL (fail-closed)",
                        pid,
                    )
                    continue
                broker_sl = float(sl_raw)
            except (TypeError, ValueError):
                deferred += 1
                logger.warning(
                    "far-tp normalization: %s deferred — non-numeric "
                    "broker SL/TP in preflight row",
                    pid,
                )
                continue
            # Never derive a target from an ops-set/cap stop.  The server
            # stop must retain the strategy's own risk distance.
            expected_sl = (
                state.entry_price - state.risk_dist
                if state.side == "long"
                else state.entry_price + state.risk_dist
            )
            if abs(abs(state.entry_price - broker_sl) - state.risk_dist) > max(
                1e-9, state.risk_dist * 1e-6
            ):
                deferred += 1
                logger.info(
                    "far-tp normalization: %s deferred — server stop %.10g "
                    "differs from strategy stop distance %.10g (expected %.10g); "
                    "no target relocation",
                    pid, broker_sl, state.risk_dist, expected_sl,
                )
                continue
            if broker_tp_raw is None or broker_tp == 0.0:
                # Explicit case: no broker TP set at all (0/empty) still
                # amends to far_tp, but it is logged distinctly so an
                # operator can tell it apart from a genuine off-target TP.
                logger.info(
                    "far-tp normalization: %s — no broker TP set; "
                    "amending to far_tp",
                    pid,
                )
            # The target is strategy-owned state. Never relocate a live TP
            # to the variant config default when a persisted position carries
            # its own target; old snapshots without one are deferred rather
            # than silently moved to the fixed far target.
            if state.target_r is None:
                deferred += 1
                logger.warning(
                    "far-tp normalization: %s deferred — stored target_r "
                    "missing; refusing config-default TP relocation",
                    pid,
                )
                continue
            target = price_at_r(
                state.entry_price,
                state.risk_dist,
                state.side,
                state.target_r,
            )
            tolerance = 0.5 * state.risk_dist
            if abs(broker_tp - target) <= tolerance:
                at_target += 1
                continue
            ok = amender(pid, broker_sl, target)
            if ok:
                amended += 1
                logger.info(
                    "far-tp normalization: %s amended — broker TP %.10g → "
                    "far_tp %.10g (SL unchanged %.10g)",
                    pid, broker_tp, target, broker_sl,
                )
            else:
                # Existing loud retry semantics: the rung amend path logs
                # and retries; here a rejection is LOUD and retried at the
                # next startup. Never silent.
                deferred += 1
                logger.warning(
                    "far-tp normalization: %s amend REJECTED by broker "
                    "(tp %.10g → %.10g) — will retry at next startup",
                    pid, broker_tp, target,
                )
        logger.info(
            "far-tp normalization: %d amended, %d already-at-target, "
            "%d deferred",
            amended, at_target, deferred,
        )

    @staticmethod
    def _ladder_symbol_key(symbol) -> str:
        """Canonical comparison key for a symbol name.

        Case / separator insensitive so the tick symbol ('USDJPY',
        'EUR/USD', 'XAU_USD') and the REGISTERED position symbol compare
        equal regardless of the broker's naming style. Returns '' for an
        unknown symbol (never a match).
        """
        return "".join(ch for ch in str(symbol or "").upper() if ch.isalnum())

    def _ladder_on_tick(self, symbol_name: str, tick):
        """Per-tick ladder drive (sibling of PositionMonitor.check_tp_levels).
        Positions on symbols without a fresh quote are skipped (stale-fire
        guard, same contract as check_tp_levels).

        Card ae0fe149 — SYMBOL-SCOPED QUOTE ROUTING. The tick's bid/ask
        belong to ONE symbol and are only valid for positions registered
        on that symbol. The previous routing handed the same quote to
        EVERY ladder-managed position, so a USDJPY tick was priced onto a
        GBPUSD position: the rung trigger compared a foreign price
        against the position's own entry/SL and computed R against the
        wrong quote (implied fills near 3750.87 for USDJPY, 3655.25 for
        GBPUSD — r_multiple 34808..365099 instead of the real -0.2..+0.5).
        Only the matching symbol's positions receive the quote; a position
        whose registered symbol is UNKNOWN is skipped fail-closed (never
        priced off a foreign quote) and logged loudly, once per position.
        """
        controller = self._ladder
        if controller is None:
            return
        bid = getattr(tick, "bid", 0.0) or 0.0
        ask = getattr(tick, "ask", 0.0) or 0.0
        if bid <= 0 or ask <= 0:
            return
        tick_key = self._ladder_symbol_key(symbol_name)
        quotes = {}
        for pid in controller.managed_ids():
            state = controller.state(pid)
            pos_symbol = getattr(state, "symbol", None) if state is not None else None
            pos_key = self._ladder_symbol_key(pos_symbol)
            if not pos_key:
                # Unknown registered symbol: NO quote may be attributed
                # (fail-closed). Loud, once per position — never silent.
                logged = getattr(self, "_ladder_unknown_symbol_logged", None)
                if logged is None:
                    logged = set()
                    self._ladder_unknown_symbol_logged = logged
                if pid not in logged:
                    logged.add(pid)
                    logger.warning(
                        "ladder: position %s has NO registered symbol — its "
                        "rungs are NOT driven by any tick (fail-closed: a "
                        "foreign-symbol quote must never price this "
                        "position)",
                        pid,
                    )
                continue
            if pos_key != tick_key:
                continue  # foreign symbol — never priced off this quote
            quotes[pid] = (bid, ask)
        if quotes:
            controller.on_tick(quotes)

    def _wire_callbacks(self):
        if self._market_feed is None:
            return

        self._market_feed.on_tick(self._on_tick)

    def _start_market_feed(self) -> bool:
        cfg = self._config

        # CB3 (card b9f08e6f): broker-feed transport takes precedence —
        # engine rides broker IPC, never its own cTrader session.
        if getattr(cfg, "broker_feed", False):
            return self._start_broker_feed()

        # Use OpenAPI feed by default (FIX feed archived)
        use_fix = getattr(cfg, "use_fix_feed", False)
        if not use_fix:
            return self._start_openapi_feed()

        # multi-symbol routing — candidate for extraction if complexity grows
        subscribe_names = []
        for sym in cfg.symbols:
            symbol_key = sym.upper().replace("/", "")
            subscribe_name = self._resolve_feed_symbol_name(symbol_key)
            if subscribe_name is None:
                logger.error("Cannot resolve symbol %s for market data feed", sym)
                return False
            subscribe_names.append(subscribe_name)

        success = self._market_feed.start(auto_subscribe=subscribe_names)
        if success:
            logger.info("Market data feed connected for %s", cfg.symbols)
        return success

    def _resolve_feed_symbol_name(self, symbol_key: str) -> Optional[str]:
        name_to_id = self._market_feed.name_to_id if self._market_feed else {}
        feed_names = list(name_to_id.keys())

        slash_name = symbol_key[:3] + "/" + symbol_key[3:]
        no_slash_name = symbol_key

        for candidate in [slash_name, no_slash_name]:
            if candidate in feed_names:
                return candidate

        logger.warning(
            "Symbol %s not found in feed symbol map: %s",
            symbol_key,
            feed_names,
        )
        return None

    def _resolve_broker_account_id(self) -> int | None:
        """Resolve the roster's configured broker account (card 3ebc5f12).

        Source order: ``ForwardTestConfig.account``, then env
        ``AYUMI_ROSTER_ACCOUNT`` (set by the per-account unit). Slot
        alias tokens resolve through ``slot_accounts.resolve_account``
        against the repo root — a missing gitignored local config raises
        (caller fails closed, no primary fallback). Returns ``None``
        only when nothing is configured (legacy primary wire shape).
        """
        raw = getattr(self._config, "account", None)
        raw = str(raw).strip() if raw is not None else ""
        if not raw:
            raw = os.environ.get("AYUMI_ROSTER_ACCOUNT", "").strip()
        if not raw:
            return None
        if raw.upper().startswith("ACCT_SLOT_"):
            from forex_bot.slot_accounts import resolve_account

            repo_root = Path(__file__).resolve().parents[4]
            try:
                raw = resolve_account(repo_root, raw.upper())
            except (FileNotFoundError, ValueError) as exc:
                raise ValueError(
                    "roster account slot alias failed to resolve "
                    f"(fail-closed, card 3ebc5f12): {exc}") from exc
        try:
            return int(raw)
        except ValueError as exc:
            raise ValueError(
                "unsafe roster account id — must be a slot alias or "
                f"numeric id, got {raw!r} (card 3ebc5f12)") from exc

    def _start_broker_feed(self) -> bool:
        """Start the BrokerSpotFeed adapter (CB3, card b9f08e6f).

        Market data AND order routing ride the connection-broker IPC on
        THE single owned cTrader session (RULE #1). No OpenApiSpotFeed,
        no direct ``_api_client`` is constructed in this mode — a
        second cTrader connection is structurally impossible here.

        Card 627d8c9f: transport config wins. If a direct feed was
        pre-constructed (live-mode component build runs before broker
        routing engages), it is stopped and REPLACED with a fresh
        BrokerSpotFeed (kill switch, position monitor, tick callbacks
        re-wired) — a direct feed must never serve under
        ``broker_feed=True``. The success banner cites the actual feed
        class, and an ERROR is logged if the serving feed is not
        broker-routed.
        """
        from .broker_feed_adapter import BrokerSpotFeed

        if not getattr(self._market_feed, "broker_routed", False):
            if self._market_feed is not None:
                logger.warning(
                    "broker_feed=True but _market_feed is %s (direct, not "
                    "broker_routed) — stopping and replacing with "
                    "BrokerSpotFeed (card 627d8c9f)",
                    type(self._market_feed).__name__,
                )
                try:
                    self._market_feed.stop()
                except Exception as exc:
                    logger.warning("Error stopping replaced direct feed: %s", exc)
                self._market_feed = None
            socket_path = getattr(self._config, "broker_socket", None)
            # Card 3ebc5f12: resolve the configured account BEFORE the
            # feed exists. A configured-but-unresolvable id fails closed
            # here (loud, start False) — it must never fall through to
            # the broker default (primary).
            try:
                roster_account_id = self._resolve_broker_account_id()
            except ValueError as exc:
                logger.critical(
                    "broker_feed=True but the roster account could not be "
                    "resolved — refusing to start (fail-closed, card "
                    "3ebc5f12): %s", exc,
                )
                return False
            # Card 4ae2b460: fail closed when NO account is configured
            # anywhere. Subscribing with account_id=None silently routes
            # the feed + every order to the broker default (primary) —
            # the exact wrong-account hazard card 3ebc5f12's runner-side
            # regression gap let through live (19:58Z journal). The
            # primary roster must carry its own account env/drop-in.
            if roster_account_id is None:
                logger.critical(
                    "broker_feed=True but no roster account is configured "
                    "(ForwardTestConfig.account AND AYUMI_ROSTER_ACCOUNT "
                    "both empty) — refusing to start (fail-closed, card "
                    "4ae2b460): account_id=None would subscribe + route "
                    "orders to the broker default (primary account)")
                return False
            self._market_feed = BrokerSpotFeed(
                list(self._config.symbols or [self._config.symbol]),
                socket_path=socket_path,
                # Card 0b27abc1 r3: per-symbol wire scale from config.
                lot_sizes=getattr(self._config, "symbol_lot_sizes", None),
                # Card 3ebc5f12: per-account routing — subscribe + every
                # order route ride THIS id; the feed's binding guard
                # verifies accounts_held + connected before subscribing.
                account_id=roster_account_id,
            )
            self._market_feed.set_kill_switch(self._kill_switch)
            if self._position_monitor is not None:
                self._position_monitor.set_market_feed(self._market_feed)
            self._wire_callbacks()

        subscribe_names = [s.upper().replace("/", "") for s in self._config.symbols]
        success = self._market_feed.start(auto_subscribe=subscribe_names)
        if success:
            feed_class = type(self._market_feed).__name__
            logger.info("Broker feed connected via broker IPC for %s "
                        "(feed=%s, orders routed on THE broker session)",
                        self._config.symbols, feed_class)
            if self._ladder is not None:
                logger.info(
                    "ladder executors bound: slice_close=%s amend_sl_tp=%s "
                    "(feed=%s, enabled=%s)",
                    hasattr(self._market_feed, "close_position"),
                    hasattr(self._market_feed, "amend_sl_tp"),
                    feed_class,
                    self._config.ladder_executors_enabled,
                )
            if getattr(self._config, "account", None) is not None or (
                    os.environ.get("AYUMI_ROSTER_ACCOUNT", "").strip()):
                bound = getattr(self._market_feed, "account_id", None)
                if bound is None:
                    logger.critical(
                        "roster account configured but the started feed is "
                        "NOT account-bound — refusing (fail-closed, card "
                        "3ebc5f12); this would trade the broker default "
                        "(primary)")
                    try:
                        self._market_feed.stop()
                    except Exception:  # noqa: BLE001
                        pass
                    self._market_feed = None
                    return False
                logger.info(
                    "roster account binding active (card 3ebc5f12): "
                    "subscribe + orders route to account %s (verified "
                    "against accounts_held pre-subscribe; card 4ae2b460 "
                    "guard log)", bound)
            if not getattr(self._market_feed, "broker_routed", False):
                logger.error(
                    "broker_feed=True but started feed %s is NOT broker_routed "
                    "— RULE #1 at risk (card 627d8c9f)", feed_class)
            # Card df83a7e6 close-event seam: wire the live close path. The
            # paper_trader's on_position_closed callback (line ~1366) never
            # fires in live mode — broker-side SL/TP closes reach the engine
            # ONLY through the feed's close-class surfacing / reconcile
            # sweep. register_callback is idempotent per feed instance.
            self._market_feed.register_callback(
                "on_position_closed", self._on_broker_position_closed,
            )
            logger.info(
                "Broker feed close-seam wired (card df83a7e6): broker-side "
                "SL/TP closes now reach _on_position_closed in live mode"
            )
        return success

    def _start_openapi_feed(self) -> bool:
        """Start the Open API spot feed instead of the FIX feed."""
        if self._market_feed is None:
            live_creds = self._build_live_credentials()
            if live_creds is None:
                logger.error("Missing Open API credentials in env")
                return False

            self._market_feed = OpenApiSpotFeed(**live_creds)
            self._market_feed.validate_wiring()
            self._market_feed.set_kill_switch(self._kill_switch)
            from .execution_permission import ExecutionPermissionPolicy

            policy = ExecutionPermissionPolicy(kill_switch=self._kill_switch)
            self._market_feed.set_permission_policy(policy)
            # Reconstruct _api_client on reconnect so OrderManager and
            # PaperTrader don't hold a dead connection.  The old instance's
            # TCP socket may be closed while the GIL keeps the wrapper alive
            # — is_connected would then silently skip every live order.
            if self._config.live_mode:
                self._api_client = cTraderAPIClient(**live_creds)
                self._api_client.set_permission_policy(policy)
                # Propagate the fresh client to PaperTrader + OrderManager
                if self._paper_trader is not None:
                    self._paper_trader.set_api_client(self._api_client)
                logger.info("_api_client reconstructed on reconnect")
            # Sprint Task 1.5 (card a7b8e896): feed was constructed lazily
            # AFTER _build_components, so wire it into the position monitor
            # now so TP2/TP3 ratcheting has an amend_sl_tp channel.
            if self._position_monitor is not None:
                self._position_monitor.set_market_feed(self._market_feed)
            self._wire_callbacks()

        subscribe_names = []
        for sym in self._config.symbols:
            subscribe_names.append(sym.upper().replace("/", ""))

        success = self._market_feed.start(auto_subscribe=subscribe_names)
        if success:
            logger.info("Open API spot feed connected for %s", self._config.symbols)
            if self._ladder is not None:
                logger.info(
                    "ladder executors bound: slice_close=%s amend_sl_tp=%s "
                    "(feed=OpenApiSpotFeed, enabled=%s)",
                    hasattr(self._market_feed, "close_position"),
                    hasattr(self._market_feed, "amend_sl_tp"),
                    self._config.ladder_executors_enabled,
                )
            self._maybe_attach_collector()
        return success

    def _maybe_attach_collector(self) -> None:
        """Attach the ayumi_market collector to the SHARED feed.

        Card 52ade59e activation wiring (Owner GO 2026-11-11). Gated on env
        AYUMI_COLLECTOR=1 so activation is explicit. Listener-only: the
        collector attaches via add_tick_listener/add_bar_listener and never
        opens its own cTrader connection (single-connection rule).
        history_fetch is injected from the shared feed when it exposes a
        historical-tick fetch; otherwise backfill gaps are logged as
        'pending-no-shared-fetch' by the collector.
        """
        if os.getenv("AYUMI_COLLECTOR", "0") != "1":
            return
        if self._collector is not None:
            return
        try:
            from .collector import CollectorStore, MarketDataCollector

            store = CollectorStore()
            shared_fetch = getattr(self._market_feed, "fetch_historical_ticks", None)
            self._collector = MarketDataCollector(store, history_fetch=shared_fetch)
            self._collector.attach(self._market_feed)
            self._collector.start()
            logger.info(
                "ayumi_market collector attached to shared feed (AYUMI_COLLECTOR=1, "
                "history_fetch=%s)",
                "shared" if shared_fetch is not None else "unavailable",
            )
        except Exception as exc:
            # Collector is observability, not trading: never block the feed.
            logger.error("collector attach failed, continuing without: %s", type(exc).__name__)
            self._collector = None

    def _build_quote_credentials(self) -> cTraderCredentials:
        import os
        from pathlib import Path

        from dotenv import load_dotenv

        env_path = Path(__file__).resolve().parents[4] / ".env"
        if env_path.exists():
            load_dotenv(env_path, override=False)

        host = os.environ.get("CTRADER_HOST", self._config.quote_host)
        port = int(os.environ.get("CTRADER_READONLY_SSL_PORT", str(self._config.quote_port)))

        quote_sender_sub_id = os.environ.get("CTRADER_QUOTE_SENDER_SUB_ID") or self._config.quote_sender_sub_id
        _raw_target = os.environ.get("CTRADER_QUOTE_TARGET_SUB_ID")
        quote_target_sub_id = _raw_target or self._config.quote_target_sub_id or quote_sender_sub_id

        return cTraderCredentials(
            host=host,
            port=port,
            use_ssl=self._config.use_ssl,
            sender_comp_id=os.environ.get("CTRADER_SENDER_COMP_ID", ""),
            target_comp_id=os.environ.get("CTRADER_TARGET_COMP_ID", "cServer"),
            sender_sub_id=quote_sender_sub_id,
            target_sub_id=quote_target_sub_id,
            username=os.environ.get("CTRADER_ACCOUNT", ""),
            password=os.environ.get("CTRADER_PASSWORD", ""),
        )

    def _bar_period_start(self, ts: datetime, period_minutes: int = 0) -> datetime:
        minutes = period_minutes or self._config.bar_period_minutes
        return ts.replace(second=0, microsecond=0) - timedelta(minutes=ts.minute % minutes)

    def _finalize_current_bar(self, key: str) -> Optional[Bar]:
        current = self._current_bar.get(key)
        if current is None:
            return None
        finalized = Bar(
            time=current.time,
            open=current.open,
            high=current.high,
            low=current.low,
            close=current.close,
            volume=current.volume,
        )
        self._current_bar[key] = None
        return finalized

    def _assert_bar_integrity(self, bar: Bar):
        """Verify bar OHLC integrity.

        These were previously ``assert`` statements but asserts are stripped
        under ``python -O``. Bar data flows in from the live tick stream, so
        a malformed bar (high < close, low > open) must fail loudly on every
        Python invocation, not just debug runs — converted to explicit raises
        so the live-trading integrity gate survives optimization.
        """
        if not bar.high >= max(bar.open, bar.close):
            raise ValueError(
                f"Bar integrity fail: high={bar.high} < max(open={bar.open}, close={bar.close})"
            )
        if not bar.low <= min(bar.open, bar.close):
            raise ValueError(
                f"Bar integrity fail: low={bar.low} > min(open={bar.open}, close={bar.close})"
            )

    def _store_bar(self, key: str, bar: Bar):
        self._assert_bar_integrity(bar)
        # Card a41fe19f rework F2: the bar cache is guarded by ``self._lock``
        # for EVERY writer, not only the readers. The generation bump and
        # the bound trim share the critical section with the append.
        with self._lock:
            if key not in self._bars:
                self._bars[key] = []
            self._bars[key].append(bar)
            self._health.bars_built += 1
            self._bar_cache_generation += 1
            # Card dcc7817d (3/3): Update the bars-static watchdog timestamp
            # under the same lock the bars_built counter lives under. Paired
            # with ``_ticks_at_last_bar_built`` this is what the health
            # monitor uses to detect "ticks-flow-but-bars-static ≥20 min"
            # (M15 boundary safe per Satsuki correction). The lock keeps the
            # pair consistent against concurrent ``_on_tick`` updates.
            self._last_bar_built_at = time.monotonic()
            self._ticks_at_last_bar_built = self._health.ticks_received
            if len(self._bars[key]) > self._config.max_bars_per_symbol:
                self._bars[key] = self._bars[key][-self._config.max_bars_per_symbol :]

    def _finalize_and_store_bar(self, key: str) -> Optional[Bar]:
        finalized = self._finalize_current_bar(key)
        if finalized is not None:
            self._store_bar(key, finalized)
            # Mark this timeframe as having a new completed bar
            self._bar_completed[key] = True
        return finalized

    def _update_current_bar(self, tick: Tick, key: str, bar_time: datetime) -> Bar:
        current = self._current_bar.get(key)

        if current is not None and current.time == bar_time:
            mid = tick.mid
            updated = Bar(
                time=current.time,
                open=current.open,
                high=max(current.high, tick.ask),
                low=min(current.low, tick.bid),
                close=mid,
                volume=current.volume + 1,
            )
            self._current_bar[key] = updated
            return updated

        self._finalize_and_store_bar(key)

        new_bar = Bar(
            time=bar_time,
            open=tick.mid,
            high=tick.ask,
            low=tick.bid,
            close=tick.mid,
            volume=1,
        )
        self._current_bar[key] = new_bar
        return new_bar

    def _on_tick(self, tick: Tick):
        with self._lock:
            self._health.ticks_received += 1
            now = datetime.now(timezone.utc)
            self._health.last_tick_at = now

            self._tick_timestamps.append(now)

            # Card f37e7b74: sustained-tick gate bookkeeping. If a reconnect
            # has just succeeded, accumulate this tick's monotonic time so
            # the health monitor can decide whether we've truly recovered.
            # Prune ticks that fall after the window-end boundary — these
            # arrived too late to count toward recovery. The single
            # snapshot spot event from ProtoOASubscribeSpotsReq only fires
            # ONCE per subscribe, so the first tick is necessary but not
            # sufficient for the gate to pass.
            if self._post_reconnect_at is not None:
                now_mono = time.monotonic()
                window_end = self._post_reconnect_at + self._config.sustained_ticks_window_sec
                self._post_reconnect_ticks.append(now_mono)
                while (
                    self._post_reconnect_ticks
                    and self._post_reconnect_ticks[0] > window_end
                ):
                    self._post_reconnect_ticks.pop(0)
            cutoff = now.timestamp() - self._tick_rate_window_sec
            self._tick_timestamps = [t for t in self._tick_timestamps if t.timestamp() > cutoff]
            if self._tick_timestamps:
                window = self._tick_timestamps[-1].timestamp() - self._tick_timestamps[0].timestamp()
                self._health.ticks_per_second = len(self._tick_timestamps) / window if window > 0 else 0.0

        symbol_name = self._resolve_symbol_name(tick)
        if symbol_name is None:
            return
        # Use precomputed normalized config symbols for comparison
        if symbol_name not in self._cfg_symbols_normalized:
            return
        with self._lock:
            self._last_tick_by_symbol[symbol_name] = now

        # Build bars for ALL required timeframes from this tick
        with self._lock:
            for tf in self._required_timeframes:
                bar_time = self._bar_period_start(tick.timestamp, period_minutes=tf)
                key = self._bar_key(symbol_name, tf)
                self._update_current_bar(tick, key, bar_time)

            self._update_paper_trader_prices(tick, symbol_name)
            self._current_spread = tick.spread
            self._current_bid = tick.bid
            self._current_ask = tick.ask

            # Phase 1D: Update position monitor (MAE/MFE, water marks, time tracking)
            if self._position_monitor is not None:
                self._position_monitor.update_positions(
                    prices={symbol_name: tick.mid},
                    bids={symbol_name: tick.bid},
                    asks={symbol_name: tick.ask},
                )

        # Scaled-exit ladder (card 7ca2d6d2): per-tick rung drive. Deliberately
        # OUTSIDE the engine lock — the broker slice close / SL amend can block
        # for up to the amend timeout and must not hold the lock against
        # update_positions / portfolio-summary callers. Inert when disabled.
        if self._ladder is not None:
            try:
                self._ladder_on_tick(symbol_name, tick)
            except Exception:  # noqa: BLE001 — ladder failure never kills the tick
                logger.exception("ladder tick drive failed (contained)")

        # Evaluation trigger: purely event-driven — only on bar completion
        # Per-timeframe evaluation threshold (Rei #7): check primary timeframe.
        # Use the minimum required timeframe so the gate reflects the actual
        # strategy timeframe, not the legacy default bar_period_minutes which
        # may have no bars when running a subset of strategies (card 18ac48b1).
        min_tf = min(self._required_timeframes) if self._required_timeframes else self._config.bar_period_minutes
        primary_key = self._bar_key(symbol_name, min_tf)
        with self._lock:
            bar_count = len(self._bars.get(primary_key, []))
            current_bar = self._current_bar.get(primary_key)
            total_bars = bar_count + (1 if current_bar else 0)

        if total_bars < self._config.min_bars_for_evaluation:
            # Card 0b27abc1: broker-mode cold-start warmup used to be
            # INVISIBLE at INFO (false HIGH incident 2026-11-20 — evals
            # had actually begun 08:05Z). When a bar just completed on
            # the primary timeframe, log ONCE per completed bar and
            # consume the flag so this is not per-tick spam. Behavior
            # at/above the threshold is byte-identical (this branch only
            # runs strictly below it).
            with self._lock:
                if self._bar_completed.get(primary_key, False):
                    self._bar_completed[primary_key] = False
                    logger.info(
                        "[S1 Warmup] symbol=%s bars=%d/%d (tf=M%d) — evaluation deferred",
                        symbol_name,
                        total_bars,
                        self._config.min_bars_for_evaluation,
                        min_tf,
                    )
            return

        # Check if any required timeframe has a new completed bar
        has_new_bar = False
        with self._lock:
            for tf in self._required_timeframes:
                key = self._bar_key(symbol_name, tf)
                if self._bar_completed.get(key, False):
                    has_new_bar = True
                    break

        if not has_new_bar:
            return

        # Consume the completion flags
        with self._lock:
            for tf in self._required_timeframes:
                key = self._bar_key(symbol_name, tf)
                self._bar_completed[key] = False

        logger.debug("Evaluating on bar completion for %s", symbol_name)
        self._last_evaluation_at = time.monotonic()
        self._evaluate_strategies(symbol_name)

    def _resolve_symbol_name(self, tick: Tick) -> Optional[str]:
        if self._market_feed is None:
            return None

        symbol_info = self._market_feed.symbols.get(tick.symbol_id)
        if symbol_info is None:
            # Diagnostic: rate-limited WARNING per symbol_id (max 1/min)
            sid = tick.symbol_id
            self._symbol_resolution_failures[sid] = self._symbol_resolution_failures.get(sid, 0) + 1
            self._health.symbol_resolution_failures += 1
            now_mono = time.monotonic()
            last_warn = self._symbol_resolution_last_warn.get(sid, 0.0)
            if now_mono - last_warn >= 60.0:
                self._symbol_resolution_last_warn[sid] = now_mono
                known_ids = list(self._market_feed.symbols.keys())
                logger.warning(
                    "[Symbol Resolution] symbol_id=%d not found in feed symbols. "
                    "known_ids=%s (failures for this id: %d)",
                    sid,
                    known_ids,
                    self._symbol_resolution_failures[sid],
                )
            return None

        feed_name = symbol_info.name
        no_slash = feed_name.replace("/", "")

        if no_slash in self._cfg_symbols_normalized:
            return no_slash

        # Diagnostic: normalized name not in config symbols
        sid = tick.symbol_id
        self._symbol_resolution_failures[sid] = self._symbol_resolution_failures.get(sid, 0) + 1
        self._health.symbol_resolution_failures += 1
        now_mono = time.monotonic()
        last_warn = self._symbol_resolution_last_warn.get(sid, 0.0)
        if now_mono - last_warn >= 60.0:
            self._symbol_resolution_last_warn[sid] = now_mono
            logger.warning(
                "[Symbol Resolution] feed_name='%s' normalized='%s' "
                "not in config symbols %s (symbol_id=%d, failures: %d)",
                feed_name,
                no_slash,
                sorted(self._cfg_symbols_normalized),
                sid,
                self._symbol_resolution_failures[sid],
            )
        return None

    def _update_paper_trader_prices(self, tick: Tick, symbol_name: str):
        if self._paper_trader is None:
            return

        mid_price = tick.mid
        self._paper_trader.update_market_prices(
            {symbol_name: mid_price},
            bids={symbol_name: tick.bid},
            asks={symbol_name: tick.ask},
        )

    # Rejection circuit breaker constants (T5)
    _REJECTION_BREAKER_THRESHOLD = 5
    _REJECTION_COOLDOWN_SEC = 60.0

    def _calculate_live_volume(self, signal: CTraderTradeSignal) -> float:
        """Compute position size for a live order without depending on PaperTrader.

        Refactored in T4 so the live execution path stays independent of the
        paper-only chain.  Uses ``PositionSizeConfig`` directly (the same
        defaults ``PaperTrader`` is built with) and falls back to the
        configured starting balance if no ``paper_trader`` is available.
        """
        if self._paper_trader is not None:
            balance = self._paper_trader.balance
            return self._paper_trader._order_manager.calculate_position_size(
                account_balance=balance,
                entry_price=signal.entry_price,
                stop_loss=signal.stop_loss,
                symbol=signal.symbol,
            )
        # No paper trader (the typical live-mode case once T4 wires things
        # up).  Use the configured position-size defaults directly.
        cfg = self._position_config or PositionSizeConfig()
        if signal.stop_loss is None or signal.entry_price is None:
            return 0.0
        sl_distance = abs(signal.entry_price - signal.stop_loss)
        if sl_distance == 0:
            return cfg.default_lot_size
        balance = self._config.starting_balance
        risk_amount = balance * cfg.risk_per_trade_pct

        # Determine pip size and pip value per lot. Card 06cfc9e4: start
        # from the canonical symbol metadata instead of the old unconditional
        # ``0.0001 / 10.0`` fallback, then refine with live broker symbol info.
        default_info = get_symbol_info(signal.symbol)  # logs a warning on unknown symbols
        pip_value = default_info.pip_size
        venue_pv = None
        venue_lot = None
        sym_id = None
        if self._market_feed is not None:
            try:
                sym_id = self._market_feed.resolve_symbol_id(signal.symbol)
            except Exception:  # noqa: S110 — best-effort symbol lookup; falls back to default pip_value below
                pass
            if sym_id is not None:
                sym_info = self._market_feed.symbols.get(sym_id)
                if sym_info is not None:
                    pip_value = sym_info.pip_size
                    # Card e08cbbda: venue numeric pip value (None when the
                    # venue does not publish one) is authoritative; computed
                    # fallback + divergence visibility happen in the resolver.
                    venue_pv = getattr(sym_info, "pip_value_per_lot", None)
                    venue_lot = getattr(sym_info, "lot_size", None)
            else:
                logging.getLogger(__name__).warning(
                    "No broker symbol info for %s — falling back to venue-first "
                    "pip-value resolution (canonical metadata as computed fallback)",
                    signal.symbol,
                )
        # Card e08cbbda (venue-first, Craig ruling 2026-11-25): resolve the
        # USD pip value per lot — venue numeric/derived wins, static metadata
        # (e.g. USDJPY 6.5) is fallback only, divergence is logged.
        _pv_res = resolve_symbol_pip_value_per_lot(
            signal.symbol,
            venue_value=venue_pv,
            venue_pip_size=pip_value if sym_id is not None else None,
            venue_lot_size=venue_lot,
            price=float(signal.entry_price or 0.0) or None,
        )
        dollar_per_pip_per_lot = _pv_res.pip_value_per_lot

        sl_pips = sl_distance / pip_value
        if sl_pips <= 0:
            return cfg.default_lot_size
        lots = risk_amount / (sl_pips * dollar_per_pip_per_lot)
        lots = max(cfg.min_lot_size, min(cfg.max_lot_size, lots))
        return lots

    def _seed_existing_positions(self, positions: list, sizer) -> None:
        """Seed the identity-keyed risk sizer with open cTrader positions.

        Phase 7A: before the first strategy evaluation, reconcile with the
        broker and register each existing open position's risk under a synthetic
        ``seeded_{positionId}`` signal_id.  Seeded risk consumes ``open_risk``
        budget (so the daily cap still works for new signals) but does NOT add
        to ``daily_risk_used`` because these positions were not opened today.
        """
        total_seeded_risk = 0.0
        seeded_count = 0

        for pos in positions:
            position_id = getattr(pos, "position_id", None)
            if position_id is None:
                continue
            symbol = getattr(pos, "symbol", "")
            lots = getattr(pos, "volume", 0.0) or 0.0
            entry_price = getattr(pos, "entry_price", 0.0) or 0.0
            sl_price = getattr(pos, "stop_loss", None) or None

            sym_info = get_symbol_info(symbol)
            pip_size = sym_info.pip_size
            pip_value_per_lot = sym_info.pip_value_per_lot

            if sl_price is not None and entry_price and lots:
                price_distance = abs(entry_price - sl_price)
                pips = price_distance / pip_size if pip_size else 0.0
                risk_amount = pips * lots * pip_value_per_lot
            else:
                # Conservative fallback: use the instrument's broker-provided
                # lot value when available.  Never multiply the wire volume
                # (raw units) here; ``volume`` is already lots after the
                # preflight row adapter.
                lot_value = getattr(sym_info, "lot_value", None)
                try:
                    lot_value = float(lot_value)
                except (TypeError, ValueError):
                    lot_value = 100.0
                if lot_value <= 0.0:
                    lot_value = 100.0
                risk_amount = lots * lot_value
                logger.warning(
                    "Preflight: position %s (%s %.4f lots) has no stop loss — using lot value $%.2f/lot; conservative risk estimate $%.2f",
                    position_id,
                    symbol,
                    lots,
                    lot_value,
                    risk_amount,
                )

            signal_id = f"seeded_{position_id}"
            try:
                sizer.register(signal_id, float(risk_amount))
                total_seeded_risk += float(risk_amount)
                seeded_count += 1
            except ValueError as exc:
                logger.warning(
                    "Preflight: could not seed position %s under %s: %s",
                    position_id,
                    signal_id,
                    exc,
                )

        logger.info(
            "Preflight: seeded %d open cTrader positions totaling $%.2f risk",
            seeded_count,
            total_seeded_risk,
        )
        # Record seeded positions in health so operators can distinguish
        # session fills from carry-over (card 2bb667ce AC2).
        self._health.seeded_positions = seeded_count

    def _execute_signal_live(self, signal: CTraderTradeSignal, strategy_id: str = "") -> Optional[LiveExecutionOutcome]:
        """Place a real cTrader order via the OpenApiSpotFeed.

        Returns ``None`` for pre-flight failures (no feed, unknown symbol,
        zero calculated volume, kill switch active, NEUTRAL direction) — no
        outcome object is created in those cases because there is no
        ``Order`` to carry forward to a late callback.
        """
        # Phase 1 (card eaceb5fa): NEUTRAL-direction guard.
        #
        # Blend/amalgamation can produce `direction == TradeDirection.NEUTRAL`
        # when long/short votes are tied. The legacy mapping at line ~1428
        # (`side = BUY if direction == LONG else SELL`) silently coerced
        # NEUTRAL → SELL while preserving the original LONG-style SL/TP,
        # which the broker then rejected with TRADING_BAD_STOPS. Skipping
        # NEUTRAL signals here is the smallest safe change: no re-pricing,
        # no LLM cost, no fill — just don't place an order we know will be
        # rejected. Phase 2 will recompute SL/TP for tied blends.
        if signal.direction == TradeDirection.NEUTRAL:
            logger.info(
                "Skipping live execution for NEUTRAL signal %s %s (strategy=%s): "
                "NEUTRAL direction has no side mapping; not safe to place live order.",
                signal.symbol,
                signal.direction,
                strategy_id or "<none>",
            )
            return None

        # P5A: primary permission gate — block before any broker interaction
        # or volume/state mutation. This closes the TOCTOU window between
        # _evaluate_strategies()'s kill-switch check and order dispatch.
        from .execution_permission import ExecutionPermissionPolicy

        policy = ExecutionPermissionPolicy(kill_switch=getattr(self, "_kill_switch", None))
        allowed, reason = policy.can_send_order()
        if not allowed:
            logger.warning("_execute_signal_live blocked: %s", reason)
            return None

        direction_str = signal.direction.value if hasattr(signal.direction, "value") else str(signal.direction)

        # CB3 (card b9f08e6f): BrokerSpotFeed is an accepted live-order
        # surface beside OpenApiSpotFeed — it routes orders via broker IPC
        # instead of a direct session.
        if self._market_feed is None or not (
            isinstance(self._market_feed, OpenApiSpotFeed)
            or getattr(self._market_feed, "broker_routed", False)
        ):
            logger.warning("Cannot execute live order: no live-capable market feed available")
            return None

        # T5: also catch the upstream case where live_mode is requested but
        # the feed failed to start — the spot feed may exist as a Python
        # object but its state manager is not operational.  We still return
        # a NOT_CONNECTED outcome so the caller can release risk cleanly.
        state_mgr = getattr(self._market_feed, "_state_mgr", None)
        if state_mgr is not None and not getattr(state_mgr, "is_operational", True):
            logger.warning(
                "Live order skipped: spot feed not operational for %s %s",
                direction_str,
                signal.symbol,
            )
            return LiveExecutionOutcome(
                status=LiveExecutionStatus.NOT_CONNECTED,
                order=None,
                symbol=signal.symbol,
                direction=direction_str,
                strategy_id=strategy_id,
                reason="spot_feed_not_operational",
            )

        try:
            symbol_id = self._market_feed.resolve_symbol_id(signal.symbol)
        except Exception as exc:
            logger.warning("Live order rejected: unknown symbol %s (%s)", signal.symbol, exc)
            return None

        side = ProtoOATradeSide.BUY if signal.direction == TradeDirection.LONG else ProtoOATradeSide.SELL

        volume_lots = self._calculate_live_volume(signal)
        if volume_lots <= 0.0:
            logger.warning("Live order rejected: calculated volume is zero for %s", signal.symbol)
            return None

        # Card b761beaf C2 (AC3-1): _calculate_live_volume is SEPARATE from
        # the signal's volume field (strategies leave it 0.0). Carry the
        # REAL live size on the signal so logs/records show actual size.
        signal.volume = volume_lots

        # Card b761beaf C1: roster dc-rsi grid strategies are priced-limit
        # entries — entry price present ⇒ LIMIT at entry; absent ⇒ MARKET.
        order_type = ProtoOAOrderType.LIMIT if signal.entry_price else ProtoOAOrderType.MARKET
        order_price = signal.entry_price if order_type == ProtoOAOrderType.LIMIT else None

        logger.info(
            "Live order dispatch: %s %.2f lots %s @ %.5f type=%s sl=%s tp=%s",
            direction_str,
            volume_lots,
            signal.symbol,
            float(order_price) if order_price is not None else 0.0,
            "limit" if order_type == ProtoOAOrderType.LIMIT else "market",
            signal.stop_loss,
            signal.take_profit_1,
        )

        volume_raw = self._market_feed.lots_to_volume(symbol_id, volume_lots)

        # Inline SL/TP on MARKET orders (verified against cTrader demo
        # 2026-07-06 — the broker accepts absolute SL/TP on MARKET orders;
        # previous naked-then-amend pattern was unnecessary). Fall back to
        # the amend path only when the signal has no SL/TP (strategies
        # without protection). Fix landed in commit 1ed0cdee (2026-07-06).
        # Card 5ffe2472 C3: when ladder_variant is set the entry TP moves
        # to the ladder far_tp level (take_profit_1 = +1R = ladder rung 1,
        # so a broker TP there would always win the race and kill the
        # ladder). Config-gated: unset → byte-identical take_profit_1.
        inline_sl = signal.stop_loss if signal.stop_loss else None
        inline_tp = self._live_entry_tp(signal)

        # Card af0b0301: stable broker intent id keyed on the signal's
        # trade-identity content — re-dispatches of the SAME intent (the
        # roster evaluation cadence re-fires identical content while the
        # previous attempt stays unresolved) collapse onto ONE broker-side
        # registry entry, so the broker routes the wire order exactly once
        # and later dispatches receive the awaited/recorded verdict (the
        # T0 30s-cadence duplicate opens are dead). Content-equivalence is
        # intentional: a same-content dispatch AFTER resolution gets the
        # recorded verdict, never a second wire order.
        try:
            from .broker_feed_adapter import derive_intent_id

            intent_id = derive_intent_id(
                strategy_id,
                signal.symbol,
                getattr(signal.direction, "value", signal.direction),
                f"{float(signal.entry_price or 0.0):.5f}",
                f"{float(signal.stop_loss or 0.0):.5f}",
                f"{float(signal.take_profit_1 or 0.0):.5f}",
            )
        except Exception:  # noqa: BLE001 — id derivation must never block dispatch
            intent_id = None

        # Card 05b0d356 rework r1 (F1): the late-fill latency clock starts
        # HERE, before new_order submits and blocks on the broker reply
        # window. Capturing it at callback registration instead measured
        # "fill minus registration", which on the TIMEOUT path is the full
        # event.wait window after dispatch — true latency collapsed to ~0
        # and fills in the dispatch+threshold..dispatch+2*threshold band
        # were logged "on-time". This value is threaded through to
        # _register_late_fill_callbacks so fill_latency_s stays
        # "fill application minus dispatch" as the config comment promises.
        dispatched_monotonic = time.monotonic()

        order = self._market_feed.new_order(
            symbol_id=symbol_id,
            side=side,
            volume=volume_raw,
            order_type=order_type,
            price=order_price,
            sl=inline_sl,
            tp=inline_tp,
            comment=signal.rationale,
            intent_id=intent_id,
        )

        outcome = self._classify_live_order_outcome(order, signal, strategy_id)

        # Card 631e2c1f: stale-order registry record for LIMIT placements.
        # Runs AFTER the placement call has returned its result, inside its
        # own try/except — a write failure is one warning line and can
        # never change, delay or block an order.
        try:
            from .stale_orders import register_stale_order

            register_stale_order(
                self, order, signal, strategy_id, order_type, intent_id=intent_id
            )
        except Exception as exc:  # noqa: BLE001 — registry write is best-effort
            logger.warning(
                "stale-order registry record failed (order %s): %s",
                getattr(order, "order_id", ""),
                exc,
            )

        # If the order filled with inline SL/TP, no amend is needed — the
        # broker already has them. Still stash TP2/TP3 for ratcheting
        # (Task 1.5). If inline SL/TP were absent, fall through to the
        # amend path below for strategies without protection.
        if outcome.status == LiveExecutionStatus.FILLED and inline_sl and inline_tp:
            position_id = getattr(order, "position_id", None) or getattr(order, "order_id", None)
            # Card ae0fe149: the LEDGER-facing mapping must never receive a
            # substituted ORDER id. Keep the fallback id for amend/ladder
            # (they need a usable broker handle), but register the blend
            # position mapping ONLY with a real cTrader positionId; the
            # mapping helper fail-closes on None so no order id lands in
            # the ledger's position_id column.
            broker_position_id = getattr(order, "position_id", None)
            # Phase 1A audit §5.4 fix: wire cTrader positionId → blend
            # signal_id in live mode (paper_trader on_trade_executed never
            # fires here, so _on_trade_executed can't do it).
            self._register_blend_position_mapping(
                signal, broker_position_id, wire_sl=inline_sl, wire_tp=inline_tp
            )
            # Card 562710ed: ladder registration for live fills (paper trader
            # is bypassed in live mode, so _on_trade_executed never fires).
            # Card 1e954c2e: inline_tp IS the wire TP (far-tp relocation
            # product) — the E1 evidence source for the gate.
            self._register_ladder_position_live(
                signal, position_id, getattr(order, "volume", None),
                wire_tp=inline_tp,
            )
            logger.info(
                "SL/TP attached inline on MARKET order %s (position %s): sl=%.5f tp=%.5f",
                getattr(order, "order_id", ""),
                position_id,
                inline_sl,
                inline_tp,
            )
            # cTrader's amend proto only accepts a single TP, so TP2/TP3 are
            # NOT sent to the broker. Instead, stash them on the Position via
            # OrderManager so position_monitor can ratchet the broker TP
            # when price crosses those levels (Task 1.5).
            tp2 = getattr(signal, "take_profit_2", None)
            tp3 = getattr(signal, "take_profit_3", None)
            if tp2 is not None or tp3 is not None:
                order_manager = self._resolve_order_manager()
                if order_manager is not None:
                    stored = order_manager.update_position_tp_levels(
                        position_id,
                        tp2,
                        tp3,
                    )
                    if not stored:
                        logger.warning(
                            "TP2/TP3 not stored on Position %s — TP ratcheting will not activate (non-fatal)",
                            position_id,
                        )
                else:
                    logger.warning(
                        "No OrderManager available — TP2/TP3 cannot be stored on Position %s (non-fatal)",
                        position_id,
                    )
        elif outcome.status == LiveExecutionStatus.FILLED and signal.stop_loss and signal.take_profit_1:
            # Fallback: strategies without inline SL/TP require amend
            position_id = getattr(order, "position_id", None) or getattr(order, "order_id", None)
            # Card ae0fe149: same ledger-namespace guard as the inline
            # branch — blend mapping gets the true positionId or nothing,
            # never the order-id fallback.
            broker_position_id = getattr(order, "position_id", None)
            # Phase 1A audit §5.4 fix: same wiring as the inline-SL/TP branch.
            self._register_blend_position_mapping(signal, broker_position_id)
            # Card 562710ed: same ladder registration as the inline branch.
            # Card 1e954c2e: inline_tp is None on this no-inline-TP fallback
            # branch (relocation did not reach the wire synchronously) —
            # E1-unknown ⇒ fail-closed DEFERRED; recheck promotes on E2.
            self._register_ladder_position_live(
                signal, position_id, getattr(order, "volume", None),
                wire_tp=inline_tp,
            )
            try:
                # Bounded retry (defense in depth — the inline path is the
                # primary fix, this only runs for the late-fill / no-inline
                # case). 3 attempts with linear backoff handles transient
                # broker issues without spamming.
                amended = False
                for attempt in range(3):
                    amended = self._market_feed.amend_sl_tp(
                        position_id,
                        signal.stop_loss,
                        signal.take_profit_1,
                        symbol_id=symbol_id,
                    )
                    if amended:
                        break
                    time.sleep(0.2 * (attempt + 1))
                if amended:
                    logger.info(
                        "SL/TP attached to position %s: sl=%.5f tp=%.5f",
                        position_id,
                        signal.stop_loss,
                        signal.take_profit_1,
                    )
                    # F1 fix (Sprint Task 1.3, card a7b8e896): the cTrader
                    # amend proto only accepts a single TP, so TP2/TP3 are
                    # NOT sent to the broker.  Instead, stash them on the
                    # Position via OrderManager so position_monitor can
                    # ratchet the broker TP when price crosses those levels
                    # (Task 1.5).  Only store on a confirmed amend success
                    # — otherwise the position is unprotected and ratcheting
                    # would be premature.
                    tp2 = getattr(signal, "take_profit_2", None)
                    tp3 = getattr(signal, "take_profit_3", None)
                    if tp2 is not None or tp3 is not None:
                        order_manager = self._resolve_order_manager()
                        if order_manager is not None:
                            stored = order_manager.update_position_tp_levels(
                                position_id,
                                tp2,
                                tp3,
                            )
                            if not stored:
                                logger.warning(
                                    "F1: TP2/TP3 not stored on Position %s — "
                                    "TP ratcheting will not activate (non-fatal)",
                                    position_id,
                                )
                        else:
                            logger.warning(
                                "F1: no OrderManager available — TP2/TP3 cannot be stored on Position %s (non-fatal)",
                                position_id,
                            )
                else:
                    logger.warning(
                        "F1: amend_sl_tp returned False after 3 attempts for position %s — "
                        "TP2/TP3 NOT stored (position remains on TP1 only, non-fatal)",
                        position_id,
                    )
            except Exception as amend_err:
                logger.warning(
                    "SL/TP amend error for position %s: %s (non-fatal)",
                    position_id,
                    amend_err,
                )

        # Log the outcome so operators can correlate with cTrader terminal
        # state and the engine's health counters.
        if outcome.status == LiveExecutionStatus.FILLED:
            logger.info(
                "Live order FILLED: %s %s %s lots=%.2f raw_volume=%d order_id=%s",
                direction_str,
                signal.symbol,
                signal.rationale,
                volume_lots,
                volume_raw,
                getattr(order, "order_id", ""),
            )
            # Card 631e2c1f rework r1 (F3): immediate terminal verdict —
            # close the registry record here (the late-callback seam only
            # covers SENT/TIMEOUT). Own try/except: one warning line, and
            # it can never alter what came before.
            try:
                from .stale_orders import maybe_close_stale_order

                # Rework r2 (F2): close keys on the stable registry key
                # held since placement; a missing key (no LIMIT record, or
                # the record write failed) appends nothing — never falls
                # back to the broker id.
                _rk = getattr(self, "_stale_order_keys", {}).get(id(order))
                if _rk:
                    # Rework r3 (F1): the module owns the key until the
                    # close line is durable — the mapping is popped by the
                    # on_durable callback after a successful append, so a
                    # failed queued write leaves the retry reachable.
                    maybe_close_stale_order(
                        self,
                        _rk,
                        outcome.status,
                        client_order_id=str(getattr(order, "order_id", "") or ""),
                        on_durable=lambda: getattr(
                            self, "_stale_order_keys", {}
                        ).pop(id(order), None),
                    )
            except Exception as exc:  # noqa: BLE001 — registry write is best-effort
                logger.warning(
                    "stale-order registry close failed (order %s): %s",
                    getattr(order, "order_id", ""),
                    exc,
                )
        elif outcome.status == LiveExecutionStatus.SENT:
            logger.info(
                "Live order SENT (awaiting cTrader ack): %s %s order_id=%s",
                direction_str,
                signal.symbol,
                getattr(order, "order_id", ""),
            )
            # Late-fill guard: register callbacks so when the execution event
            # arrives after event.wait() timed out, we still count it as a
            # fill and release correlation / risk.  Without this, the engine
            # would log SENT and then never update its state — the most likely
            # silent failure mode after the fix.
            self._register_late_fill_callbacks(
                order, signal, strategy_id, dispatched_monotonic=dispatched_monotonic,
                wire_sl=inline_sl, wire_tp=inline_tp,
            )
        elif outcome.status == LiveExecutionStatus.REJECTED:
            logger.warning(
                "Live order REJECTED: %s %s reason=%s order_id=%s",
                direction_str,
                signal.symbol,
                outcome.reason,
                getattr(order, "order_id", ""),
            )
            # Record rejection in signal stats so rejection rate is non-zero.
            _rej_signal_id = getattr(order, "order_id", None) or signal.strategy_id
            _rej_error_code = getattr(order, "error_code", None) or getattr(order, "errorCode", None) or ""
            try:
                _rej_recorder = getattr(self, "_stats_recorder", None) or SignalStatsRecorder()
                _rej_recorder.record_rejection(
                    signal_id=_rej_signal_id,
                    rejection_reason=outcome.reason,
                    error_code=_rej_error_code,
                )
            except Exception:
                logger.debug(
                    "Rejection stats recording failed (non-fatal): %s %s",
                    signal.symbol,
                    _rej_signal_id,
                )
            # Card 631e2c1f rework r1 (F3): immediate terminal verdict —
            # close the registry record here. Own try/except: one warning
            # line, and it can never alter what came before.
            try:
                from .stale_orders import maybe_close_stale_order

                # Rework r2 (F2): close keys on the stable registry key
                # held since placement; a missing key (no LIMIT record, or
                # the record write failed) appends nothing — never falls
                # back to the broker id.
                _rk = getattr(self, "_stale_order_keys", {}).get(id(order))
                if _rk:
                    # Rework r3 (F1): the module owns the key until the
                    # close line is durable — the mapping is popped by the
                    # on_durable callback after a successful append, so a
                    # failed queued write leaves the retry reachable.
                    maybe_close_stale_order(
                        self,
                        _rk,
                        outcome.status,
                        client_order_id=str(getattr(order, "order_id", "") or ""),
                        on_durable=lambda: getattr(
                            self, "_stale_order_keys", {}
                        ).pop(id(order), None),
                    )
            except Exception as exc:  # noqa: BLE001 — registry write is best-effort
                logger.warning(
                    "stale-order registry close failed (order %s): %s",
                    getattr(order, "order_id", ""),
                    exc,
                )
        elif outcome.status == LiveExecutionStatus.TIMEOUT:
            logger.warning(
                "Live order TIMEOUT: %s %s order_id=%s (no execution event in window)",
                direction_str,
                signal.symbol,
                getattr(order, "order_id", ""),
            )
            # Same late-fill protection as SENT — a TIMEOUT may be followed
            # by a real fill arriving a few ms later. dispatched_monotonic is
            # the pre-new_order dispatch clock (F1): on this TIMEOUT path
            # registration happens ~wait_s AFTER dispatch, so the threaded
            # value is the only honest latency baseline.
            self._register_late_fill_callbacks(
                order, signal, strategy_id, dispatched_monotonic=dispatched_monotonic,
                wire_sl=inline_sl, wire_tp=inline_tp,
            )
        elif outcome.status == LiveExecutionStatus.NOT_CONNECTED:
            logger.warning(
                "Live order NOT_CONNECTED: %s %s order_id=%s",
                direction_str,
                signal.symbol,
                getattr(order, "order_id", ""),
            )
            # Card 631e2c1f rework r1 (F3): NOT_CONNECTED — the order never
            # reached the broker; close the record so child 2 does not see
            # a false "still pending at the broker" row. Own try/except.
            try:
                from .stale_orders import maybe_close_stale_order

                # Rework r2 (F2): close keys on the stable registry key
                # held since placement; a missing key (no LIMIT record, or
                # the record write failed) appends nothing — never falls
                # back to the broker id.
                _rk = getattr(self, "_stale_order_keys", {}).get(id(order))
                if _rk:
                    # Rework r3 (F1): the module owns the key until the
                    # close line is durable — the mapping is popped by the
                    # on_durable callback after a successful append, so a
                    # failed queued write leaves the retry reachable.
                    maybe_close_stale_order(
                        self,
                        _rk,
                        outcome.status,
                        client_order_id=str(getattr(order, "order_id", "") or ""),
                        on_durable=lambda: getattr(
                            self, "_stale_order_keys", {}
                        ).pop(id(order), None),
                    )
            except Exception as exc:  # noqa: BLE001 — registry write is best-effort
                logger.warning(
                    "stale-order registry close failed (order %s): %s",
                    getattr(order, "order_id", ""),
                    exc,
                )
        elif outcome.status == LiveExecutionStatus.CANCELLED:
            logger.warning(
                "Live order CANCELLED: %s %s order_id=%s",
                direction_str,
                signal.symbol,
                getattr(order, "order_id", ""),
            )

            # Card 631e2c1f rework r1 (F3): immediate terminal verdict —
            # close the registry record here. Own try/except: one warning
            # line, and it can never alter what came before.
            try:
                from .stale_orders import maybe_close_stale_order

                # Rework r2 (F2): close keys on the stable registry key
                # held since placement; a missing key (no LIMIT record, or
                # the record write failed) appends nothing — never falls
                # back to the broker id.
                _rk = getattr(self, "_stale_order_keys", {}).get(id(order))
                if _rk:
                    # Rework r3 (F1): the module owns the key until the
                    # close line is durable — the mapping is popped by the
                    # on_durable callback after a successful append, so a
                    # failed queued write leaves the retry reachable.
                    maybe_close_stale_order(
                        self,
                        _rk,
                        outcome.status,
                        client_order_id=str(getattr(order, "order_id", "") or ""),
                        on_durable=lambda: getattr(
                            self, "_stale_order_keys", {}
                        ).pop(id(order), None),
                    )
            except Exception as exc:  # noqa: BLE001 — registry write is best-effort
                logger.warning(
                    "stale-order registry close failed (order %s): %s",
                    getattr(order, "order_id", ""),
                    exc,
                )

        # Phase 0 signal-stats hook: record the open line for this signal.
        # CRITICAL: stats recording must NEVER crash the execution path.
        # The outcome has already been classified and the order sent — losing
        # a stats line is acceptable; losing the outcome return is not.
        #
        # Retry strategy: transient I/O errors (file locks, disk contention,
        # network-attached storage) can cause record_signal() to fail.
        # We retry with exponential backoff (2s/4s/8s by default) before
        # falling back to graceful degradation (last-known-good confidence).
        signal_confidence = float(signal.confidence)
        _stats_recorded = False  # Reserved for future logging; not yet wired up.
        for attempt in range(self._stats_retry_max):
            try:
                self._stats_recorder = getattr(self, "_stats_recorder", None) or SignalStatsRecorder()
                self._stats_recorder.record_signal(
                    SignalRecord(
                        signal_id=order.order_id if order and order.order_id else signal.strategy_id,
                        timestamp=signal.timestamp.isoformat() if signal.timestamp else "",
                        strategy=signal.strategy_id or strategy_id or "unknown",
                        symbol=signal.symbol,
                        direction=direction_str.upper() if direction_str else "",
                        confidence=signal_confidence,
                        rationale_tags=[signal.rationale] if signal.rationale else [],
                        confluence_score=0.0,
                        lots=float(volume_lots),
                        entry_price=float(signal.entry_price),
                        sl_price=float(signal.stop_loss),
                        tp_price=float(signal.take_profit_1),
                    )
                )
                # Reset on success: counter tracks *consecutive* failures,
                # not lifetime totals.
                self._stats_fail_count = 0
                self._last_known_good_confidence = signal_confidence
                _stats_recorded = True  # Reserved for future logging.
                break
            except Exception as stats_err:
                if attempt < self._stats_retry_max - 1:
                    delay = self._stats_retry_base_delay * (2**attempt)
                    logger.warning(
                        "Signal stats recording attempt %d/%d failed (retry in %.1fs): %s",
                        attempt + 1,
                        self._stats_retry_max,
                        delay,
                        stats_err,
                    )
                    time.sleep(delay)
                else:
                    # All retries exhausted — graceful degradation
                    self._stats_fail_count = getattr(self, "_stats_fail_count", 0) + 1
                    last_good = self._last_known_good_confidence
                    if last_good is not None:
                        logger.warning(
                            "Signal stats recording failed after %d attempts "
                            "(consecutive_fails=%d, using last-known-good confidence=%.4f): %s",
                            self._stats_retry_max,
                            self._stats_fail_count,
                            last_good,
                            stats_err,
                        )
                    else:
                        logger.warning(
                            "Signal stats recording failed after %d attempts "
                            "(consecutive_fails=%d, no prior confidence cached): %s",
                            self._stats_retry_max,
                            self._stats_fail_count,
                            stats_err,
                        )

        return outcome

    # Reason strings used by OpenApiSpotFeed when the order could not be sent.
    _NOT_CONNECTED_REASON = "not_connected"
    _TIMEOUT_REASON = "timeout_awaiting_event"
    _CANCELLED_REASON = "order_cancelled"
    # Card ce6de98d (B): distinct reason string for the new INDETERMINATE
    # timeout semantics. The spot feed leaves order.status = PENDING and
    # tags reason = _INDETERMINATE_REASON when event.wait expires but
    # the order may still arrive via the late-fill registry. The
    # classifier below detects this string and routes to the
    # signals_indeterminate counter (additive) instead of the legacy
    # signals_sent (which was conflating genuine SENT with TIMEOUT).
    _INDETERMINATE_REASON = "indeterminate_awaiting_event"
    # Card 05b0d356: default late-fill classification threshold (seconds of
    # MEASURED dispatch→fill latency). Mirrors the broker feed's 30s order
    # timeout window: a fill resolving inside the window is on-time even
    # though it arrived through the late-callback seam.
    _LATE_FILL_LATENCY_THRESHOLD_S = 30.0

    # Rejection log path — JSONL file written alongside trade logs so
    # operators have a dedicated, greppable record of every broker
    # rejection with the real errorCode.  Fixes the "see rejection log
    # for errorCode" message in launch_blend_forward_test.py that
    # pointed at a log file which was never created (card d88336dc AC3).
    _REJECTION_LOG_PATH = "logs/rejections.jsonl"

    def _process_live_outcome(self, outcome: LiveExecutionOutcome) -> None:
        """Update health counters based on a synchronous live-order outcome.

        Called from ``_evaluate_strategies`` after ``_execute_signal_live``
        returns, and from ``_release_late`` for late-arriving outcomes.
        Centralises counter logic so both the synchronous and callback
        paths agree on what each status means.
        """
        with self._lock:
            # Card ce6de98d (B): TIMEOUT with indeterminate reason gets its
            # own counter (signals_indeterminate) and does NOT bump
            # signals_sent or signals_failed_live. The indeterminate state
            # is non-terminal: the order may still arrive via the
            # late_fill_registry. The late-fill callback path still
            # upgrades it to FILLED, so the indeterminate counter is
            # purely a diagnostic for "we waited the timeout window and
            # did not yet hear back from the broker".
            if outcome.status == LiveExecutionStatus.TIMEOUT and outcome.reason == self._INDETERMINATE_REASON:
                self._health.signals_indeterminate += 1
                # Keep signals_pending unchanged for indeterminate: the
                # order is still in flight and the late-fill callback may
                # still resolve it. We do NOT bump signals_sent (would
                # conflate with genuine SENT awaiting ack).
                logger.info(
                    "Live order indeterminate (TIMEOUT but pending late-fill): "
                    "%s %s reason=%s signals_indeterminate=%d",
                    outcome.symbol,
                    outcome.direction,
                    outcome.reason,
                    self._health.signals_indeterminate,
                )
                return
            if outcome.status == LiveExecutionStatus.FILLED:
                self._health.live_fills += 1
                self._health.signals_traded += 1
                self._health.signals_pending = max(0, self._health.signals_pending - 1)
                # Backward-compat: keep ``_live_fill_count`` in sync so
                # the launch script's ``getattr(engine, '_live_fill_count', 0)``
                # reads correctly until it is migrated to ``health.live_fills``.
                self._live_fill_count = self._health.live_fills
            elif outcome.status in (
                LiveExecutionStatus.SENT,
                LiveExecutionStatus.TIMEOUT,
            ):
                self._health.signals_sent += 1
                self._health.signals_pending += 1
            else:
                # REJECTED, CANCELLED, NOT_CONNECTED — terminal failures.
                self._health.signals_failed_live += 1
                # Card b761beaf AC2: broker refusals (naked-order gate,
                # unsupported type, missing limit price) must count in the
                # B5 periodic ``signals_rejected=`` line too — not only in
                # signals_failed_live.
                self._health.signals_rejected += 1
                self._health.signals_pending = max(0, self._health.signals_pending - 1)
                # Surface the broker errorCode so operators don't have to
                # grep through 30K+ log lines (card 45aad19f).
                code = outcome.reason or "unknown"
                # Strip description text after the first colon / underscore
                # so ``TRADING_BAD_STOPS: New SL for SELL...`` becomes
                # ``TRADING_BAD_STOPS``.
                short_code = code.split(":")[0].split("_")[0].strip() or code
                self._health.last_rejection_errorcode = short_code
                self._health.rejection_breakdown[short_code] = self._health.rejection_breakdown.get(short_code, 0) + 1
                # Write structured rejection log entry (card d88336dc AC3).
                # The launch script's health message references a rejection
                # log that was never created — this writes it.
                self._write_rejection_log(outcome, short_code)

    def _write_rejection_log(self, outcome: LiveExecutionOutcome, short_code: str) -> None:
        """Append a rejection event to the JSONL rejection log.

        Called from :meth:`_process_live_outcome` for every terminal failure
        (REJECTED, CANCELLED, NOT_CONNECTED, TIMEOUT).  Writes one JSON object
        per line to ``logs/rejections.jsonl`` so operators can ``grep`` or
        ``jq`` the file for specific errorCodes without digging through the
        main log.

        Format::

            {"ts": "2026-07-17T20:30:00Z", "status": "REJECTED",
             "symbol": "EURUSD", "direction": "BUY", "strategy": "ttc_xauusd",
             "error_code": "TRADING_BAD_STOPS", "reason": "..."}
        """
        try:
            from pathlib import Path

            log_path = Path(_PROJECT_ROOT) / self._REJECTION_LOG_PATH
            log_path.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "status": outcome.status.value,
                "symbol": outcome.symbol,
                "direction": outcome.direction,
                "strategy": outcome.strategy_id,
                "error_code": short_code,
                "reason": outcome.reason,
            }
            with open(log_path, "a") as f:
                f.write(json.dumps(entry) + "\n")
        except Exception as exc:
            logger.warning("Failed to write rejection log: %s", exc)

    def _classify_live_order_outcome(self, order, signal: CTraderTradeSignal, strategy_id: str) -> LiveExecutionOutcome:
        """Translate a spot-feed ``Order`` into a :class:`LiveExecutionOutcome`.

        The classification inspects ``order.status`` (an :class:`OrderStatus`)
        and the ``reason`` attribute the spot feed attaches on its failure
        branches.  All six LiveExecutionStatus values are reachable.
        """
        direction_str = signal.direction.value if hasattr(signal.direction, "value") else str(signal.direction)

        if order is None:
            # Defensive: the spot feed currently never returns None, but if
            # a future change makes it so, treat it as NOT_CONNECTED rather
            # than crashing the engine.
            return LiveExecutionOutcome(
                status=LiveExecutionStatus.NOT_CONNECTED,
                order=None,
                symbol=signal.symbol,
                direction=direction_str,
                strategy_id=strategy_id,
                reason="order_is_none",
            )

        status = getattr(order, "status", None)
        reason = getattr(order, "reason", "") or ""

        if status == OrderStatus.REJECTED:
            return LiveExecutionOutcome(
                status=LiveExecutionStatus.REJECTED,
                order=order,
                symbol=signal.symbol,
                direction=direction_str,
                strategy_id=strategy_id,
                reason=reason or "rejected",
            )

        if status == OrderStatus.CANCELLED:
            return LiveExecutionOutcome(
                status=LiveExecutionStatus.CANCELLED,
                order=order,
                symbol=signal.symbol,
                direction=direction_str,
                strategy_id=strategy_id,
                reason=reason or self._CANCELLED_REASON,
            )

        if status == OrderStatus.FILLED:
            return LiveExecutionOutcome(
                status=LiveExecutionStatus.FILLED,
                order=order,
                symbol=signal.symbol,
                direction=direction_str,
                strategy_id=strategy_id,
                reason=reason or "order_filled",
            )

        if reason == self._TIMEOUT_REASON:
            return LiveExecutionOutcome(
                status=LiveExecutionStatus.TIMEOUT,
                order=order,
                symbol=signal.symbol,
                direction=direction_str,
                strategy_id=strategy_id,
                reason=reason,
            )

        # Card ce6de98d (B): indeterminate timeout semantics. The spot feed
        # leaves order.status = PENDING and tags reason =
        # "indeterminate_awaiting_event" when event.wait expires but the
        # order may still arrive via late_fill_registry. We classify this
        # as TIMEOUT with the indeterminate reason so _process_live_outcome
        # can bump the new signals_indeterminate counter (instead of
        # signals_sent, which conflates genuine SENT with TIMEOUT). The
        # late-fill callback path still upgrades to FILLED if the broker
        # eventually confirms the fill.
        if reason == self._INDETERMINATE_REASON:
            return LiveExecutionOutcome(
                status=LiveExecutionStatus.TIMEOUT,
                order=order,
                symbol=signal.symbol,
                direction=direction_str,
                strategy_id=strategy_id,
                reason=reason,
            )

        if reason == self._NOT_CONNECTED_REASON:
            return LiveExecutionOutcome(
                status=LiveExecutionStatus.NOT_CONNECTED,
                order=order,
                symbol=signal.symbol,
                direction=direction_str,
                strategy_id=strategy_id,
                reason=reason,
            )

        # PENDING without a known failure reason: order was sent, awaiting
        # the cTrader execution event.  We classify this as SENT and rely
        # on the late-fill callback to upgrade it to FILLED if the event
        # arrives after event.wait() returned.
        return LiveExecutionOutcome(
            status=LiveExecutionStatus.SENT,
            order=order,
            symbol=signal.symbol,
            direction=direction_str,
            strategy_id=strategy_id,
            reason=reason,
        )

    def _resolve_order_manager(self):
        """Return the live ``OrderManager`` instance, or ``None`` in paper mode.

        Sprint Task 1.3 (card a7b8e896) helper: F1 (immediate amend) and
        F2 (late-fill amend) both need to call
        :meth:`OrderManager.update_position_tp_levels` so that TP2/TP3
        are stored on the Position after the broker amend succeeds.  In
        live mode the engine always builds a :class:`PaperTrader` (and
        therefore an OrderManager) so the typical return is the
        live-mode manager; in paper mode no OrderManager is constructed
        and this returns ``None`` so the caller can short-circuit.

        The accessor is intentionally permissive — direct attribute,
        property, or ``_paper_trader`` indirection all work — because
        test scaffolding sometimes swaps one of these out.
        """
        # Direct attribute override (test scaffolding / future refactor)
        om = getattr(self, "_order_manager", None)
        if om is not None:
            return om
        # Property/indirection via PaperTrader (the production path)
        paper = getattr(self, "_paper_trader", None)
        if paper is not None:
            return getattr(paper, "_order_manager", None)
        return None

    # ── Card 51f6e373 (D4): post-fill server-truth SL verification ────────

    def _schedule_post_fill_sl_verify(self, position_id: int, order_id: str) -> None:
        """Spawn a daemon verifier for one late-filled position (non-blocking).

        Deduped per position id (a repeated late-fill callback for the same
        position must not double-alert). The thread NEVER blocks the fill
        hot path and NEVER raises out — the engine loop is untouchable.
        """
        with self._post_fill_sl_lock:
            if position_id in self._post_fill_sl_verified:
                return
            self._post_fill_sl_verified.add(position_id)
        threading.Thread(
            target=self._verify_position_sl_post_fill,
            args=(position_id, order_id),
            name=f"sl-verify-{position_id}",
            daemon=True,
        ).start()

    def _verify_position_sl_post_fill(self, position_id: int, order_id: str) -> None:
        """Server-truth SL check for ONE filled position (deferred/async).

        Reads the broker's open-position set through the IPC client
        (SINGLE-SESSION RULE — never a second cTrader connection), then:

        * position absent from the server set → already closed → INFO, done;
        * server SL present → the "order-level SL/TP stands" assumption is
          CONFIRMED (verified, not assumed) → INFO, done;
        * server SL absent → FAIL LOUD: ERROR log + alert row on the shared
          ops stream + ``ForwardTestHealth.post_fill_sl_verify_missing``.

        Broker-unreachable paths log loudly with state UNKNOWN and touch
        NOTHING — no fabricated pass, no fabricated failure (the ops
        watchdog sweep is the backstop).
        """
        try:
            from ctrader_broker.client import BrokerClient
            from ctrader_broker.errors import (
                BrokerProtocolError,
                BrokerUnavailableError,
            )

            client = BrokerClient(timeout_s=30.0)
            try:
                snap = client.positions()
            except BrokerUnavailableError as exc:
                logger.error(
                    "[SL-VERIFY] post-fill verification for position %s "
                    "(order %s) could not run — broker unavailable: %s "
                    "(state UNKNOWN; the ops watchdog sweep is the backstop; "
                    "no fabricated pass)",
                    position_id, order_id, exc,
                )
                return
            except BrokerProtocolError as exc:
                logger.error(
                    "[SL-VERIFY] post-fill verification for position %s "
                    "(order %s) failed — broker protocol error (%s): %s "
                    "(state UNKNOWN; no fabricated pass)",
                    position_id, order_id, exc.error_code, exc,
                )
                return
            rows = [r for r in (snap.get("positions") or []) if isinstance(r, dict)]
            row = next(
                (r for r in rows if str(r.get("position_id")) == str(position_id)),
                None,
            )
            if row is None:
                logger.info(
                    "[SL-VERIFY] position %s (order %s) no longer in the "
                    "server open set — closed; nothing to verify",
                    position_id, order_id,
                )
                return
            sl_server = row.get("sl")
            sl_ok = sl_server not in (None, "", 0)
            try:
                sl_ok = sl_ok and float(sl_server) > 0
            except (TypeError, ValueError):
                sl_ok = False
            if sl_ok:
                logger.info(
                    "[SL-VERIFY] position %s (order %s) CONFIRMED server-side "
                    "SL=%s — order-level SL/TP stands (VERIFIED, not assumed)",
                    position_id, order_id, sl_server,
                )
                return
            # FAIL LOUD: verified-missing server SL (positive evidence).
            self._health.post_fill_sl_verify_missing += 1
            logger.error(
                "[SL-VERIFY] NAKED POSITION CONFIRMED: position %s (order %s) "
                "is open server-side with NO SL (sl=%r) — the order-level "
                "SL/TP assumption FAILED; remediate via "
                "scripts/ops/remediate_position_sl.py (alert row written)",
                position_id, order_id, sl_server,
            )
            self._append_sl_alert(
                {
                    "severity": "CRITICAL",
                    "category": "post_fill_sl_missing",
                    "position_id": position_id,
                    "order_id": order_id,
                    "symbol": row.get("symbol"),
                    "side": row.get("side"),
                    "sl_server": sl_server,
                    "tp_server": row.get("tp"),
                }
            )
        except Exception:  # noqa: BLE001 — the verifier must never take down the engine
            logger.exception(
                "[SL-VERIFY] unexpected verifier failure for position %s "
                "(order %s) — contained",
                position_id, order_id,
            )

    def _append_sl_alert(self, entry: dict) -> None:
        """Append one alert row to the shared ops stream (fail-contained)."""
        try:
            path = Path(self._position_sl_alerts_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "source": "forward_test_engine",
                **entry,
            }
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(payload) + "\n")
        except OSError:
            logger.exception(
                "[SL-VERIFY] alert row write failed (alert payload: %s)", entry
            )

    def _resolve_late_fill_threshold(self) -> float:
        """Card 05b0d356: late-fill classification threshold in seconds.

        Reads ``ForwardTestConfig.late_fill_threshold_s`` with a loud-safe
        fallback to the class default (30.0s — the broker feed's order
        timeout window). Malformed values (test scaffolding mocks, config
        typos) fall back instead of crashing the callback path; non-positive
        values fall back too (a zero/negative threshold would brand every
        callback-resolved fill late — the pre-fix misfire).
        """
        raw = getattr(getattr(self, "_config", None), "late_fill_threshold_s", None)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return self._LATE_FILL_LATENCY_THRESHOLD_S
        if value > 0.0:
            return value
        return self._LATE_FILL_LATENCY_THRESHOLD_S

    def _register_late_fill_callbacks(
        self,
        order,
        signal: CTraderTradeSignal,
        strategy_id: str,
        dispatched_monotonic: Optional[float] = None,
        wire_sl: Optional[float] = None,
        wire_tp: Optional[float] = None,
    ) -> None:
        """Register one-shot callbacks so a late execution event upgrades SENT
        or TIMEOUT outcomes to a definitive terminal state.

        The spot feed's ``event.wait(timeout)`` in ``new_order`` has a race
        window: it can return False (timeout) *just* before the execution
        event arrives.  When that happens, the engine sees a TIMEOUT or SENT
        outcome but the broker has a real fill.  Without this callback
        registration, the engine would log the failure and never update
        ``_live_fill_count`` or release correlation / risk — the position
        would silently leak.

        We register ``on_order_filled`` / ``on_order_rejected`` /
        ``on_order_cancelled`` callbacks that look up the pending outcome by
        ``order.order_id``, update the counters, and free the slots.  Each
        callback also self-removes after firing so it does not fire twice.

        ``dispatched_monotonic`` (rework r1 F1) is the DISPATCH clock,
        captured in the execute path BEFORE ``new_order`` submits — the
        execute call sites thread it in so ``fill_latency_s`` measures
        "fill application minus dispatch". Callers that omit it (legacy /
        direct test seams) fall back to registration time so the closure
        can never crash; only the threaded value is the honest baseline on
        the TIMEOUT path, where registration lags dispatch by the full
        ``event.wait`` window.
        """
        feed = self._market_feed
        if feed is None:
            return
        if not hasattr(feed, "register_callback"):
            return

        order_id = getattr(order, "order_id", "")

        # Register by object identity, not order_id: BrokerSpotFeed returns a
        # pending Order before the broker reply assigns its bk-* id.  The same
        # object is re-keyed by the adapter, so a callback installed now can
        # still observe the later terminal event (including the early-event
        # path that is applied during re-key).
        registration_key = id(order)
        self._pending_outcome_keys = getattr(self, "_pending_outcome_keys", set())
        if registration_key in self._pending_outcome_keys:
            return
        self._pending_outcome_keys.add(registration_key)

        direction_str = signal.direction.value if hasattr(signal.direction, "value") else str(signal.direction)

        fired = [False]  # mutable flag so closure can self-dedupe

        # Card 05b0d356: measure REAL fill latency from dispatch and gate
        # the 'late' classification on it. The timeout event alone must
        # never brand a fill 'late' — with the non-blocking submit the
        # callback seam resolves sub-second fills too (T0 00:30:03Z: real
        # latency <1s, falsely labeled late because the label keyed off
        # the tracker's 00:30:33Z timeout instead of measured latency).
        # Rework r1 (F1): the clock is the threaded DISPATCH value
        # (captured pre-new_order at the execute call sites), not a fresh
        # registration-time monotonic — that collapsed TIMEOUT-path
        # latency to ~0. Omitted clock falls back to registration time
        # (legacy callers) so the seam never crashes.
        late_threshold_s = self._resolve_late_fill_threshold()
        if dispatched_monotonic is None:
            dispatched_monotonic = time.monotonic()

        def _release_late(rv_status: LiveExecutionStatus, *args, **kwargs):
            # Dedupe: each late-fill closure can fire from any of the three
            # registered events (filled/rejected/cancelled) for ANY order's
            # execution event. Self-dedupe with a closure flag and only act
            # if the incoming event matches this Order object (or its id once
            # the broker has assigned one).
            if fired[0]:
                return
            if not args:
                return
            cb_order = args[0]
            cb_order_id = getattr(cb_order, "order_id", "")
            current_order_id = getattr(order, "order_id", "") or order_id
            if cb_order is not order:
                if not current_order_id or cb_order_id != current_order_id:
                    return
            fired[0] = True
            self._pending_outcome_keys.discard(registration_key)

            # Extract cTrader's positionId from the execution event for the
            # amend_sl_tp call. The proto execution event carries the real
            # position ID on order.positionId / position.positionId / deal.positionId.
            ctrader_position_id = None
            message = args[1] if len(args) > 1 else None
            # Card 631e2c1f: stale-order registry closing record for the
            # terminal state. Own try/except — a write failure is one
            # warning line and can never touch the fill handling.
            try:
                from .stale_orders import close_stale_order

                # Rework r2 (F2): close keys on the stable registry key;
                # the broker-id fallback is kept only for this closure's
                # own matching logic, never as the registry close key.
                _rk = getattr(self, "_stale_order_keys", {}).get(id(order))
                if _rk:
                    # Rework r3 (F1): durable-time pop via on_durable; a
                    # failed queued write leaves the mapping intact.
                    close_stale_order(
                        self,
                        _rk,
                        rv_status,
                        message,
                        client_order_id=cb_order_id
                        or current_order_id
                        or order_id,
                        on_durable=lambda: getattr(
                            self, "_stale_order_keys", {}
                        ).pop(id(order), None),
                    )
            except Exception as exc:  # noqa: BLE001 — registry write is best-effort
                logger.warning(
                    "stale-order registry close failed (order %s): %s",
                    cb_order_id or order_id,
                    exc,
                )
            if message is not None:
                # Live IPC shape (card 79b6a92a secondary): args[1] is the
                # broker feed's event DICT, not the proto object — its
                # position_id (when the fill event carries one) is a
                # snake_case key and the proto-style attribute walk below
                # never sees it. Read the dict key first when the message
                # is dict-shaped; proto objects have no .get and dicts have
                # no .order/.position attributes, so the two shapes are
                # mutually exclusive and each path stays honest.
                # isinstance(dict) is the discriminator, NOT a callable-.get
                # probe: a callable-.get test misfires on proto-shaped test
                # doubles (MagicMock auto-attrs .get and int(mock) == 1).
                if isinstance(message, dict):
                    pid = message.get("position_id")
                    if pid is not None:
                        try:
                            pid_int = int(pid)
                            if pid_int != 0:
                                ctrader_position_id = pid_int
                        except (ValueError, TypeError):
                            pass
                if ctrader_position_id is None:
                    order_payload = getattr(message, "order", None)
                    position_payload = getattr(message, "position", None)
                    deal_payload = getattr(message, "deal", None)
                    for source in (order_payload, position_payload, deal_payload):
                        pid = getattr(source, "positionId", None)
                        if pid is not None:
                            try:
                                pid_int = int(pid)
                                if pid_int != 0:
                                    ctrader_position_id = pid_int
                                    break
                            except (ValueError, TypeError):
                                # positionId is not an integer (e.g. UUID-like clientOrderId)
                                continue
                    if ctrader_position_id is None:
                        # Card 06e90a1a: the adapter's applied Order carries
                        # position_id (set in BrokerSpotFeed._apply_order_event)
                        # even when the forwarded IPC dict lacks the proto-style
                        # .positionId payloads parsed above — that shape mismatch
                        # is exactly why id-dropped verdicts lost the id. The
                        # fallback feeds mapping / close-path / sizer release and
                        # live emission; SL/TP attach stays separately gated by
                        # ForwardTestConfig.late_fill_attach_sl_tp (default OFF).
                        pid = getattr(cb_order, "position_id", None)
                        if pid is not None:
                            try:
                                pid_int = int(pid)
                                if pid_int != 0:
                                    ctrader_position_id = pid_int
                            except (ValueError, TypeError):
                                pass

            with self._lock:
                if rv_status == LiveExecutionStatus.FILLED:
                    self._health.live_fills += 1
                    self._health.signals_traded += 1
                    self._health.signals_pending = max(0, self._health.signals_pending - 1)
                    # Backward-compat: keep _live_fill_count in sync.
                    self._live_fill_count = self._health.live_fills
                    # Reconciliation defense: if the synchronous TIMEOUT path
                    # spuriously bumped signals_failed_live before this late
                    # fill arrived, undo that increment here. Bounded at zero
                    # so the counter can never go negative. This pairs with
                    # the launcher's fix that stops the synchronous path from
                    # bumping signals_failed_live for TIMEOUT (which is an
                    # awaiting-ack state, not a terminal failure).
                    self._health.signals_failed_live = max(0, self._health.signals_failed_live - 1)
                    # Card 05b0d356: 'Late fill' fires only on MEASURED
                    # latency over the threshold — never on the tracker's
                    # timeout alone. The real latency is recorded either way
                    # so the journal shows the true dispatch→fill distance.
                    fill_latency_s = time.monotonic() - dispatched_monotonic
                    if fill_latency_s > late_threshold_s:
                        logger.info(
                            "Late fill detected for order %s (%s %s) — live_fills=%d "
                            "fill_latency=%.3fs (threshold=%.1fs)",
                            current_order_id,
                            direction_str,
                            signal.symbol,
                            self._health.live_fills,
                            fill_latency_s,
                            late_threshold_s,
                        )
                    else:
                        # On-time resolution through the callback seam: the
                        # fill landed inside the latency window (the sync
                        # classifier structurally cannot observe it —
                        # new_order is non-blocking, classification precedes
                        # the verdict). This is NOT a late fill.
                        logger.info(
                            "Live fill resolved via callback (on-time): order %s "
                            "(%s %s) — live_fills=%d fill_latency=%.3fs "
                            "(threshold=%.1fs)",
                            current_order_id,
                            direction_str,
                            signal.symbol,
                            self._health.live_fills,
                            fill_latency_s,
                            late_threshold_s,
                        )
                    # Card 568cdccf: late fills must reach B1a live emission
                    # even when this verdict message dropped the cTrader
                    # positionId (the mapping call below is a silent no-op
                    # without a usable id, so the fill-row hook at
                    # register_position_mapping never fires — the dominant
                    # post-non-blocking-IPC fill mode). EMISSION-ONLY: this
                    # never gates or changes SL/TP attach —
                    # ctrader_position_id remains the sole attach trigger
                    # and order-level SL/TP already protects these
                    # positions. Notify runs BEFORE the mapping registration
                    # so the emitted row carries the full order + position
                    # identity; with a usable id both share the
                    # fill:<position_id> key (mapping emission then dedupes
                    # while the mapping itself still registers); without one
                    # the row keys on order identity
                    # (fill:late:<order_id>).
                    _late_blend_runner = getattr(self, "_blend_runner", None)
                    if _late_blend_runner is not None and hasattr(
                        _late_blend_runner, "notify_late_fill"
                    ):
                        try:
                            _late_blend_runner.notify_late_fill(
                                order_id=str(current_order_id),
                                symbol=str(signal.symbol),
                                direction=direction_str,
                                entry_ts=getattr(signal, "timestamp", None),
                                strategy=str(getattr(signal, "strategy_id", "") or ""),
                                position_id=ctrader_position_id,
                                entry_price=getattr(signal, "entry_price", None),
                                # Card 87a0d80a: the ledger fill row must record
                                # the WIRE SL/TP the broker actually received
                                # (inline values, incl. ladder far-TP relocation),
                                # not the strategy target. Falls back to the
                                # signal values only for legacy seams that call
                                # this method without the threaded wire values.
                                sl_price=(
                                    wire_sl if wire_sl is not None
                                    else getattr(signal, "stop_loss", None)
                                ),
                                tp_price=(
                                    wire_tp if wire_tp is not None
                                    else getattr(signal, "take_profit_1", None)
                                ),
                                # Card 87a0d80a r2: the row also records the
                                # pre-relocation STRATEGY targets so ops can
                                # see both wire and intent on one row.
                                strategy_sl_price=getattr(signal, "stop_loss", None),
                                strategy_tp_price=getattr(signal, "take_profit_1", None),
                                risk_amount=getattr(signal, "risk_amount", None),
                                lots=getattr(signal, "volume", None),
                            )
                        except Exception as emit_err:
                            logger.error(
                                "B1a late-fill emission failed for order %s (non-fatal): %r",
                                current_order_id,
                                emit_err,
                            )
                    # Phase 1A audit §5.4 fix: wire the cTrader
                    # positionId → blend signal_id mapping so the close
                    # path can release sizer risk. Without this, the
                    # first live close would leak a sizer risk slot.
                    self._register_blend_position_mapping(
                        signal, ctrader_position_id,
                        wire_sl=wire_sl, wire_tp=wire_tp,
                    )
                    # Card 562710ed: ladder registration for late-arriving
                    # live fills (same seam as the synchronous FILLED path).
                    # Card 1e954c2e: wire_tp is the relocated TP the ledger
                    # fill row records (87a0d80a) — E1 evidence source.
                    self._register_ladder_position_live(
                        signal, ctrader_position_id,
                        getattr(order, "volume", None),
                        wire_tp=wire_tp,
                    )
                    # Attach SL/TP via position amend. The synchronous FILLED
                    # path does this in execute_live_order, but late fills
                    # arrive via this callback path and were previously left
                    # naked without risk protection.
                    if (
                        signal.stop_loss is not None
                        and signal.take_profit_1 is not None
                        and self._market_feed is not None
                        and isinstance(ctrader_position_id, int)
                        and ctrader_position_id != 0
                        # Card 06e90a1a: late-path SL/TP amend is explicitly
                        # flag-gated (default OFF — order-level SL/TP already
                        # protects these positions). The propagated positionId
                        # is otherwise used for mapping / close / sizer / live
                        # emission only.
                        and getattr(
                            getattr(self, "_config", None),
                            "late_fill_attach_sl_tp",
                            False,
                        )
                    ):
                        try:
                            symbol_id = self._market_feed.resolve_symbol_id(signal.symbol)
                            # Bounded retry (defense in depth — the inline
                            # attach on the sync path is the primary fix;
                            # late fills reach this branch via the fill
                            # callback). 3 attempts with linear backoff
                            # handles transient broker issues without
                            # spamming.
                            amended = False
                            for attempt in range(3):
                                amended = self._market_feed.amend_sl_tp(
                                    ctrader_position_id,
                                    signal.stop_loss,
                                    signal.take_profit_1,
                                    symbol_id=symbol_id,
                                )
                                if amended:
                                    break
                                time.sleep(0.2 * (attempt + 1))
                            if amended:
                                logger.info(
                                    "Late SL/TP attached to position %s (order %s): sl=%.5f tp=%.5f",
                                    ctrader_position_id,
                                    current_order_id,
                                    signal.stop_loss,
                                    signal.take_profit_1,
                                )
                                # F2 fix (Sprint Task 1.3, card a7b8e896):
                                # mirror the F1 immediate-path fix — store
                                # TP2/TP3 on the Position after amend
                                # success so position_monitor can ratchet
                                # (Task 1.5).  cTrader's amend proto only
                                # accepts one TP; TP2/TP3 are client-side
                                # tracking fields.
                                tp2 = getattr(signal, "take_profit_2", None)
                                tp3 = getattr(signal, "take_profit_3", None)
                                if tp2 is not None or tp3 is not None:
                                    order_manager = self._resolve_order_manager()
                                    if order_manager is not None:
                                        stored = order_manager.update_position_tp_levels(
                                            ctrader_position_id,
                                            tp2,
                                            tp3,
                                        )
                                        if not stored:
                                            logger.warning(
                                                "F2: TP2/TP3 not stored on Position %s — "
                                                "TP ratcheting will not activate (non-fatal)",
                                                ctrader_position_id,
                                            )
                                    else:
                                        logger.warning(
                                            "F2: no OrderManager available — TP2/TP3 cannot be "
                                            "stored on Position %s (non-fatal)",
                                            ctrader_position_id,
                                        )
                            else:
                                # Card eb92edda: every amend attempt was
                                # refused — the position has NO SL/TP on the
                                # server. A late fill has no TP1 to "remain
                                # on"; fall through to the deferred
                                # server-truth SL verify (same seam as the
                                # flag-OFF path).
                                logger.warning(
                                    "Late SL/TP attach FAILED for position %s (order %s) — "
                                    "amend_sl_tp returned False after 3 attempts; SL/TP NOT "
                                    "attached, TP2/TP3 NOT stored; deferred server-truth SL "
                                    "verification scheduled (card 51f6e373 D4)",
                                    ctrader_position_id,
                                    current_order_id,
                                )
                                self._schedule_post_fill_sl_verify(
                                    ctrader_position_id, current_order_id
                                )
                        except Exception as amend_err:
                            # Card eb92edda: an attach exception still means
                            # NO SL/TP on the server — fall through to the
                            # deferred verify instead of only logging.
                            logger.warning(
                                "Late SL/TP attach ERROR for position %s (order %s): %r — "
                                "SL/TP NOT attached; deferred server-truth SL verification "
                                "scheduled (card 51f6e373 D4)",
                                ctrader_position_id,
                                current_order_id,
                                amend_err,
                            )
                            self._schedule_post_fill_sl_verify(
                                ctrader_position_id, current_order_id
                            )
                    elif rv_status == LiveExecutionStatus.FILLED and signal.stop_loss is not None:
                        # Card 79b6a92a secondary: the attach branch above is
                        # flag-gated (06e90a1a, default OFF) — reaching this
                        # elif does NOT mean the id was missing. Distinguish
                        # honestly: id present + flag OFF = a config state
                        # (info, order-level SL/TP stands); id actually
                        # missing = the original warning (accurate).
                        if (
                            isinstance(ctrader_position_id, int)
                            and ctrader_position_id != 0
                        ):
                            # Follow-up 1b (card eb92edda): log the truth on
                            # BOTH sides. With the flag ON the attach arm was
                            # not entered because a precondition is missing
                            # (market feed / first take-profit) — say so. With
                            # the flag OFF the historic config-state text is
                            # asserted byte-identical by
                            # tests/unit/execution/test_live_roster_blend_attach.py.
                            _lf_flag_on = getattr(
                                getattr(self, "_config", None),
                                "late_fill_attach_sl_tp",
                                False,
                            )
                            if _lf_flag_on:
                                _lf_missing = [
                                    label
                                    for label, gone in (
                                        ("market feed", self._market_feed is None),
                                        (
                                            "first take-profit",
                                            signal.take_profit_1 is None,
                                        ),
                                    )
                                    if gone
                                ]
                                logger.info(
                                    "Late SL/TP attach NOT attempted "
                                    "(late_fill_attach_sl_tp=true; precondition "
                                    "missing: %s) for position %s (order %s) — "
                                    "deferred server-truth SL verification "
                                    "scheduled (card 51f6e373 D4)",
                                    " and ".join(_lf_missing),
                                    ctrader_position_id,
                                    current_order_id,
                                )
                            else:
                                logger.info(
                                    "Late SL/TP amend disabled (late_fill_attach_sl_tp=False) "
                                    "for position %s (order %s) — order-level SL/TP is "
                                    "an ASSUMPTION: deferred server-truth SL verification "
                                    "scheduled (card 51f6e373 D4)",
                                    ctrader_position_id,
                                    current_order_id,
                                )
                            # Card 51f6e373 (D4): the "stands" above was the
                            # incident's root assumption — 306092629 ran naked
                            # while the log claimed protected. VERIFY instead:
                            # deferred/async, never blocking the hot path.
                            self._schedule_post_fill_sl_verify(
                                ctrader_position_id, current_order_id
                            )
                        else:
                            logger.warning(
                                "Late fill for order %s but no cTrader positionId — SL/TP skipped",
                                current_order_id,
                            )
                elif rv_status in (
                    LiveExecutionStatus.REJECTED,
                    LiveExecutionStatus.CANCELLED,
                    LiveExecutionStatus.NOT_CONNECTED,
                    LiveExecutionStatus.TIMEOUT,
                ):
                    self._health.signals_failed_live += 1
                    self._health.signals_pending = max(0, self._health.signals_pending - 1)
                    # Surface the broker errorCode in health output (card 45aad19f).
                    late_reason = getattr(message, "description", "") or rv_status.value
                    if late_reason:
                        short_code = late_reason.split(":")[0].split("_")[0].strip() or late_reason
                        self._health.last_rejection_errorcode = short_code
                        self._health.rejection_breakdown[short_code] = (
                            self._health.rejection_breakdown.get(short_code, 0) + 1
                        )
                    logger.warning(
                        "Late outcome for order %s: %s (%s %s) reason=%s",
                        current_order_id,
                        rv_status.value,
                        direction_str,
                        signal.symbol,
                        late_reason,
                    )
            # Free correlation / risk on the launcher side, if it exists.
            gate = getattr(self, "_correlation_gate", None)
            if gate is not None and rv_status != LiveExecutionStatus.FILLED:
                try:
                    gate.release(signal.symbol, direction_str)
                except Exception:  # noqa: S110 — best-effort correlation gate release on launcher side; state will be re-resolved on next signal
                    pass
            blend_runner = getattr(self, "_blend_runner", None)
            if blend_runner is not None and rv_status != LiveExecutionStatus.FILLED:
                try:
                    # Delegate to canonical helper — never construct the
                    # id locally (Phase 5 regression fix).
                    signal_id = blend_runner.make_signal_id(signal)
                    if hasattr(blend_runner, "cancel_risk"):
                        blend_runner.cancel_risk(
                            signal_id,
                            getattr(
                                signal,
                                "risk_amount",
                                self._config.starting_balance * 0.01,
                            ),
                        )
                except Exception:  # noqa: S110 — best-effort blend_runner.cancel_risk rollback; signal rejection is final
                    pass

        def _register(event_name: str, callback) -> None:
            try:
                feed.register_callback(event_name, callback, order=order)
            except TypeError as exc:
                # OpenApiSpotFeed predates order-scoped registration. Keep
                # that feed's global callback compatibility while BrokerSpotFeed
                # uses the atomic order-scoped path above.
                if "order" not in str(exc):
                    raise
                feed.register_callback(event_name, callback)

        try:
            callbacks = {
                "on_order_filled": lambda *a, **k: _release_late(LiveExecutionStatus.FILLED, *a, **k),
                "on_order_rejected": lambda *a, **k: _release_late(LiveExecutionStatus.REJECTED, *a, **k),
                "on_order_cancelled": lambda *a, **k: _release_late(LiveExecutionStatus.CANCELLED, *a, **k),
            }
            atomic_register = getattr(feed, "register_order_callbacks_atomic", None)
            if atomic_register is not None:
                atomic_register(callbacks, order)
            else:
                for event_name, callback in callbacks.items():
                    _register(event_name, callback)
        except Exception as exc:
            # Best-effort: if the feed has been stopped or the callback path
            # raises, fall back to logging so we don't crash the engine.
            logger.warning(
                "Could not register late-fill callbacks for order %s: %s",
                order_id,
                exc,
            )

    def _evaluate_strategies(self, symbol: str):
        if self._live_adapter is None:
            return

        # Kill switch gate — checked before any strategy evaluation
        if getattr(self, "_kill_switch", None) and self._kill_switch.is_globally_killed():
            logger.debug("Kill switch active — skipping strategy evaluation")
            return

        # T5: Rejection circuit breaker — cooldown check
        if time.monotonic() < self._rejection_cooldown_until:
            logger.debug("Rejection cooldown active, skipping evaluation")
            return

        if not self._eval_semaphore.acquire(blocking=False):
            logger.debug("Evaluation already in progress — skipping")
            return

        try:
            # Card 8a5394f9: wave-5 demo judge — evaluate demotion rules and
            # refresh the disabled-strategy cache at each bar close (no-op
            # unless the demo subsystem is active; failures are non-fatal).
            # Local alias so mypy narrows the optional runtime (a getattr
            # guard does not narrow the attribute access — union-attr here).
            demo_judge = getattr(self, "_demo_judge", None)
            if demo_judge is not None:
                try:
                    demo_judge.on_bar_close()
                except Exception as demo_exc:
                    logger.warning("demo judge bar-close eval failed (non-fatal): %s", demo_exc)

            # Build per-timeframe bar snapshots
            tf_bars: dict[int, list[Bar]] = {}
            with self._lock:
                for tf in self._required_timeframes:
                    key = self._bar_key(symbol, tf)
                    bars = list(self._bars.get(key, []))
                    tf_bars[tf] = bars

            # Defensive: verify no forming bars leaked into evaluation
            for tf_key in tf_bars:
                forming = self._current_bar.get(tf_key)
                if forming is not None and tf_bars[tf_key]:
                    if forming.time == tf_bars[tf_key][-1].time:
                        logger.error(
                            "Bar-close invariant violated: forming bar leaked into evaluation for %s",
                            tf_key,
                        )
                        tf_bars[tf_key] = tf_bars[tf_key][:-1]  # remove the leaked bar

            if not any(tf_bars.values()):
                return

            # S1: Bar eval triggered — confirm evaluation IS being called
            logger.info(
                "[S1] Bar eval triggered: symbol=%s bars_15m=%d bars_60m=%d",
                symbol,
                len(tf_bars.get(15, [])),
                len(tf_bars.get(60, [])),
            )

            # Record evaluation attempt for error-rate monitor
            self._eval_timestamps.append(time.monotonic())

            # Resolve each strategy's timeframe
            strategy_tf_map: dict[str, int] = {}
            for s in self._strategies:
                strategy_tf_map[s.name] = self._strategy_timeframes.get(s.name, self._config.bar_period_minutes)

            # Card 2079fe09 F2 (Rin r1): resolve each strategy's OWN symbol
            # scope (strategy.symbols, else strategy.config.symbol) so a
            # triggering symbol never evaluates foreign-symbol strategies —
            # MarketState carries no symbol and adapter sanity bounds are
            # per-symbol (the XAUUSD bound admits forex prices).
            def _strategy_symbol_scope(strategy):
                syms = getattr(strategy, "symbols", None) or []
                if syms:
                    return {str(s).upper().replace("/", "") for s in syms}
                cfg_sym = getattr(getattr(strategy, "config", None), "symbol", None)
                if cfg_sym:
                    return {str(cfg_sym).upper().replace("/", "")}
                return None  # unrestricted (legacy)

            strategy_symbol_scope: dict[str, set[str] | None] = {
                s.name: _strategy_symbol_scope(s) for s in self._strategies
            }

            # Per-strategy evaluation with correct timeframe bars
            for strategy in self._strategies:
                tf = strategy_tf_map[strategy.name]

                scope = strategy_symbol_scope[strategy.name]
                norm_symbol = symbol.upper().replace("/", "")
                if scope is not None and norm_symbol not in scope:
                    logger.debug(
                        "Strategy %s not scoped to %s — skipped (symbol filter)",
                        strategy.name,
                        symbol,
                    )
                    continue

                bars = tf_bars.get(tf, [])

                # Per-timeframe evaluation threshold (Rei #7)
                if len(bars) < self._config.min_bars_for_evaluation:
                    continue

                _latest = bars[-1] if bars else None
                _session = determine_session(_latest.time) if _latest else SessionType.OUTSIDE
                state = MarketState(bars=bars, current_session=_session)
                # Card d1e6ec34: close time of the last CLOSED bar this
                # evaluation runs on (Bar.time is the period start). None
                # when no closed bar — the record then writes null + one
                # warning, never wall-clock time.
                _bar_close_time = (
                    _latest.time + timedelta(minutes=int(tf))
                    if _latest is not None else None
                )

                # T5: Capture risk block count before evaluation
                _pre_risk_blocks = self._paper_trader.get_stats().signals_blocked_by_risk if self._paper_trader else 0

                try:
                    # Card 2079fe09 F2 (Rin r1): evaluate ONLY this
                    # strategy's adapter for THIS symbol. The old
                    # evaluate_all_strategies({symbol: state}) call ran
                    # every adapter against a state built from the
                    # triggering symbol's bars — on a mixed-symbol roster
                    # the XAUUSD adapter's gold-scale sanity bound admits
                    # forex prices, so a foreign-symbol break could fire a
                    # wrong-symbol XAUUSD order.
                    adapter = self._live_adapter.get_adapter(strategy.name, symbol)
                    if adapter is None:
                        # Card b761beaf rin-r1 MEDIUM-1: dead evaluation is
                        # a loud condition — warn ONCE per (strategy,
                        # symbol) (was DEBUG; the silence hid the
                        # strict-pairing blast radius).
                        warn_key = (strategy.name, symbol)
                        if warn_key not in self._warned_missing_adapters:
                            self._warned_missing_adapters.add(warn_key)
                            logger.warning(
                                "No adapter for %s on %s — strategy evaluates "
                                "NOTHING (strict pairing: strategy declares no "
                                "matching .symbols)",
                                strategy.name,
                                symbol,
                            )
                        signals = []
                    else:
                        result = adapter.evaluate_and_trade(
                            state,
                            spread=self._current_spread,
                            bid=self._current_bid,
                            ask=self._current_ask,
                            bar_close_time=_bar_close_time,
                        )
                        signals = [result] if result is not None else []
                except Exception as exc:
                    with self._lock:
                        self._health.evaluation_errors += 1
                    self._eval_errors.append(time.monotonic())
                    logger.error(
                        "Strategy %s evaluation error (total=%d): %s",
                        strategy.name,
                        self._health.evaluation_errors,
                        exc,
                        exc_info=True,
                    )
                    continue

                # S1: Per-strategy diagnostic counters
                self._strategy_eval_counts[strategy.name] += 1
                if not signals:
                    self._strategy_no_signal_counts[strategy.name] += 1
                self._strategy_last_eval[strategy.name] = time.monotonic()

                # S1: INFO-level per-strategy eval log
                # Includes a `reason` field on no_signal so log greps can
                # distinguish:
                #   - no_signal reason=strategy_conditions_not_met  (normal)
                #   - no_signal reason=no_adapter_for_symbol         (config gap)
                #   - no_signal reason=confidence_below_threshold    (filtered)
                # The DEBUG-level line below provides additional bar/spread
                # context for diagnosing why a strategy stopped firing.
                no_signal_reason = "n/a"
                if not signals:
                    no_signal_reason = "strategy_conditions_not_met"
                    # Last-bar snapshot for diagnosing "why no signal"
                    _last_bar = bars[-1] if bars else None
                    _last_bar_time = _last_bar.time.isoformat() if _last_bar else "none"
                    logger.debug(
                        "[S1] no_signal reason=%s strategy=%s symbol=%s "
                        "bar_count=%d last_bar_time=%s last_eval_ts=%.0f",
                        no_signal_reason,
                        strategy.name,
                        symbol,
                        len(bars),
                        _last_bar_time,
                        self._strategy_last_eval[strategy.name],
                    )
                logger.info(
                    "[S1] Strategy %s: eval #%d, signals=%d, total_no_signal=%d reason=%s",
                    strategy.name,
                    self._strategy_eval_counts[strategy.name],
                    len(signals),
                    self._strategy_no_signal_counts[strategy.name],
                    no_signal_reason,
                )

                # T5: Check if risk guard blocked any signals (circuit breaker tracking)
                _post_risk_blocks = self._paper_trader.get_stats().signals_blocked_by_risk if self._paper_trader else 0
                _new_risk_rejections = _post_risk_blocks - _pre_risk_blocks

                if _new_risk_rejections > 0:
                    # Actual RiskGuard rejections — track for circuit breaker
                    self._consecutive_risk_rejections += _new_risk_rejections
                    with self._lock:
                        self._health.signals_rejected += _new_risk_rejections
                        self._health.consecutive_risk_rejections = self._consecutive_risk_rejections
                    logger.warning(
                        "Risk guard rejected %d signal(s) (consecutive=%d/%d)",
                        _new_risk_rejections,
                        self._consecutive_risk_rejections,
                        self._REJECTION_BREAKER_THRESHOLD,
                    )
                    if self._consecutive_risk_rejections >= self._REJECTION_BREAKER_THRESHOLD:
                        self._rejection_cooldown_until = time.monotonic() + self._REJECTION_COOLDOWN_SEC
                        logger.warning(
                            "Rejection circuit breaker TRIPPED at %d consecutive — cooldown for %.0fs",
                            self._consecutive_risk_rejections,
                            self._REJECTION_COOLDOWN_SEC,
                        )
                        # Check if daily loss limit is the cause
                        if self._paper_trader:
                            stats = self._paper_trader.get_stats()
                            drawdown_pct = (
                                abs((stats.current_balance - stats.starting_balance) / stats.starting_balance)
                                if stats.starting_balance > 0
                                else 0
                            )
                            if drawdown_pct > 0.03:
                                logger.critical(
                                    "Daily drawdown %.1f%% — possible daily loss limit breach",
                                    drawdown_pct * 100,
                                )
                elif signals:
                    # Signal passed risk — reset consecutive counter
                    self._consecutive_risk_rejections = 0
                    with self._lock:
                        self._health.consecutive_risk_rejections = 0

                with self._lock:
                    self._health.signals_generated += len(signals)

                for s in signals:
                    # Card 8a5394f9: skip signals from strategies disabled by
                    # the demo judge (disable.json merged into the cache at
                    # each bar close — demotion needs no engine restart).
                    _demo_cid = getattr(s, "strategy_id", "")
                    if _demo_cid and self._demo_judge is not None and self._demo_judge.is_disabled(_demo_cid):
                        logger.info("demo-judge: skipping signal for disabled strategy %s", _demo_cid)
                        continue
                    if not self._config.live_mode:
                        # Paper mode: the paper trader will execute this
                        # signal synchronously, so counting it as traded is
                        # accurate.  In live mode we defer this bump to
                        # ``_process_live_outcome`` which only fires after a
                        # confirmed FILLED outcome.
                        with self._lock:
                            self._health.signals_traded += 1
                    logger.info(
                        "Signal traded: %s %s %s @ %.5f conf=%.2f",
                        s.direction.value,
                        s.volume,
                        s.symbol,
                        s.entry_price,
                        s.confidence,
                    )
                    if self._config.live_mode:
                        # ── ConfidenceEngine live-fire gate ──────────────
                        # Score every signal through the multi-layer pipeline
                        # (strategy score → confluence boost → gate validation)
                        # before sending a real order to the broker.
                        if self._confidence_engine is not None:
                            direction_str = s.direction.value if hasattr(s.direction, "value") else str(s.direction)
                            hour_utc = datetime.now(timezone.utc).hour
                            conf_result = self._confidence_engine.score(
                                raw_confidence=s.confidence,
                                symbol=s.symbol,
                                direction=direction_str,
                                spread=self._current_spread,
                                hour_utc=hour_utc,
                            )
                            logger.info(
                                "[ConfidenceEngine] %s %s conf=%.3f → "
                                "strategy=%.3f boost=%.3f final=%.3f "
                                "gates_passed=%s gates_failed=%s blocked=%s",
                                direction_str,
                                s.symbol,
                                s.confidence,
                                conf_result.strategy_score,
                                conf_result.confluence_boost,
                                conf_result.final_score,
                                conf_result.gates_passed,
                                conf_result.gates_failed,
                                conf_result.blocked,
                            )
                            if conf_result.blocked:
                                logger.warning(
                                    "[ConfidenceEngine] Signal BLOCKED by gate %s for %s %s: %s",
                                    conf_result.gates_failed,
                                    direction_str,
                                    s.symbol,
                                    conf_result.block_reason,
                                )
                                with self._lock:
                                    self._health.signals_rejected += 1
                                continue
                            if conf_result.final_score < self._config.live_fire_min_confidence:
                                logger.warning(
                                    "[ConfidenceEngine] Signal REJECTED — "
                                    "final_score %.3f < live_fire_min_confidence "
                                    "%.3f for %s %s",
                                    conf_result.final_score,
                                    self._config.live_fire_min_confidence,
                                    direction_str,
                                    s.symbol,
                                )
                                with self._lock:
                                    self._health.signals_rejected += 1
                                continue
                        # ── end ConfidenceEngine gate ─────────────────────

                        # ── KillCriteria gate ─────────────────────────────
                        # Phase 1c: global+per-strategy kill criteria. Runs
                        # AFTER ConfidenceEngine so we only spend cycles on
                        # signals that already passed multi-gate scoring.
                        # The checker is stateless — see policy/kill_criteria.py.
                        if self._kill_criteria_checker is not None:
                            strategy_name = (
                                getattr(s, "strategy_name", "") or getattr(s, "strategy_id", "") or "unknown"
                            )
                            kc_context = {
                                "symbol": s.symbol,
                                "spread_bps": self._current_spread,
                                "hour_utc": hour_utc,
                                "adx": getattr(s, "adx", 0.0) or 0.0,
                                "confluence_score": conf_result.confluence_boost if conf_result else 0.0,
                                "strategy_name": strategy_name,
                            }
                            kc_results = self._kill_criteria_checker.check(kc_context)
                            triggered = [r for r in kc_results if r.triggered]
                            if triggered:
                                for r in triggered:
                                    logger.info(
                                        "[KillCriteria] %s %s TRIGGERED: %s",
                                        direction_str,
                                        s.symbol,
                                        r,
                                    )
                                with self._lock:
                                    self._health.signals_rejected += 1
                                    self._health.signals_killed_by_criteria += 1
                                    self._health.last_kill_reasons = [r.name for r in triggered]
                                continue
                            # Debug-level: log all passed criteria so an
                            # operator can audit which rules ran without
                            # flooding INFO in production.
                            for r in kc_results:
                                logger.debug(
                                    "[KillCriteria] %s %s PASSED: %s",
                                    direction_str,
                                    s.symbol,
                                    r,
                                )
                        # ── end KillCriteria gate ──────────────────────────

                        # ── BehavioralPolicy sizing ────────────────────────
                        # Phase 1b: streak + DD cooldown size multiplier.
                        # Applied AFTER kill criteria so we don't size a
                        # signal that was just going to be killed. The
                        # multiplier clamps volume in [min, max] per
                        # council-approved semantics (Kaito/Nora/Ren/Sora,
                        # 2026-07-10).
                        if self._behavioral_policy is not None:
                            dd_pct = 0.0
                            # ForwardTestEngine holds the risk guard on the
                            # paper trader (``self._paper_trader._risk_guard``),
                            # not directly. Gracefully degrade to 0.0 when
                            # the paper trader or its guard is not yet
                            # constructed (early-startup race window).
                            paper_trader = getattr(self, "_paper_trader", None)
                            rg = getattr(paper_trader, "_risk_guard", None) if paper_trader else None
                            if rg is not None:
                                dd_pct = rg.current_daily_loss_pct * 100
                            bp_context = {
                                "consecutive_losses": self._consecutive_losses,
                                "daily_drawdown_pct": dd_pct,
                            }
                            bp_result = self._behavioral_policy.evaluate(s.volume, bp_context)
                            with self._lock:
                                self._health.last_behavioral_multiplier = bp_result.multiplier
                            if bp_result.multiplier < 1.0:
                                original_volume = s.volume
                                s.volume = s.volume * bp_result.multiplier
                                logger.info(
                                    "[BehavioralPolicy] %s %s base=%.2f adjusted=%.2f mult=%.2f reasons=%s",
                                    direction_str,
                                    s.symbol,
                                    original_volume,
                                    s.volume,
                                    bp_result.multiplier,
                                    bp_result.adjustments,
                                )
                                with self._lock:
                                    self._health.behavioral_adjustments += 1
                        # ── end BehavioralPolicy sizing ────────────────────

                        # Capture and process the outcome so counters
                        # (live_fills, signals_sent, signals_failed_live,
                        # rejection_breakdown) stay accurate on the
                        # synchronous path.  Previously the return value
                        # was discarded, leaving live_fills permanently 0
                        # for synchronous fills.
                        outcome = self._execute_signal_live(s)
                        if outcome is not None:
                            self._process_live_outcome(outcome)
                    self._trigger_callback("on_signal_traded", s)
        except Exception as exc:
            with self._lock:
                self._health.evaluation_errors += 1
            self._eval_errors.append(time.monotonic())
            logger.error(
                "Strategy evaluation outer error (total=%d): %s",
                self._health.evaluation_errors,
                exc,
                exc_info=True,
            )
        finally:
            self._eval_semaphore.release()

    def _preload_historical_bars(self):
        """T2: Fetch historical bars from the API and preload them into the engine."""
        if not isinstance(self._market_feed, OpenApiSpotFeed):
            return

        for sym in self._config.symbols:
            for tf in self._required_timeframes:
                # Skip if already preloaded by launcher
                key = self._bar_key(sym, tf)
                if key in self._bars and len(self._bars[key]) >= self._config.min_bars_for_evaluation:
                    logger.info(
                        "Skipping preload for %s %dm — already has %d bars",
                        sym,
                        tf,
                        len(self._bars[key]),
                    )
                    continue
                try:
                    bars = self._market_feed.fetch_trendbars(
                        symbol=sym,
                        period_minutes=tf,
                        count=self._config.preload_bar_count,
                    )
                    if bars:
                        self.preload_bars(sym, tf, bars)
                        logger.info(
                            "Preloaded %d bars for %s %dm",
                            len(bars),
                            sym,
                            tf,
                        )
                    else:
                        logger.warning(
                            "No bars returned for %s %dm — evaluation may be delayed",
                            sym,
                            tf,
                        )
                except Exception as exc:
                    logger.warning(
                        "Failed to preload bars for %s %dm: %s",
                        sym,
                        tf,
                        exc,
                    )

        self._preload_complete = True
        logger.info("Bar preloading complete")

    def _write_heartbeat(self):
        """Atomically write the trading heartbeat file.

        Uses temp + rename to guarantee no partial reads by the watchdog.

        Card 0d64bec9 — defensive getattr against bare/partial engine
        instances: ``_last_bar_built_at`` and ``_ticks_at_last_bar_built``
        are set in ``__init__`` so a ``ForwardTestEngine.__new__``-only
        test fixture (the ``TestHeartbeatAtomicWrite`` mocks) does not
        have them. Likewise the ``_health`` field is a MagicMock in
        those tests where most counters are unset; we coerce each
        access through ``getattr`` with a sane default so the JSON
        shape is always serializable and the heartbeat file is always
        written atomically (temp + os.replace), never leaving a
        half-written file for the watchdog to read.
        """
        # ``_health`` may be unset on a bare instance — guard the whole
        # access so we don't crash on ``None`` (which the watchdog would
        # then misread as a missing file → false stale-heartbeat kill).
        # MagicMock test fixtures (TestHeartbeatAtomicWrite) auto-create
        # attributes on access, returning MagicMock for unset fields;
        # ``_safe_attr`` detects that and falls back to the default so
        # the JSON shape stays integer/str/dict and ``json.dumps`` does
        # not raise ``TypeError: Object of type MagicMock is not JSON
        # serializable`` — the previous behaviour that left the
        # heartbeat file unwritten and the watchdog reading stale data.
        health = getattr(self, "_health", None)
        if health is None:
            health_ticks_received = 0
            health_live_fills = 0
            health_signals_traded = 0
            health_signals_sent = 0
            health_signals_failed_live = 0
            health_signals_unreachable = 0
            health_signals_pending = 0
            health_signals_filtered_by_regime_gate = 0
            health_signals_indeterminate = 0
            health_seeded_positions = 0
            health_last_rejection_errorcode = ""
            health_rejection_breakdown: dict[str, int] = {}
            health_ticks_per_second = 0.0
        else:
            health_ticks_received = _safe_attr(health, "ticks_received", 0)
            health_live_fills = _safe_attr(health, "live_fills", 0)
            health_signals_traded = _safe_attr(health, "signals_traded", 0)
            health_signals_sent = _safe_attr(health, "signals_sent", 0)
            health_signals_failed_live = _safe_attr(health, "signals_failed_live", 0)
            health_signals_unreachable = _safe_attr(health, "signals_unreachable", 0)
            health_signals_pending = _safe_attr(health, "signals_pending", 0)
            health_signals_filtered_by_regime_gate = _safe_attr(
                health, "signals_filtered_by_regime_gate", 0
            )
            health_signals_indeterminate = _safe_attr(health, "signals_indeterminate", 0)
            health_seeded_positions = _safe_attr(health, "seeded_positions", 0)
            health_last_rejection_errorcode = _safe_attr(health, "last_rejection_errorcode", "")
            raw_breakdown = _safe_attr(health, "rejection_breakdown", {})
            health_rejection_breakdown = dict(raw_breakdown) if isinstance(raw_breakdown, dict) else {}
            health_ticks_per_second = _safe_attr(health, "ticks_per_second", 0.0)

        # Card 0b27abc1 r2 (rin MEDIUM-2): the MUTABLE ``self._health``
        # dataclass keeps strategy_evals_total / strategies_in_warmup at
        # their dataclass defaults forever — serializing its fields
        # pinned this JSON to 0/0. Compute BOTH from the live counters
        # instead: the same expressions as the ``health`` property, bars
        # read under the lock (no caller of this method holds it;
        # ``_lock`` is an RLock), ``.get(key, [])`` defaults per rin
        # MEDIUM-1. getattr guards keep a bare __new__-built engine
        # (TestHeartbeatAtomicWrite) writing a complete file.
        hb_strategy_evals_total = 0
        hb_strategies_in_warmup = 0
        _eval_counts = getattr(self, "_strategy_eval_counts", None)
        _bars_map = getattr(self, "_bars", None)
        _cfg = getattr(self, "_config", None)
        if isinstance(_eval_counts, dict) and isinstance(_bars_map, dict) \
                and _cfg is not None:
            _tf_map = getattr(self, "_strategy_timeframes", None)
            if not isinstance(_tf_map, dict):
                _tf_map = {}
            with self._lock:
                hb_strategy_evals_total = sum(_eval_counts.values())
                hb_strategies_in_warmup = sum(
                    1
                    for sname in _eval_counts
                    if len(_bars_map.get(
                        self._bar_key(
                            _cfg.symbol,
                            _tf_map.get(sname, _cfg.bar_period_minutes),
                        ),
                        [],
                    )) < _cfg.min_bars_for_evaluation
                )

        # ``_last_bar_built_at`` is set in __init__ — guard against bare
        # instances so the heartbeat write never crashes on a partial
        # engine (the watchdog would otherwise see no heartbeat file
        # and fire a false heartbeat_stale kill).
        last_bar_built_at = getattr(self, "_last_bar_built_at", time.monotonic())
        ticks_at_last_bar_built = getattr(self, "_ticks_at_last_bar_built", 0)
        bar_age_sec = max(0.0, time.monotonic() - last_bar_built_at)
        # ``_BARS_STATIC_THRESHOLD_SEC`` is a class-level constant but
        # guard via getattr so a bare instance with no class attribute
        # resolution still gets a sane threshold.
        bars_static_threshold = getattr(self, "_BARS_STATIC_THRESHOLD_SEC", 1200.0)

        try:
            heartbeat = {
                "last_beat": datetime.now(timezone.utc).isoformat(),
                "pid": getattr(self, "_heartbeat_pid", 0),
                "ticks_received": health_ticks_received,
                "engine_running": getattr(self, "_running", False),
                "stats_fails": getattr(self, "_stats_fail_count", 0),
                "stats_last_known_good": getattr(self, "_last_known_good_confidence", None),
                # Health-observability fields (cards 45aad19f / 2bb667ce / a8a757c4).
                # These mirror ``ForwardTestHealth`` so downstream consumers
                # (Hayate daily audit, dashboard) can read fill counts,
                # rejection breakdown, and seeded positions directly from
                # the heartbeat JSON without grepping logs.
                "live_fills": health_live_fills,
                "trades": health_signals_traded,
                "signals_sent": health_signals_sent,
                "signals_failed_live": health_signals_failed_live,
                "signals_unreachable": health_signals_unreachable,
                "signals_pending": health_signals_pending,
                "signals_filtered_by_regime_gate": health_signals_filtered_by_regime_gate,
                # Card ce6de98d (B): surface signals_indeterminate so the
                # heartbeat JSON (Hayate daily audit / dashboard) can see
                # the new diagnostic counter without grepping logs.
                "signals_indeterminate": health_signals_indeterminate,
                "seeded_positions": health_seeded_positions,
                "last_rejection_errorcode": health_last_rejection_errorcode,
                "rejection_breakdown": health_rejection_breakdown,
                # Card 8ad140c5 finding #5 (sprint reina-2026-08-18-106):
                # surface the spot-feed counters (order_error_session_conflict,
                # unmatched_late_fills) in the ACTIVE blend heartbeat JSON so
                # downstream consumers see them without grepping logs.
                # Additive — no existing keys are renamed or removed. The
                # counters live on the OpenApiSpotFeed instance held by
                # the engine (``self._market_feed``); we read via getattr
                # with a default of 0 so the heartbeat file is always
                # written even if the spot feed is not yet wired.
                "order_error_session_conflict": self._safe_spot_feed_counter("_order_error_session_conflict_count"),
                "unmatched_late_fills": self._safe_spot_feed_counter("_unmatched_late_fills_count"),
                # Card dcc7817d (3/3): surface throughput + bars-static
                # watchdog fields so the Hayate SH-002 audit can read them
                # from the heartbeat JSON (without grepping logs). SH-002
                # reads ``tps_5min_avg`` first then ``tps_recent`` then
                # ``tps`` (scripts/daily_audit.py:188-189) — we publish
                # ``tps_recent`` (instantaneous) and ``tps_5min_avg``
                # (same value for now; rolling buffer is out of scope for
                # this card). ``bars_static_sec`` is the age of the last
                # bar build; ``bars_static`` is the boolean the watchdog
                # tripped on (read by the Hayate audit if/when it's
                # extended). All fields read with ``getattr(..., 0)`` so
                # older readers that pre-date this commit tolerate the
                # heartbeat cleanly.
                "tps": round(health_ticks_per_second, 2),
                "tps_recent": round(health_ticks_per_second, 2),
                "tps_5min_avg": round(health_ticks_per_second, 2),
                "bars_static_sec": round(bar_age_sec, 1),
                "bars_static": (
                    bar_age_sec >= bars_static_threshold
                    and health_ticks_received > ticks_at_last_bar_built
                ),
                "ticks_since_last_bar": int(
                    max(
                        0,
                        health_ticks_received - ticks_at_last_bar_built,
                    )
                ),
                # Card 0b27abc1 r2 (rin MEDIUM-2): live warmup visibility
                # in the heartbeat JSON — computed above from the live
                # counters (the _health dataclass fields stay 0/0).
                "strategy_evals_total": hb_strategy_evals_total,
                "strategies_in_warmup": hb_strategies_in_warmup,
            }
            json_str = json.dumps(heartbeat, indent=2)

            filepath = Path(self._heartbeat_file)
            filepath.parent.mkdir(parents=True, exist_ok=True)

            fd, tmp_path = tempfile.mkstemp(
                dir=str(filepath.parent),
                prefix=".heartbeat_trading.",
                suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(json_str)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, str(filepath))
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        except Exception as exc:
            logger.warning("Failed to write heartbeat: %s", exc)

    def _safe_spot_feed_counter(self, attr_name: str) -> int:
        """Read a counter attribute from the live spot feed safely.

        Card 8ad140c5 finding #5 (sprint reina-2026-08-18-106): the
        spot-feed counters (``_order_error_session_conflict_count``,
        ``_unmatched_late_fills_count``) live on the OpenApiSpotFeed
        instance stored at ``self._market_feed``. We expose them via
        the ACTIVE blend heartbeat JSON so downstream consumers (Hayate
        daily audit, dashboard) can see them without grepping logs.

        Returns 0 when:
          * the engine has not yet wired the spot feed (start() hasn't
            been called yet — heartbeat file is still written, just
            with a 0 value);
          * the spot feed exists but does not expose the named
            attribute (defensive against forward/backward-compat
            drift);
          * any exception is raised (log + return 0 so heartbeat
            write never fails because of a counter read).
        """
        try:
            feed = getattr(self, "_market_feed", None)
            if feed is None:
                return 0
            value = getattr(feed, attr_name, 0)
            # Numeric guard: a MagicMock would return a MagicMock for any
            # attribute access; coerce to int with fallback to 0 so the
            # heartbeat JSON shape stays integer.
            return int(value) if isinstance(value, (int, float)) else 0
        except Exception as exc:
            logger.debug("Safe-counter read failed for attr=%s: %s", attr_name, exc)
            return 0

    def _check_error_rate(self):
        """Check evaluation error rate in rolling 60s window.

        If error rate exceeds 50%, activate GLOBAL FREEZE.
        Resets counters on successful evaluation (called when no error).
        """
        now_mono = time.monotonic()
        cutoff = now_mono - _ERROR_RATE_WINDOW_SEC

        # Prune old entries
        while self._eval_timestamps and self._eval_timestamps[0] < cutoff:
            self._eval_timestamps.popleft()
        while self._eval_errors and self._eval_errors[0] < cutoff:
            self._eval_errors.popleft()

        total_evals = len(self._eval_timestamps)
        if total_evals < 5:
            return  # not enough data to judge

        error_count = len(self._eval_errors)
        error_rate = error_count / total_evals

        if error_rate > _ERROR_RATE_THRESHOLD_PCT:
            logger.critical(
                "Error rate %.1f%% (%d/%d) in 60s window — FREEZE activation is P6 scope",
                error_rate * 100,
                error_count,
                total_evals,
            )
            # P6 scope-out: freeze activation intentionally remains commented
            # out per Phase 4 priority list. Tracked in P5A closeout.
            # self._kill_switch.activate_global_freeze(
            #     reason="high_error_rate",
            #     triggered_by="error_monitor",
            # )
            self._eval_timestamps.clear()
            self._eval_errors.clear()

    def _check_feed_health_kill_switch(self):
        """Check feed disconnect and activate FREEZE if needed.

        On feed disconnect: activate GLOBAL FREEZE (not kill — positions
        have broker-side SL/TP).
        On feed reconnect: log info but do NOT auto-recover.
        """
        with self._lock:
            feed_connected = self._market_feed.is_running if self._market_feed else False
            last_tick = self._health.last_tick_at

        # Only freeze if feed is actually disconnected.
        # "feed connected but no tick yet" = still initializing, not a disconnect.
        if not feed_connected:
            if not self._feed_disconnect_frozen:
                logger.warning("Feed disconnect detected — FREEZE activation is P6 scope, continuing")
                # P6 scope-out: freeze activation intentionally remains commented
                # out per Phase 4 priority list. Tracked in P5A closeout.
                # self._kill_switch.activate_global_freeze(
                #     reason="feed_disconnect",
                #     triggered_by="feed_health_monitor",
                # )
                self._feed_disconnect_frozen = False
        elif last_tick is not None and self._feed_disconnect_frozen:
            logger.info("Feed reconnected — kill switch remains active (manual recovery required)")
            # Do NOT auto-recover. Manual recovery required.

    def _emit_periodic_health(self) -> int:
        """B5: periodic health line; returns ticks for downstream checks.

        Card 627d8c9f: gains rejected + indeterminate counters so silent
        0-conversion (signals → no trades) is visible in one line —
        ``rejected`` = gate/risk rejections (signals_rejected),
        ``indeterminate`` = broker-timeout bucket (signals_indeterminate,
        card ce6de98d).
        """
        with self._lock:
            ticks = self._health.ticks_received
            bars = self._health.bars_built
            signals = self._health.signals_generated
            traded = self._health.signals_traded
            errors = self._health.evaluation_errors
            rejected = self._health.signals_rejected
            indeterminate = self._health.signals_indeterminate
        logger.info(
            "[B5 Periodic] ticks=%d bars_built=%d signals=%d traded=%d "
            "eval_errors=%d rejected=%d indeterminate=%d",
            ticks,
            bars,
            signals,
            traded,
            errors,
            rejected,
            indeterminate,
        )
        if getattr(self, "_ladder_session_disabled", False):
            logger.warning(
                "[B5 Periodic] FAR-TP GATE C: ladder variant DISABLED for this "
                "session (repeated every %.0fs diagnostic interval)",
                PERIODIC_HEALTH_DIAGNOSTIC_INTERVAL_SEC,
            )
        return ticks

    def _maybe_start_stale_order_check(self):
        """Card a41fe19f: start the daemon check thread ONLY when the flag
        is enabled. Flag off → no thread, no file read, no log line."""
        if not self._config.stale_order_check_enabled:
            return
        self._stop_stale_order_check.clear()
        self._stale_order_check_thread = threading.Thread(
            target=self._stale_order_check_loop,
            name="forward-test-stale-order-check",
            daemon=True,
        )
        self._stale_order_check_thread.start()
        logger.info(
            "stale-order check thread started (mode=%s)",
            self._config.stale_order_check_mode,
        )

    def _stop_stale_order_check_thread(self):
        self._stop_stale_order_check.set()
        # Card a41fe19f rework R2/F2: end the shared evaluate worker
        # WITHOUT blocking on a hung evaluator (bounded join; daemon).
        worker = getattr(self, "_stale_evaluate_worker", None)
        if worker is not None:
            try:
                worker.stop(join_timeout=2.0)
            except Exception as exc:  # noqa: BLE001 — best-effort teardown
                logger.warning("stale-order evaluate worker stop failed: %s", exc)
            self._stale_evaluate_worker = None
        thread = getattr(self, "_stale_order_check_thread", None)
        if thread is not None:
            thread.join(timeout=10.0)
            self._stale_order_check_thread = None

    @staticmethod
    def _seconds_to_next_hour(now: Optional[datetime] = None) -> float:
        """Seconds until the next whole hour on the UTC clock (card a41fe19f)."""
        now = now or datetime.now(timezone.utc)
        elapsed = now.minute * 60 + now.second + now.microsecond / 1e6
        return max(3600.0 - elapsed, 0.05)

    def _stale_order_check_loop(self):
        """Card a41fe19f: wait until the next whole hour (UTC), run one
        pass, repeat. Every pass is wrapped: an exception is one warning
        line and the loop continues — the engine is never disturbed."""
        while not self._stop_stale_order_check.wait(self._seconds_to_next_hour()):
            try:
                from .stale_order_check import run_stale_order_pass

                run_stale_order_pass(self)
            except Exception as exc:  # noqa: BLE001 — a failing pass is one warning line
                logger.warning("stale-order check pass failed: %s", exc)

    def _health_monitor_loop(self):
        # B5: Periodic diagnostic tracking
        _last_diagnostic_log = time.monotonic()
        _diagnostic_interval = PERIODIC_HEALTH_DIAGNOSTIC_INTERVAL_SEC

        while not self._stop_health_monitor.wait(self._config.health_monitor_interval_sec):
            try:
                # Card 7d3b535d: proactive 24h session rotation. cTrader
                # Open API terminates authenticated sessions on a 24h
                # rolling window; waiting for the server-side cap causes
                # a chaotic reconnect storm with daily double-flap
                # (21:21 + 21:45 UTC). Rotating proactively 30 min before
                # the cap gives a clean predictable exit so systemd's
                # auto-restart is the only churn.
                if self._running and self._start_monotonic is not None:
                    age_mono = time.monotonic() - self._start_monotonic
                    if age_mono >= self._config.proactive_rotation_sec:
                        logger.info(
                            "[Rotation] Engine uptime %.0fs reached proactive "
                            "rotation threshold (%.0fs); requesting clean stop "
                            "for systemd auto-restart with fresh 24h session",
                            age_mono,
                            self._config.proactive_rotation_sec,
                        )
                        self._running = False
                        # Set the stop event so the health loop exits. Card
                        # 5e9afde7 (b): the LAUNCHER now polls is_running and
                        # exits the process so systemd auto-restarts it, and
                        # its stop() call runs the full teardown (bars +
                        # final heartbeat) — set from this thread directly to
                        # avoid the self-join deadlock in stop().
                        self._stop_health_monitor.set()
                        return
                self._update_health()
                self._check_connection_health()

                # Phase 6B: Daily risk reset check — detect day boundary
                # and call reset_daily() on the sizer.  This runs in the
                # health monitor loop so it fires even without new signals.
                # Uses midnight Europe/Prague (owner ruling 2026-12-06) so
                # the daily loss budget rolls over at the FTMO CE(S)T
                # boundary regardless of host timezone.
                now_dt = datetime.now(timezone.utc)
                day_str = _trading_date(now_dt)
                if self._last_reset_date is not None and day_str != self._last_reset_date:
                    blend_runner = getattr(self, "_blend_runner", None)
                    if blend_runner is not None:
                        if hasattr(blend_runner, "daily_reset"):
                            # Forward trading date so the blend runner's
                            # internal day-tracking and sizer logging
                            # stay consistent.
                            blend_runner.daily_reset(now=now_dt)
                        else:
                            sizer = getattr(blend_runner, "_sizer", None)
                            if sizer is not None:
                                pre_daily = sizer._daily_risk_used
                                pre_open = sizer.open_risk
                                positions_carried = len(sizer.open_positions)
                                sizer.reset_daily(cet_date=day_str)
                                logger.info(
                                    "Daily risk reset: daily_used=%.2f→0.00, "
                                    "open_risk=%.2f, positions_carried=%d, "
                                    "trading_date=%s",
                                    pre_daily,
                                    pre_open,
                                    positions_carried,
                                    day_str,
                                )
                self._last_reset_date = day_str

                # Write heartbeat (atomic)
                if self._running:
                    self._write_heartbeat()

                # Feed health → kill switch
                self._check_feed_health_kill_switch()

                # Error rate monitor
                self._check_error_rate()

                # B5: Periodic health diagnostic log (every 60s)
                now = time.monotonic()
                if now - _last_diagnostic_log >= _diagnostic_interval:
                    _last_diagnostic_log = now
                    ticks = self._emit_periodic_health()
                    # B5 Amendment 4: tick-to-bar pipeline health (revised)
                    # Count TOTAL bars across all keys + preloaded bars
                    # to avoid false positives when bars_built counter hasn't
                    # incremented yet (e.g. started mid-M15 interval).
                    if ticks > 0:
                        with self._lock:
                            total_bars = sum(len(v) for v in self._bars.values())
                            # Include current (forming) bars in the count
                            total_bars += sum(1 for v in self._current_bar.values() if v is not None)
                        uptime = self._health.uptime_sec
                        in_grace = uptime < 1200  # 20-minute startup grace

                        if total_bars == 0:
                            if in_grace:
                                logger.debug(
                                    "[B5 Pipeline] %d ticks, 0 total bars — within startup grace (%.0fs < 1200s)",
                                    ticks,
                                    uptime,
                                )
                            else:
                                # Rate-limit WARNING to once per 5 minutes
                                if now - self._last_pipeline_warning_time >= 300:
                                    self._last_pipeline_warning_time = now
                                    # Gather diagnostics
                                    with self._lock:
                                        bar_keys = {k: len(v) for k, v in self._bars.items()}
                                        current_keys = {k for k, v in self._current_bar.items() if v is not None}
                                        last_tick = self._health.last_tick_at
                                    cfg_symbols = list(self._cfg_symbols_normalized)
                                    logger.warning(
                                        "[B5 Pipeline] STALLED: %d ticks, 0 total bars "
                                        "(uptime=%.0fs, grace_expired). "
                                        "symbols=%s timeframes=%s "
                                        "bar_keys=%s current_forming=%s "
                                        "last_tick=%s",
                                        ticks,
                                        uptime,
                                        cfg_symbols,
                                        sorted(self._required_timeframes),
                                        bar_keys,
                                        current_keys,
                                        last_tick.isoformat() if last_tick else "None",
                                    )
                                else:
                                    logger.debug(
                                        "[B5 Pipeline] Still stalled but rate-limited (last warning %.0fs ago)",
                                        now - self._last_pipeline_warning_time,
                                    )
                        # Card dcc7817d (3/3): ticks-flow-but-bars-static
                        # detector. Different from the total_bars==0 case
                        # above: bars exist, but no NEW bar has finalised
                        # for ≥20 min while ticks keep arriving. Tick-
                        # gated (only fires when ticks_received has grown
                        # past the value seen at the last bar build) so a
                        # quiet market (no ticks) doesn't false-positive.
                        # Threshold 1200s per Satsuki's M15-boundary
                        # correction (15 min would fire at every M15
                        # close under low tick rate).
                        elif (
                            not in_grace
                            and total_bars > 0
                            and (now - self._last_bar_built_at >= self._BARS_STATIC_THRESHOLD_SEC)
                            and (self._health.ticks_received > self._ticks_at_last_bar_built)
                        ):
                            if now - self._last_bars_static_warning_time >= 300:
                                self._last_bars_static_warning_time = now
                                ticks_since = self._health.ticks_received - self._ticks_at_last_bar_built
                                logger.warning(
                                    "[B5 Pipeline] BARS STATIC: %d ticks since "
                                    "last bar, age=%.0fs, threshold=%.0fs, "
                                    "total_bars=%d, last_bar_built_at_age=%.0fs",
                                    ticks_since,
                                    now - self._last_bar_built_at,
                                    self._BARS_STATIC_THRESHOLD_SEC,
                                    total_bars,
                                    now - self._last_bar_built_at,
                                )
                            else:
                                logger.debug(
                                    "[B5 Pipeline] Bars-static still tripping "
                                    "but rate-limited (last warning %.0fs ago)",
                                    now - self._last_bars_static_warning_time,
                                )

                    # Phase 1D: Portfolio summary from position monitor
                    if self._position_monitor is not None:
                        summary = self._position_monitor.get_portfolio_summary()
                        if summary["position_count"] > 0:
                            logger.info(
                                "[Portfolio] positions=%d unrealized_pnl=%.2f "
                                "notional=%.2f symbols=%s mfe=%.2f mae=%.2f",
                                summary["position_count"],
                                summary["total_unrealized_pnl"],
                                summary["total_notional_exposure"],
                                summary["positions_by_symbol"],
                                summary["total_mfe"],
                                summary["total_mae"],
                            )

                    # S1: Per-strategy diagnostic in B5 Periodic health
                    # (card 0b27abc1: extracted to a method — identical
                    # log output, unit-testable outside the 60s gate)
                    # Card 42efeb37 r1 F1: the periodic half of AC1 —
                    # one read-only full-coverage sweep re-adopts
                    # mid-run dropped ladder states BEFORE the health
                    # line, so UNMANAGED/DEFERRED diagnostics reflect
                    # this cycle's outcome.
                    self._periodic_readopt_ladder_positions()
                    self._emit_s1_health_lines()
            except Exception as exc:
                logger.error("Health monitor error: %s", exc, exc_info=True)

    def _emit_s1_health_lines(self) -> None:
        """S1: one [S1 Health] line per strategy (B5 periodic block).

        Card 0b27abc1: surface per-strategy cold-start warmup
        (``warmup=<tf bars>/<min_bars_for_evaluation>``) so a broker-mode
        warmup is visible at INFO. The format substring
        ``evals=%d no_signal=%d last=%.0fs ago`` is unchanged — beats grep
        it. Runs under the health monitor's 60s diagnostic gate in
        production; extracted so tests can call it directly.
        """
        unmanaged = getattr(self, "_unmanaged_position_ids", {})
        deferred = getattr(self, "_deferred_position_ids", {})
        retryable = getattr(self, "_retryable_registration_ids", {})
        if unmanaged or deferred or retryable:
            logger.warning(
                "[S1 Health] ladder positions: UNMANAGED=%s DEFERRED=%s "
                "RETRYABLE=%s (one line per health block)",
                ",".join(sorted(unmanaged)) or "none",
                ",".join(sorted(deferred)) or "none",
                ",".join(sorted(retryable)) or "none",
            )
        for sname in sorted(self._strategy_eval_counts):
            last_eval_ago = time.monotonic() - self._strategy_last_eval.get(sname, 0)
            stf = self._strategy_timeframes.get(
                sname, self._config.bar_period_minutes
            )
            with self._lock:
                stf_bars = len(self._bars.get(
                    self._bar_key(self._config.symbol, stf), []
                ))
            warmup_suffix = ""
            if stf_bars < self._config.min_bars_for_evaluation:
                warmup_suffix = (
                    f" warmup={stf_bars}/"
                    f"{self._config.min_bars_for_evaluation}"
                )
            logger.info(
                "[S1 Health] %s: evals=%d no_signal=%d last=%.0fs ago%s",
                sname,
                self._strategy_eval_counts[sname],
                self._strategy_no_signal_counts[sname],
                last_eval_ago,
                warmup_suffix,
            )

    def _check_connection_health(self):
        if not self._running:
            return

        # BQ-1335: Stuck-state detection — if the spot feed is reporting
        # RECONNECTING/FAILED for longer than 60s, force a reconnect regardless
        # of tick freshness or backoff gate. Without this, a connection that
        # silently enters RECONNECTING (e.g. server-side hangup) can stay
        # stuck indefinitely because ticks never become stale (no ticks = no
        # staleness) and the backoff gate keeps skipping reconnect attempts.
        feed_state_mgr = getattr(self._market_feed, "state_manager", None) if self._market_feed is not None else None
        feed_state = feed_state_mgr.state if feed_state_mgr is not None else None
        is_stuck_state = (
            feed_state in (ConnectionState.RECONNECTING, ConnectionState.FAILED) if feed_state is not None else False
        )

        now_mono = time.monotonic()
        if is_stuck_state:
            if self._reconnect_stuck_at is None:
                self._reconnect_stuck_at = now_mono
            stuck_for = now_mono - self._reconnect_stuck_at
            if stuck_for >= self._stuck_reconnect_threshold_sec:
                # Don't trigger reconnect during forex market close — the
                # server intentionally drops sessions outside market hours.
                if is_forex_market_closed():
                    return
                logger.warning(
                    "Spot feed stuck in %s for %.1fs (>= %.1fs) — forcing reconnect",
                    feed_state.value if feed_state is not None else "?",
                    stuck_for,
                    self._stuck_reconnect_threshold_sec,
                )
                # Bypass backoff gate so this forced attempt happens immediately.
                self._last_reconnect_attempt_at = 0.0
                self._attempt_reconnect()
                return
        else:
            # State is no longer stuck — clear the timer.
            if self._reconnect_stuck_at is not None:
                self._reconnect_stuck_at = None

        with self._lock:
            feed_connected = self._market_feed.is_running if self._market_feed else False
            feed_state_mgr = getattr(self._market_feed, "state_manager", None) if self._market_feed is not None else None
            if feed_state_mgr is not None:
                # Direct OpenAPI feeds expose the cTrader state machine;
                # AUTHENTICATED is the normal post-login state with active
                # subscriptions.
                session_connected = feed_state_mgr.state in (
                    ConnectionState.CONNECTED,
                    ConnectionState.AUTHENTICATED,
                )
            else:
                # BrokerSpotFeed deliberately has no cTrader
                # ConnectionStateManager: its broker IPC client reports
                # transport loss through _connection_failed instead.  The
                # old state-manager-only check treated every broker feed as
                # disconnected despite fresh callbacks.
                connection_failed = getattr(self._market_feed, "_connection_failed", False)
                if not isinstance(connection_failed, bool):
                    connection_failed = False
                broker_connected = getattr(self._market_feed, "is_connected", None)
                if not isinstance(broker_connected, bool):
                    broker_connected = feed_connected
                session_connected = feed_connected and broker_connected and not connection_failed
            last_tick = self._health.last_tick_at

        staleness = float("inf")
        if last_tick is not None:
            staleness = (datetime.now(timezone.utc) - last_tick).total_seconds()

        # A connected feed is healthy when any subscribed pair is fresh.
        # Reconnecting on the aggregate timestamp made a quiet-but-healthy
        # multi-pair roster flap. Craig's ruling is to reconnect only when
        # every subscribed pair is silent.
        with self._lock:
            tick_by_symbol = dict(getattr(self, "_last_tick_by_symbol", {}))
        subscribed = set(getattr(self, "_cfg_symbols_normalized", set()))
        if not subscribed:
            subscribed = {
                str(symbol).upper().replace("/", "")
                for symbol in (getattr(self._config, "symbols", None) or [])
            }
        # Compatibility for partial/single-symbol fixtures that only provide
        # the aggregate health timestamp.
        if not tick_by_symbol and len(subscribed) == 1 and last_tick is not None:
            tick_by_symbol[next(iter(subscribed))] = last_tick
        now_utc = datetime.now(timezone.utc)
        recent_symbols = {
            symbol for symbol in subscribed
            if symbol in tick_by_symbol
            and (now_utc - tick_by_symbol[symbol]).total_seconds()
            < self._config.stale_tick_threshold_sec
        }
        # ``is_running`` only means the transport task exists.  A dead socket
        # can remain running while its last cached tick is still fresh; only a
        # session explicitly reporting an operational state may take the
        # quiet-feed bypass or clear the reconnect breaker.
        if session_connected and recent_symbols:
            self._reconnect_delay = self._config.reconnect_delay_sec
            with self._lock:
                if self._health.reconnection_attempts > 0:
                    logger.info(
                        "Sustained tick recovery — reset consecutive reconnect "
                        "counter (%d -> 0); %d/%d subscribed pairs fresh",
                        self._health.reconnection_attempts,
                        len(recent_symbols),
                        len(subscribed),
                    )
                    self._health.reconnection_attempts = 0
            # A later healthy tick is sufficient to clear a stale breaker;
            # the post-reconnect gate is no longer needed for this decision.
            self._post_reconnect_at = None
            self._post_reconnect_ticks = []
            now_warning = time.monotonic()
            if now_warning - getattr(self, "_last_feed_quiet_warning_at", 0.0) >= self._config.stale_tick_threshold_sec:
                logger.warning(
                    "WARNING FEED QUIET: connected feed has fresh ticks for "
                    "%d/%d subscribed pairs; no reconnect",
                    len(recent_symbols), len(subscribed),
                )
                self._last_feed_quiet_warning_at = now_warning
            return

        if session_connected and last_tick is None:
            # No ticks received yet — skip reconnect (feed still initializing)
            return

        if session_connected and is_forex_market_closed():
            self._reconnect_delay = self._config.reconnect_delay_sec
            with self._lock:
                if self._health.reconnection_attempts > 0:
                    logger.info(
                        "Market closed — reset consecutive reconnect counter (%d -> 0)",
                        self._health.reconnection_attempts,
                    )
                    self._health.reconnection_attempts = 0
            return

        now = time.monotonic()
        if now - self._last_reconnect_attempt_at < self._reconnect_delay:
            return

        logger.warning(
            "Connection health check failed: connected=%s last_tick_ago=%.1fs threshold=%.1fs — reconnecting",
            feed_connected,
            staleness,
            self._config.stale_tick_threshold_sec,
        )

        self._last_reconnect_attempt_at = now
        self._attempt_reconnect()

    def _attempt_reconnect(self):
        with self._lock:
            self._health.reconnection_attempts += 1
            attempts = self._health.reconnection_attempts

        # Card f37e7b74: clear any stale post-reconnect window state at the
        # top of every attempt so a stalled-mid-window reconnect doesn't
        # carry forward a half-filled tick list from the previous cycle.
        self._post_reconnect_at = None
        self._post_reconnect_ticks = []

        if attempts >= self._config.max_reconnect_attempts:
            logger.critical(
                "Reconnect circuit-breaker tripped: %d consecutive attempts with no ticks "
                "(max=%d). Stopping engine gracefully.",
                attempts,
                self._config.max_reconnect_attempts,
            )
            # Set running=False directly instead of calling stop() to avoid
            # self-join deadlock (stop() calls _health_monitor_thread.join() which
            # is the current thread when called from _health_monitor_loop).
            self._running = False
            return

        logger.info(
            "Reconnection attempt %d (backoff=%.1fs)",
            self._health.reconnection_attempts,
            self._reconnect_delay,
        )
        # Structured diagnostic for post-mortem analysis (card ecbecd01).
        # Surfaces attempt number, current backoff, the last failure reason,
        # and how much validity remains on the auth token so operators can
        # correlate ALREADY_LOGGED_IN / token-expiry-driven reconnect storms.
        # IMPORTANT (card 54f3c0fa): ``_token_expires_at`` is a monotonic
        # ABSOLUTE expiry timestamp set once at successful auth — it is NOT
        # an age. Report remaining-seconds (computed at log time) so that
        # consecutive emissions actually decrease when the clock advances,
        # and emit ``None`` when the feed has not yet authed.
        # Card 0d64bec9: ``_market_feed`` may be a ``MagicMock`` test fixture
        # (TestReconnectCircuitBreaker._make_engine) where
        # ``getattr(MagicMock(), '_token_expires_at', None)`` returns a
        # MagicMock auto-attribute (NOT None). Subtracting ``time.monotonic()``
        # from a MagicMock yields another MagicMock which ``json.dumps``
        # cannot serialise — so we route the read through ``_safe_attr``
        # which detects Mock instances and falls back to the default.
        _token_expires_at = _safe_attr(self._market_feed, "_token_expires_at", None)
        if _token_expires_at is None:
            _token_validity_remaining_s = None
        else:
            _token_validity_remaining_s = _token_expires_at - time.monotonic()
        logger.info(
            "Reconnect diagnostic: %s",
            json.dumps(
                {
                    "attempt_no": self._health.reconnection_attempts,
                    "backoff_s": self._reconnect_delay,
                    "last_error": str(self._health.last_error or "unknown"),
                    "token_validity_remaining_s": _token_validity_remaining_s,
                }
            ),
        )

        if self._market_feed:
            try:
                self._market_feed.stop()
            except Exception as exc:
                logger.warning("Error stopping feed for reconnect: %s", exc)

        success = self._start_market_feed()
        if success:
            with self._lock:
                self._health.reconnection_successes += 1
            self._reconnect_delay = self._config.reconnect_delay_sec
            # BQ-1335: Clear the stuck-state timer now that we've recovered.
            self._reconnect_stuck_at = None
            # Card f37e7b74: do NOT reset reconnection_attempts=0 here.
            # The first tick we receive after this point is the snapshot
            # spot event from ProtoOASubscribeSpotsReq, which alone is not
            # evidence of a healthy feed. Open the sustained-tick window;
            # the reset happens in _health_monitor_loop once N ticks have
            # arrived within T seconds.
            self._post_reconnect_at = time.monotonic()
            self._post_reconnect_ticks = []
            logger.info(
                "Reconnection successful — sustained-tick gate active "
                "(need %d ticks in %.1fs to reset counter)",
                self._config.sustained_ticks_required,
                self._config.sustained_ticks_window_sec,
            )
        else:
            # Full-jitter backoff per AWS recommendations
            import random

            base = self._config.reconnect_delay_sec  # 5.0
            cap = self._config.max_reconnect_delay_sec  # 120.0
            attempts = self._health.reconnection_attempts
            exponent = min(attempts, 8)  # cap exponent to prevent overflow
            backoff_cap = min(cap, base * (2**exponent))
            self._reconnect_delay = random.uniform(0, backoff_cap)  # noqa: S311 — non-cryptographic full-jitter on reconnection delay (decorrelated jitter per AWS Architecture Blog)
            logger.warning(
                "Reconnection failed — next attempt in %.1fs (full-jitter, attempt=%d)",
                self._reconnect_delay,
                attempts,
            )

    def _resubscribe_market_feed(self, *, skip_circuit: bool = False) -> bool:
        """Quiet re-subscribe path for the single-snapshot-only state.

        Card 7d3b535d (rework of f37e7b74 INSUFFICIENT). When the
        sustained-tick gate expires with <=1 tick in the window, the feed
        is in "subscribed-but-silent" state — the snapshot event from
        ProtoOASubscribeSpotsReq fires once but subsequent ticks never
        arrive (server-side subscription propagation lag). This is the
        21:45 UTC secondary flap mode observed Sep 8-10.

        Bypasses :meth:`_attempt_reconnect` (which counts each failed
        attempt toward ``max_reconnect_attempts`` and trips the
        circuit-breaker after 20 attempts — the chaotic flap). Instead
        this calls :meth:`_start_market_feed` directly which:
        - Stops the existing feed cleanly.
        - Re-runs the OpenAPI bring-up (TCP + auth + fresh subscribe).
        - Opens a new sustained-tick gate window so we can detect
          whether the re-subscribe itself delivered ticks.

        Returns True iff re-subscribe succeeded; False if the feed could
        not be brought up (caller should fall through to standard
        stale-threshold handling in that case).
        """
        if not skip_circuit:
            # Defensive: callers must opt in to skipping the circuit
            # counter. Standard reconnect storm path is the right tool
            # when we genuinely don't know what's wrong.
            return self._attempt_reconnect()
        logger.info(
            "[Resubscribe] Single-snapshot-only detected — bypassing "
            "reconnect storm; calling _start_market_feed() directly"
        )
        if self._market_feed is not None:
            try:
                self._market_feed.stop()
            except Exception as exc:
                logger.warning("[Resubscribe] feed.stop() raised: %s", exc)
        success = self._start_market_feed()
        if success:
            with self._lock:
                self._health.reconnection_successes += 1
            self._reconnect_delay = self._config.reconnect_delay_sec
            self._reconnect_stuck_at = None
            # Open a new sustained-tick gate window so we can verify the
            # re-subscribe actually delivers ticks (vs repeating the
            # same snapshot-only state). Behaviour mirrors
            # ``_attempt_reconnect``'s success branch.
            self._post_reconnect_at = time.monotonic()
            self._post_reconnect_ticks = []
            logger.info(
                "[Resubscribe] successful — sustained-tick gate reopened "
                "(need %d ticks in %.1fs)",
                self._config.sustained_ticks_required,
                self._config.sustained_ticks_window_sec,
            )
        else:
            logger.warning(
                "[Resubscribe] _start_market_feed returned False — "
                "fall through to standard stale-threshold handling"
            )
        return success

    def _register_blend_position_mapping(
        self, signal: "CTraderTradeSignal", ctrader_position_id,
        wire_sl: Optional[float] = None, wire_tp: Optional[float] = None,
    ) -> None:
        """Wire a live-mode cTrader ``positionId`` to the blend_runner's
        canonical ``signal_id``.

        In live mode the ``paper_trader`` is bypassed entirely (orders go
        straight to cTrader via ``_execute_signal_live``), so
        ``paper_trader``'s ``on_trade_executed`` callback never fires and
        ``_on_trade_executed`` never gets a chance to wire the mapping.

        Without this mapping, :meth:`_on_position_closed` can't resolve
        the cTrader ``positionId`` back to the ``strategy_id + "_" +
        timestamp`` key the sizer stored risk under, so the first live
        close leaks a sizer risk slot (Phase 1A execution-path audit
        §5.4, "LIVE-mode position_id → signal_id mapping gap").

        Called from both:
        - the synchronous FILLED branch in :meth:`_execute_signal_live`
          (most live fills — ``event.wait()`` returned FILLED)
        - the late-fill FILLED branch in :meth:`_release_late` (audit
          §5.4 recommendation: covers the race where the execution
          event arrives after ``event.wait()`` timed out)
        """
        blend_runner = getattr(self, "_blend_runner", None)
        if blend_runner is None:
            return
        if not isinstance(ctrader_position_id, int) or ctrader_position_id == 0:
            return
        try:
            signal_id = blend_runner.make_signal_id(signal)
        except Exception as exc:
            logger.warning(
                "Could not build blend signal_id for cTrader position %s: %s",
                ctrader_position_id,
                exc,
            )
            return
        try:
            blend_runner.register_position_mapping(
                str(ctrader_position_id), signal_id,
                # Card 87a0d80a r2: sync-FILLED fill rows record the WIRE
                # SL/TP new_order received (ladder relocation included);
                # None → row falls back to the signal values.
                wire_sl_price=wire_sl, wire_tp_price=wire_tp,
            )
        except Exception as exc:
            # Defensive — never let a mapping failure break the trade path.
            logger.warning(
                "register_position_mapping failed for cTrader position %s: %s",
                ctrader_position_id,
                exc,
            )

    def _on_trade_executed(self, result):
        # Phase 6A: Map position_id → signal_id for close() wiring.
        # The blend_runner registers risk under signal_id = strategy_id + "_" +
        # timestamp.  PaperTrader creates a Position with position_id = "POS_...".
        # We capture the mapping here so _on_position_closed can resolve it.
        if hasattr(result, "position") and result.position and hasattr(result, "signal") and result.signal:
            position_id = result.position.position_id
            signal = result.signal
            signal_id = (signal.strategy_id or "") + "_" + str(signal.timestamp.timestamp() if signal.timestamp else "")
            self._position_id_to_signal_id[position_id] = signal_id

            blend_runner = getattr(self, "_blend_runner", None)
            if blend_runner is not None and hasattr(blend_runner, "register_position_mapping"):
                blend_runner.register_position_mapping(position_id, signal_id)

        # Scaled-exit ladder (card 7ca2d6d2): variant-lane registration on
        # fill. Inert unless config.ladder_variant is set.
        self._register_ladder_position(result)

        if self._trade_logger and result.order:
            # Propagate strategy_id from the originating signal so downstream
            # surfaces (TradeRecord + Discord notification) carry real provenance
            # instead of "unknown". Card 21bf4320 / Rin F-1.
            strategy_id = ""
            if getattr(result, "signal", None) is not None:
                strategy_id = getattr(result.signal, "strategy_id", "") or ""
            self._trade_logger.log_trade_opened(
                result.order, result.position, strategy_id=strategy_id
            )
        # Card 8a5394f9: append the frozen-schema fill row to the wave-5
        # demo trades.jsonl (no-op unless the demo subsystem is active).
        if getattr(self, "_demo_judge", None) is not None:
            try:
                self._demo_judge.on_fill(result)
            except Exception as exc:
                logger.warning("demo trades.jsonl fill write failed (non-fatal): %s", exc)
        self._trigger_callback("on_trade_executed", result)

    def _on_broker_position_closed(self, payload: dict) -> None:
        """Live close seam (card df83a7e6): broker-side SL/TP closes.

        The BrokerSpotFeed delivers close verdicts for TRACKED positions via
        its ``on_position_closed`` callback — either a broker-forged
        close-class order event (unknown order id, tracked position id) or
        a reconcile-sweep detection (position absent from the broker
        positions() snapshot). This handler reshapes the payload into a
        close record and routes it through the SAME ``_on_position_closed``
        path paper closes use, so blend_runner slot release + RSI v2 close
        emission + trade logging all run identically.

        Honesty contract: ``closed_pnl_raw`` is None when the close source
        carries no realized PnL (the current broker wire exposes none for
        SL/TP closes — deal history is not on the IPC surface), so the RSI
        v2 ledger emits an honestly outcome-less close row instead of a
        fabricated 0.0-R. The trade-log record keeps the pre-existing 0.0
        convention (``getattr(position, "closed_pnl", 0.0)``) for the ops
        surface.
        """
        position_id = payload.get("position_id")
        if position_id in (None, "", 0):
            logger.warning(
                "Broker feed close event without position_id — ignored "
                "(payload=%r)", payload,
            )
            return
        pnl_raw = payload.get("closed_pnl")
        pnl_known = isinstance(pnl_raw, (int, float)) and not isinstance(pnl_raw, bool)
        direction = payload.get("direction")
        if direction is None or not hasattr(direction, "value"):
            direction = SimpleNamespace(value=str(direction or "unknown"))
        record = SimpleNamespace(
            position_id=str(position_id),
            # trade-log convention (ops surface): 0.0 when unknown
            closed_pnl=float(pnl_raw) if pnl_known else 0.0,
            # honest ledger value: None when unknown → outcome_r=None row
            closed_pnl_raw=float(pnl_raw) if pnl_known else None,
            closed_price=payload.get("closed_price"),
            entry_price=payload.get("entry_price"),
            symbol=str(payload.get("symbol") or ""),
            direction=direction,
            opened_at=None,
            closed_at=datetime.now(timezone.utc),
            volume=0.0,
            stop_loss=None,
            take_profit=None,
            comment=str(payload.get("reason") or "broker_close"),
        )
        try:
            self._on_position_closed(record)
        except Exception:  # noqa: BLE001 — a close seam failure must not kill the feed thread
            logger.exception(
                "close-seam: handling broker-side close for position %s "
                "failed (contained)", position_id,
            )

    def _on_position_closed(self, position):
        # ── Volume-aware close classifier (card 7ca2d6d2, design §4.2) ──
        # A close event for a ladder-managed position is classified PARTIAL
        # (slice close: update volume ledger, NO slot release, NO terminal
        # trading.db row, NO streak update, NO on_position_closed callback)
        # or TERMINAL (existing close path, byte-identical). Inert when the
        # ladder is disabled: with self._ladder None every close falls
        # through to the historical path below.
        ladder = getattr(self, "_ladder", None)
        _ladder_rung = None  # card 4efc2be8: forwarded to the blend close verdict
        if ladder is not None:
            try:
                verdict = ladder.resolve_close(
                    str(getattr(position, "position_id", "")),
                    getattr(position, "volume", None),
                )
            except Exception:  # noqa: BLE001 — classification failure must not drop a close
                logger.exception(
                    "ladder close classification failed for %s — treating "
                    "as TERMINAL (existing path)",
                    getattr(position, "position_id", "?"),
                )
                verdict = {"kind": CLOSE_TERMINAL}
            # Rin M1: the terminal emission path runs AFTER the controller
            # popped the state, so the provider lookup there returns [].
            # Forward the verdict's rung actions as a ONE-SHOT override the
            # blend runner consumes on the next emitted close row.
            if verdict.get("rung_actions"):
                # Card 4efc2be8: a terminal close resolving a pending rung
                # classifies ladder_rung_N on the close row.
                if verdict.get("rung") is not None:
                    _ladder_rung = verdict.get("rung")
                _br = getattr(self, "_blend_runner", None)
                if _br is not None and hasattr(_br, "set_ladder_attribution_override"):
                    try:
                        _br.set_ladder_attribution_override(verdict["rung_actions"])
                    except Exception:  # noqa: BLE001 — attribution must not drop a close
                        logger.exception("ladder attribution override failed (non-fatal)")
            if verdict["kind"] != CLOSE_TERMINAL:
                # Partial slice close: accrue nothing terminal. The slice's
                # realized PnL rides on the position's ledger via the
                # remaining-volume accounting; the terminal row is written
                # once, at the final close (design §4.2 v1 semantics: slot
                # release stays terminal-only).
                # Re-track in the broker feed (card 7ca2d6d2): the adapter
                # untracks a position on ANY close event, but a ladder slice
                # leaves the remainder OPEN broker-side. Without re-tracking,
                # the terminal close of the remainder would park untracked
                # and never reach this seam. opened_monotonic is aged past
                # the reconcile grace window (adapter floor 60s) so a genuine
                # broker-side absence of the remainder is still detected.
                _feed = getattr(self, "_market_feed", None)
                _tracked = getattr(_feed, "_tracked_positions", None)
                if isinstance(_tracked, dict):
                    _pid = getattr(position, "position_id", "")
                    try:
                        _key = int(_pid)
                    except (TypeError, ValueError):
                        _key = None
                    if _key is not None and _key not in _tracked:
                        _tracked[_key] = {
                            "order_id": f"ladder-partial-{_key}",
                            "symbol": getattr(position, "symbol", ""),
                            "entry_price": getattr(position, "entry_price", None),
                            "direction": getattr(position, "direction", None),
                            "opened_monotonic": time.monotonic() - 120.0,
                        }
                _state = ladder.state(getattr(position, "position_id", ""))
                logger.info(
                    "[LADDER] partial close %s: slice=%.4f rung=%s "
                    "remaining=%.4f — no slot release, no terminal row",
                    getattr(position, "position_id", "?"),
                    verdict.get("slice_volume"), verdict.get("rung"),
                    _state.remaining_volume if _state is not None else 0.0,
                )
                return

        # Phase 6A: Wire close() into blend_runner → sizer.
        # When a position closes (SL hit, TP hit, or manual close), the
        # reserved risk must be released and PnL recorded.
        blend_runner = getattr(self, "_blend_runner", None)
        # Card ea7a2d6b (AC4): resolved close-time signal id. Live fills
        # register on the BLEND runner's map (_register_blend_position_mapping);
        # the engine-side map is paper-path-only and empty in live mode, and
        # close_position POPS the blend entry — so resolution must happen
        # BEFORE the close dispatch or every lookup below degenerates to the
        # position-id fallback ('signal_id=<pid>' ops line, strategy_name=''
        # in trading.db).
        _resolved_signal_id = None
        if blend_runner is not None:
            # Card df83a7e6: close records from the live broker-side seam
            # carry ``closed_pnl_raw`` (None = realized PnL not on the wire
            # — never fabricate 0.0-R into the ledger). Paper positions
            # keep the historical closed_pnl contract.
            if hasattr(position, "closed_pnl_raw"):
                pnl = position.closed_pnl_raw
            else:
                pnl = getattr(position, "closed_pnl", 0.0)
            position_id = getattr(position, "position_id", "")

            _blend_map = getattr(blend_runner, "_position_id_to_signal_id", None)
            _resolved_signal_id = (
                _blend_map.get(position_id) if isinstance(_blend_map, dict) else None
            )
            if hasattr(blend_runner, "close_position"):
                # Card ea7a2d6b (AC1): the wire-verified close price is in
                # hand — pass it through so the RSI v2 close row carries a
                # real exit_price instead of an honest-unknown. Card
                # 4efc2be8: the ladder rung verdict rides along so the
                # blend runner classifies ladder_rung_N BEFORE on_fill.
                blend_runner.close_position(
                    position_id, pnl,
                    exit_price=getattr(position, "closed_price", None),
                    ladder_rung=_ladder_rung,
                )
            elif hasattr(blend_runner, "on_fill"):
                # Backward-compat: resolve signal_id from engine mapping
                signal_id = self._position_id_to_signal_id.pop(position_id, position_id)
                close_price = getattr(position, "closed_price", None) or getattr(position, "current_price", 0.0)
                blend_runner.on_fill(signal_id, close_price, pnl)

            # Log with signal_id, pnl, and remaining open_risk
            sizer = getattr(blend_runner, "_sizer", None)
            remaining_open_risk = sizer.open_risk if sizer is not None else 0.0
            signal_id = _resolved_signal_id or self._position_id_to_signal_id.get(
                position_id, position_id
            )
            logger.info(
                "Position closed: signal_id=%s pnl=%s open_risk=%.2f",
                signal_id,
                ("%.2f" % pnl) if pnl is not None else "unknown",
                remaining_open_risk,
            )
        # Persist closed trade to trading.db (DEBT card 248d4f98)
        try:
            from data.trading_db import insert_closed_trade

            sig_id = _resolved_signal_id or self._position_id_to_signal_id.get(position_id, "")  # card ea7a2d6b: blend map (popped by close_position above) before the engine-map fallback — card 7ca2d6d2: was position_id_to_signal_id (no underscore) — AttributeError swallowed as non-fatal, so trading.db close rows were never written on the live seam
            # strategy_id is the prefix before the last underscore-timestamp
            strategy = sig_id.rsplit("_", 1)[0] if "_" in sig_id else sig_id
            direction = position.direction.value if hasattr(position.direction, "value") else str(position.direction)
            insert_closed_trade(
                trade_id=str(position_id),
                strategy_name=strategy,
                symbol=position.symbol,
                direction=direction,
                entry_price=position.entry_price,
                exit_price=getattr(position, "closed_price", None),
                entry_time=getattr(position, "opened_at", None),
                exit_time=getattr(position, "closed_at", None),
                lot_size=getattr(position, "volume", 0.0),
                stop_loss=getattr(position, "stop_loss", None),
                take_profit=getattr(position, "take_profit", None),
                source="live" if getattr(self._config, "live_mode", False) else "paper",
                # typed float column: unknown realized PnL (live close seam,
                # card df83a7e6) stores the paper-convention 0.0 — the RSI v2
                # ledger keeps the honest None upstream.
                pnl=pnl if pnl is not None else 0.0,
                close_reason=getattr(position, "comment", "") or None,
            )
        except Exception as db_exc:
            logger.warning("trading.db write failed (non-fatal): %s", db_exc)

        if self._trade_logger:
            # Card ea7a2d6b (AC4): per-row provenance — the resolved
            # close-time signal id ("" when unknown). The CSV strategy_id
            # column is the provenance surface; the roster-joined stem is
            # only the filename (NAME_MAX-capped, card 7b5f6e0e).
            self._trade_logger.log_position_closed(
                position, strategy_id=_resolved_signal_id or ""
            )
        # Card 8a5394f9: append the frozen-schema close row to the wave-5
        # demo trades.jsonl, attributed via the engine's position->signal
        # map (signal_id = strategy + "_" + timestamp, so the strategy is
        # the prefix before the final underscore). No-op unless active.
        if getattr(self, "_demo_judge", None) is not None:
            try:
                _demo_pos_id = getattr(position, "position_id", "")
                _demo_sig_id = _resolved_signal_id or self._position_id_to_signal_id.get(_demo_pos_id, "")
                _demo_strategy = _demo_sig_id.rsplit("_", 1)[0] if "_" in _demo_sig_id else _demo_sig_id
                self._demo_judge.on_close(position, strategy=_demo_strategy or None)
            except Exception as exc:
                logger.warning("demo trades.jsonl close write failed (non-fatal): %s", exc)
        # Phase 1d: feed the BehavioralPolicy streak counter. A losing
        # close increments the counter (used by streak-loss cooldown);
        # a winning close resets it. ``closed_pnl`` is signed — positive
        # for wins, negative for losses. Attribute may be missing on
        # synthetic position objects during tests, so guard with getattr.
        closed_pnl = getattr(position, "closed_pnl", None)
        if closed_pnl is not None:
            with self._lock:
                if closed_pnl > 0:
                    self._consecutive_losses = 0
                elif closed_pnl < 0:
                    self._consecutive_losses += 1
        self._trigger_callback("on_position_closed", position)

    def _update_health(self):
        with self._lock:
            if self._start_time:
                self._health.uptime_sec = (datetime.now(timezone.utc) - self._start_time).total_seconds()

    def _trigger_callback(self, event: str, *args, **kwargs):
        for evt, callback in self._callbacks:
            if evt == event:
                try:
                    callback(*args, **kwargs)
                except Exception as e:
                    logger.error("Callback error for %s: %s", event, e)

    def _on_shutdown(self, signum, frame):
        logger.info("Shutdown signal received (sig=%d)", signum)
        self.stop()
        # Card af0b0301 / AC3: exit the process cleanly after engine stop.
        # This is the engine's service-runner contract: SIGTERM → engine
        # stopped → process exits 0. Rationale: run_wave5_paper_demo.py
        # (the systemd entrypoint) parks its main loop on its own stop
        # threading.Event, but start() overwrites the entrypoint's
        # SIGTERM/SIGINT handlers with this one — so the entrypoint's stop
        # event is never set and its main loop would park forever after
        # stop() returns, hitting systemd's stop-sigterm timeout (45s) and
        # a roster SIGKILL. stop() has already completed persistence + the
        # final heartbeat + the "Forward test stopped" log by this point,
        # so a clean exit is the correct terminal action.
        _hard_exit(0)

    def preload_bars(self, symbol: str, period_minutes: int, bars: list[Bar]):
        """Preload historical bars for a specific symbol+timeframe."""
        key = self._bar_key(symbol, period_minutes)
        # Card a41fe19f rework F2: preload is a bar-cache writer, so it
        # holds the same lock as the live ``_store_bar`` path and bumps
        # the generation the stale-order check's identity recheck reads.
        with self._lock:
            self._bars[key] = bars[-self._config.max_bars_per_symbol :]
            self._bar_cache_generation += 1
        logger.info("Preloaded %d bars into key '%s'", len(self._bars[key]), key)

    def get_bars_including_forming(self, symbol: str, period_minutes: int) -> list[Bar]:
        """Get bars for a symbol+timeframe.

        WARNING: Includes the current FORMING bar as the last element if one exists.
        Do NOT use this for strategy evaluation — use self._bars directly instead.
        """
        key = self._bar_key(symbol, period_minutes)
        bars = list(self._bars.get(key, []))
        current = self._current_bar.get(key)
        if current is not None:
            bars.append(current)
        return bars

    def get_stats(self) -> dict:
        self._update_health()
        stats = self._paper_trader.get_stats() if self._paper_trader else None
        health = self.health
        return {
            "health": {
                "connected": health.connected,
                "last_tick_at": health.last_tick_at.isoformat() if health.last_tick_at else None,
                "ticks_received": health.ticks_received,
                "ticks_per_second": round(health.ticks_per_second, 2),
                "uptime_sec": round(health.uptime_sec, 1),
                "current_spread": round(self._current_spread, 5),
                # Phase 1d: kill-criteria + behavioral-policy diagnostics.
                "signals_killed_by_criteria": self._health.signals_killed_by_criteria,
                "behavioral_adjustments": self._health.behavioral_adjustments,
                "last_kill_reasons": list(self._health.last_kill_reasons),
                "last_behavioral_multiplier": self._health.last_behavioral_multiplier,
            },
            "trading": {
                "current_balance": stats.current_balance if stats else 0,
                "trades_executed": stats.trades_executed if stats else 0,
                "trades_rejected": stats.trades_rejected if stats else 0,
                "signals_blocked_by_risk": stats.signals_blocked_by_risk if stats else 0,
                "realized_pnl": stats.realized_pnl if stats else 0,
                "unrealized_pnl": stats.unrealized_pnl if stats else 0,
            },
            # S1: Per-strategy diagnostic stats
            "strategy_stats": {
                sname: {
                    "evals": self._strategy_eval_counts.get(sname, 0),
                    "no_signal": self._strategy_no_signal_counts.get(sname, 0),
                    "last_eval_ago_sec": round(time.monotonic() - self._strategy_last_eval.get(sname, 0), 1),
                }
                for sname in sorted(self._strategy_eval_counts)
            },
        }
