"""Tournament harness — register strategies, run them unmodified, score FTMO columns.

Card db04d5b5 (walking skeleton).  The harness:

1. Resolves a default DuckDB bar source (data/ayumi_market.duckdb in the
   primary/main worktree; overridable via ``--db-path`` or ``AYUMI_DUCKDB_PATH``).
   The primary-worktree lookup mirrors ``scripts/backtest_blend_harness.py``'s
   isolation-guard resolver so the harness works whether it is invoked from
   main, a feature worktree, or CI without surprising per-tree bar state.
2. Loads USDJPY H1 bars (deterministic smoke slice: 7 days, ~120 bars).
3. For each strategy id provided, instantiates the strategy class from
   ``STRATEGY_CLASS_MAP`` (the canonical id → class registry), walks the
   bars chronologically (each strategy sees a sliding ``MarketState``),
   captures every ``StrategySignal``, and runs a deterministic OHLC-bar
   trade simulator that fills on entry, exits on SL (worst-case) or TP,
   and tracks per-strategy equity curves.
4. Builds a ScorecardRow per strategy via
   :func:`tournament.scorecard.build_scorecard_row`, ranks the rows
   deterministically, and returns the rows + metadata to the caller.

Strategies are NEVER modified.  ``STRATEGY_CLASS_MAP`` is the only place
that maps strategy id to a concrete class; adding a new strategy means
adding one line here, not editing strategy code.
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
import inspect
import logging
import multiprocessing
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection
    from pandas import DataFrame

import duckdb

from tournament.scorecard import Scorecard, build_scorecard_row
from tournament.strategy_indicator_cache import install_strategy_indicator_cache

logger = logging.getLogger("ayumi.tournament.harness")

# ── Strategy class registry ─────────────────────────────────────────────────
# Single source of truth mapping strategy_id (as registered in
# ``src.forex_bot.strategies.registry.default_registry()``) to its concrete
# class.  Strategies are imported lazily inside ``_build_strategy_class`` so
# the harness never touches a strategy module that the smoke run does not
# need (card risk 2: side-effect imports).
#
# To add a new strategy to the tournament: add ONE entry here.  Strategy
# source code under src/forex_bot/strategies/ remains unmodified.
STRATEGY_CLASS_MAP: dict[str, str] = {
    # id : "module:class_name"
    # ── Pre-existing (card db04d5b5) ──
    "srmr_plus": "strategies.srmr_plus:SRMRPlusStrategy",
    "bb_rsi_reversion": "strategies.bb_rsi_reversion:BBRSIMeanReversion",
    # ── Card c4b86732 registration sweep (runnable-as-is, config=None pattern) ──
    # Donchian + ATR trend-following (v2 — ISignalStrategy with init/shutdown)
    "donchian_atr_trend_v2": "strategies.donchian_atr_trend_v2:DonchianATRTrendV2Strategy",
    # Dual-timeframe squeeze (H1 context + M15 entry trigger)
    "dual_tf_squeeze_pro": "strategies.dual_tf_squeeze_pro:DualTFSqueezeProStrategy",
    # Killzone momentum (XAUUSD M5/H1 FX)
    "killzone_momentum": "strategies.killzone_momentum:KillzoneMomentumStrategy",
    # London breakout + retest (XAUUSD M15 primary)
    "london_breakout_retest": "strategies.london_breakout_retest:LondonBreakoutRetestStrategy",
    # Momentum trio (donchian / ATR-volatility / MA-trend)
    "momentum_donchian": "strategies.momentum:DonchianBreakoutStrategy",
    "momentum_atr_breakout": "strategies.momentum:ATRVolatilityBreakoutStrategy",
    "momentum_ma_trend": "strategies.momentum:MATrendFollowingStrategy",
    # EURUSD M15 momentum (M15-tuned)
    "momentum_m15": "strategies.momentum_m15:MomentumM15Strategy",
    # RSI threshold crossover (execution-path validation)
    "rsi_threshold": "strategies.rsi_threshold:SimpleRSIThresholdStrategy",
    # Session-range mean reversion
    "session_range_mean_reversion": "strategies.session_range_mean_reversion:SessionRangeMeanReversionStrategy",
    # Session-range MR + ICT confluence filter
    "session_range_mr_ict_filtered": "strategies.session_range_mr_ict_filtered:SessionRangeMRWithICTFilter",
    # TTC XAUUSD M15 (TTSStrategy adapter)
    "ttc_xauusd": "strategies.ttc_xauusd:TTCXAUUSDStrategy",
    # Volatility regime breakout
    "volatility_regime_breakout": "strategies.volatility_regime_breakout:VolatilityRegimeBreakoutStrategy",
    # Volatility squeeze (BB-in-KC)
    "volatility_squeeze": "strategies.volatility_squeeze:VolatilitySqueezeStrategy",
    # Donchian + ATR trend v1 (legacy)
    "donchian_atr_trend_v1": "strategies.donchian_atr_trend:DonchianATRTrendStrategy",
    # ── Card b3b3be87 registration sweep (factory-confluence, V2StrategyBase) ──
    # These derive from V2StrategyBase and REQUIRE a real V2Config (see
    # the V2-aware branch in _build_strategy_instance below).
    "kz-adx-v5": (
        "forex_bot.factory.templates.strategies_confluence:"
        "KillzoneAdxConfluenceStrategy"
    ),
    "dc-rsi-v5": (
        "forex_bot.factory.templates.strategies_confluence:"
        "DonchianRsiRegimeStrategy"
    ),
    "sq-vol-v5": (
        "forex_bot.factory.templates.strategies_confluence:"
        "SqueezeVolumeConfluenceStrategy"
    ),
    # ── DEAD/STALE — listed here for triage visibility, NOT registered ──
    # ORBStrategy: requires non-Optional `dict` config (config=None raises).
    # MTFFilteredMomentumStrategy: requires positional `inner_strategy`.
    # SessionBreakoutStrategy: requires non-Optional `dict` config.
}


def _build_strategy_instance(
    strategy_id: str,
    symbol: str | None = None,
    param_overrides: dict[str, float | int] | None = None,
):
    """Resolve a strategy id to a live instance via STRATEGY_CLASS_MAP.

    Raises ``KeyError`` for unknown ids, ``ImportError`` for missing modules.
    Returns the constructed instance.

    For strategies whose config can be symbol-aware (e.g. ``SRMRPlusConfig``
    needs ``symbol`` to resolve pip size for USDJPY), the harness passes
    the active symbol so the strategy runs unmodified — no code change
    is ever needed inside src/forex_bot/strategies/.

    Side-effect imports (e.g. yaml loaders) are isolated to first-call;
    subsequent imports hit the module cache.

    Card 6050b7f4 (m2): ``param_overrides`` injects per-candidate strategy
    params (e.g. ``{"adx_threshold": 18.9}``) into the constructed
    instance WITHOUT modifying strategy sources — the keys are validated
    against the class ``__init__`` signature and unknown keys raise
    ``ValueError`` (a silently ignored param would re-run the default the
    candidate exists to replace).  ``None``/``{}`` keeps the historical
    default-config behavior byte-identical.
    """
    if strategy_id not in STRATEGY_CLASS_MAP:
        raise KeyError(
            f"strategy_id '{strategy_id}' is not in STRATEGY_CLASS_MAP "
            f"(known ids: {sorted(STRATEGY_CLASS_MAP)})"
        )

    module_path, class_name = STRATEGY_CLASS_MAP[strategy_id].split(":", 1)
    import importlib

    module = importlib.import_module(module_path)
    cls = getattr(module, class_name)
    if strategy_id == "srmr_plus":
        # USDJPY at ~150-160 falls into the "price>=50" branch of
        # ``_resolve_pip_size`` which raises without an explicit symbol.
        # Pass through the active symbol so SRMR+ resolves its pip size
        # identically to the production launcher pattern (no strategy
        # code change needed).
        from strategies.srmr_plus import SRMRPlusConfig

        cfg_kwargs: dict = {"symbol": symbol}
        if param_overrides:
            import dataclasses

            known = {f.name for f in dataclasses.fields(SRMRPlusConfig)}
            unknown = sorted(set(param_overrides) - known)
            if unknown:
                raise ValueError(
                    f"strategy '{strategy_id}': param overrides {unknown} are "
                    f"not SRMRPlusConfig fields (accepted: {sorted(known)})"
                )
            cfg_kwargs.update(param_overrides)
        return cls(config=SRMRPlusConfig(**cfg_kwargs))

    # Card 9e9aaf30 (adapter fix): strategies in ``STRATEGY_CLASS_MAP`` use
    # heterogeneous constructor shapes — some accept ``config=``, some take
    # positional kwargs (donchian/ATR/MA trio), some take a single
    # ``mr_config``/``ict_config`` pair, and at least one (TTCXAUUSDStrategy)
    # takes no args at all.  The previous blanket ``cls(config=None)`` raised
    # ``TypeError`` for 5 of 17 strategies; the tournament loop swallowed
    # that into ``skipped: True`` so 12 strategies never ran.
    #
    # We now inspect the class ``__init__`` signature and call accordingly.
    # Constraint (AC2): strategy sources stay UNMODIFIED — this is the only
    # place where the cross-strategy shape mismatch is reconciled.
    try:
        init_sig = inspect.signature(cls.__init__)
    except (TypeError, ValueError):
        # Built-in / C-implemented __init__ (rare in this registry); fall
        # back to a no-arg call so we don't pass an unexpected kwarg.
        if param_overrides:
            raise ValueError(
                f"strategy '{strategy_id}': cannot inject param overrides "
                f"{sorted(param_overrides)} into a C-implemented __init__"
            ) from None
        return cls()

    params = init_sig.parameters
    # Drop the implicit ``self`` parameter.
    has_config_kwarg = "config" in params
    has_any_non_self_kwarg = any(
        name != "self"
        and p.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
        for name, p in params.items()
    )

    # Card 6050b7f4 (m2): validate override keys against the ACTUAL
    # constructor surface BEFORE constructing — fail loud on unknown keys.
    if param_overrides:
        allowed = {
            name
            for name, p in params.items()
            if name not in ("self", "config")
            and p.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        }
        unknown = sorted(set(param_overrides) - allowed)
        if unknown:
            raise ValueError(
                f"strategy '{strategy_id}': param overrides {unknown} are not "
                f"accepted by {cls.__name__}.__init__ (accepted: {sorted(allowed)}); "
                f"a silently ignored param would run the default instead of "
                f"the candidate's grid point"
            )
        overrides = dict(param_overrides)
    else:
        overrides = {}

    if has_config_kwarg:
        # Card b3b3be87: V2StrategyBase subclasses (factory-confluence
        # strategies) must NEVER receive config=None — V2StrategyBase._signal
        # calls pip_size(self.config.symbol), which raises AttributeError when
        # config is None. Detect by CLASS (not by strategy-id string) and
        # construct them with a real V2Config, passing the harness symbol
        # through when available (V2Config defaults to XAUUSD otherwise).
        # Every other config= strategy keeps its existing config=None path.
        from forex_bot.factory.templates.strategies_v2 import (
            V2Config,
            V2StrategyBase,
        )

        if issubclass(cls, V2StrategyBase):
            return cls(
                config=V2Config(symbol=symbol) if symbol else V2Config(),
                **overrides,
            )
        # Shape A/B/F: strategies that accept ``config=``. Pass None so the
        # strategy's own defaults apply (matches pre-fix behavior for the
        # srmr_plus / bb_rsi_reversion / donchian_atr_trend_v2 / v1 paths
        # which used ``cls(config=None)`` successfully).
        return cls(config=None, **overrides)
    if has_any_non_self_kwarg:
        # Shape C/D: positional/kw-only args but no ``config=``. Construct
        # with no args so each strategy's own defaults are used; this is the
        # safest additive change — we never invent config values the
        # strategy author did not specify.
        return cls(**overrides)
    if overrides:
        raise ValueError(
            f"strategy '{strategy_id}': {cls.__name__} takes no constructor "
            f"params — cannot inject {sorted(overrides)}"
        )
    # Shape E: no-arg constructors (e.g. TTCXAUUSDStrategy monkey-patches
    # module-level constants in its module body, then constructs trivially).
    return cls()


class TournamentEmptyWindow(Exception):
    """Raised when the harness window contains 0 bars."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class TournamentNoSignals(TournamentEmptyWindow):
    """Raised when a registered strategy emits 0 signals over the window.

    Card c4b86732 (fail-loud guard, AC1).  A registered strategy that
    processes 0 bars OR emits 0 signals over the window must never exit
    silently — the harness raises this exception so the CLI surfaces a
    non-zero exit + clear error naming strategy/symbol/window.

    Subclasses :class:`TournamentEmptyWindow` so existing
    ``except TournamentEmptyWindow`` handlers in the CLI catch both
    cases (0 bars in window AND 0 signals per registered strategy).
    """

    def __init__(self, strategy_id: str, symbol: str, timeframe: str,
                 start_date: str | None, end_date: str | None,
                 bars_processed: int, signals_emitted: int):
        detail = (
            f"strategy '{strategy_id}' produced 0 signals on "
            f"{symbol}/{timeframe} window {start_date}..{end_date} "
            f"(bars_processed={bars_processed}, signals={signals_emitted}). "
            f"This indicates a configuration/window mismatch — the harness "
            f"exits non-zero to surface the silent-death failure mode."
        )
        super().__init__(detail)
        self.strategy_id = strategy_id
        self.symbol = symbol
        self.timeframe = timeframe
        self.start_date = start_date
        self.end_date = end_date
        self.bars_processed = bars_processed
        self.signals_emitted = signals_emitted


class TournamentHoldoutViolation(TournamentEmptyWindow):
    """Raised when the requested window overlaps holdout-flagged bars.

    Card 6050b7f4 (m1 governance requirement — first-fire finding
    2026-11-17): ``bars_legacy_v1`` carries an ``is_holdout`` flag marking
    bars withheld as out-of-sample (burnt OOS).  Re-evaluating strategies
    over a window that overlaps burnt OOS silently scores the factory on
    data it has already spent, so the bar loader hard-fails instead of
    loading.

    Subclasses :class:`TournamentEmptyWindow` so every existing
    ``except TournamentEmptyWindow`` handler (CLI exit-1 path, matrix
    worker runner) routes this to the loud failure path unchanged.
    """

    def __init__(self, symbol: str, timeframe: str,
                 start_date: str | None, end_date: str | None,
                 counts: dict[str, int]):
        breakdown = ", ".join(f"{t}={n}" for t, n in sorted(counts.items()))
        detail = (
            f"window {start_date}..{end_date} on {symbol}/{timeframe} "
            f"overlaps holdout-flagged bars (burnt OOS must never be "
            f"re-evaluated; card 6050b7f4): {breakdown}.  Narrow the "
            f"window to exclude the holdout span."
        )
        super().__init__(detail)
        self.symbol = symbol
        self.timeframe = timeframe
        self.start_date = start_date
        self.end_date = end_date
        self.counts = dict(counts)


@dataclass(frozen=True)
class HoldoutScanResult:
    """Per-table holdout-flag counts for one candidate window.

    Keys are only present for tables that EXIST and carry a usable
    ``is_holdout`` registry; a DB with no holdout registry at all scans
    as ``counts={}`` and ``registry_description == "none"`` (nothing to
    assert against — recorded, never invented).
    """

    counts: dict[str, int]

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def registry_description(self) -> str:
        if not self.counts:
            return "none"
        return "+".join(sorted(self.counts))


# ── DuckDB path resolution ───────────────────────────────────────────────────


def _main_worktree_root() -> Path | None:
    """Return the PRIMARY (main) worktree's repo root via ``git worktree list``.

    Mirrors ``scripts/backtest_blend_harness.py:_main_worktree_root`` (card
    e1e32b07).  On ANY failure returns ``None`` so the caller can fall back
    to the current tree.  Bare and detached worktrees are skipped so a
    bare-repo layout cannot be selected as the data root.
    """
    try:
        completed = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],  # noqa: S607
            cwd=str(Path.cwd()),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        logger.debug("_main_worktree_root: git failed (%s); falling back", exc)
        return None
    if completed.returncode != 0:
        logger.debug("_main_worktree_root: git rc=%s; falling back", completed.returncode)
        return None
    for block in completed.stdout.split("\n\n"):
        path_line: str | None = None
        bare = False
        detached = False
        for line in block.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped == "bare":
                bare = True
            elif stripped == "detached":
                detached = True
            elif stripped.startswith("worktree "):
                path_line = stripped[len("worktree "):].strip()
        if path_line is None:
            continue
        if bare or detached:
            continue
        if not path_line:
            return None
        try:
            candidate = Path(path_line)
        except (TypeError, ValueError):
            return None
        if candidate.is_dir():
            return candidate
        return None
    return None


def _project_root() -> Path:
    """Resolve the current tree's repo root (parent of ``src/``)."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src").is_dir():
            return parent
    # last-resort: cwd
    return Path.cwd()


def resolve_default_duckdb_path() -> Path:
    """Resolve the default DuckDB bar source.

    Search order (first hit wins):

    1. ``AYUMI_DUCKDB_PATH`` env var (explicit override; primary CI hook).
    2. ``<main_worktree>/data/ayumi_market.duckdb`` via ``git worktree list``
       (the same isolation pattern as ``scripts/backtest_blend_harness.py``).
    3. ``<current_tree>/data/ayumi_market.duckdb``.

    Note: even when this function returns a path that exists, callers
    should still treat a missing file as a hard error — duckdb raises
    ``IOException`` on open, which we re-raise as ``TournamentEmptyWindow``
    if the file is absent so the smoke run can surface a clear message.
    """
    env = os.environ.get("AYUMI_DUCKDB_PATH", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    main_root = _main_worktree_root()
    candidates: list[Path] = []
    if main_root is not None:
        candidates.append(main_root / "data" / "ayumi_market.duckdb")
    candidates.append(_project_root() / "data" / "ayumi_market.duckdb")
    for c in candidates:
        if c.is_file():
            return c
    # Default to main_root candidate (or first) so the caller can surface a
    # meaningful "file not found" error at open-time.
    return candidates[0]


# ── Bar loading ──────────────────────────────────────────────────────────────


def _bars_table_columns(con: "DuckDBPyConnection") -> set[str]:
    """Return the lowercased column-name set of the ``bars`` table.

    Card 74760935 (schema adapter): used to detect WHICH bars schema a
    DB carries before building the SELECT.  The legacy (pre-repair /
    ``.bak``) schema carries ``spread_pips``; the current writer schema
    (``forex_bot.storage.market_duckdb_writer._BAR_DDL``, post 8254eefb)
    does NOT.  Selecting ``spread_pips`` unconditionally crashes with a
    DuckDB ``BinderException`` on current-schema DBs — the failure
    tsubaki hit during the e4e9ffb8 smoke executions.
    """
    rows = con.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'bars'"
    ).fetchall()
    return {str(r[0]).lower() for r in rows}


def _table_columns(con: "DuckDBPyConnection", table: str) -> set[str]:
    """Return the lowercased column-name set of ``table``.

    Card 6050b7f4 (m1): companion to :func:`_bars_table_columns` for the
    other tables the holdout scan inspects (``bars_legacy_v1``).  A
    missing table yields an empty set, so callers gate on presence via
    ``information_schema.tables`` first.
    """
    rows = con.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = ?",
        [table],
    ).fetchall()
    return {str(r[0]).lower() for r in rows}


def _holdout_flagged_bar_counts(
    con: "DuckDBPyConnection",
    *,
    symbol: str,
    timeframe: str,
    start_ts: int | None,
    end_ts: int | None,
) -> HoldoutScanResult:
    """Count holdout-flagged bars overlapping the window, per registry.

    Card 6050b7f4 (m1 governance): burnt OOS (``is_holdout``) must never
    be re-evaluated, so the loader scans every holdout-capable table and
    the caller hard-fails when the window overlaps any flagged bar.

    Registries checked (whitelist — identifiers are never interpolated
    from data):

    * ``bars.is_holdout`` — when the column exists on the live table;
    * ``bars_legacy_v1.is_holdout`` — when the legacy table exists and
      carries the flag plus the join keys (symbol/timeframe/timestamp).

    A DB with neither registry scans as ``counts={}`` — recorded as
    ``registry_description == "none"`` in the window meta, never treated
    as a silent pass-by-assertion.
    """
    tables = {
        str(r[0]).lower()
        for r in con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main'"
        ).fetchall()
    }
    counts: dict[str, int] = {}
    for table in ("bars", "bars_legacy_v1"):
        if table not in tables:
            continue
        cols = _table_columns(con, table)
        if not {"symbol", "timeframe", "timestamp_utc", "is_holdout"} <= cols:
            continue
        query = (
            f"SELECT count(*) FROM {table} "  # noqa: S608 — table from fixed whitelist
            "WHERE symbol = ? AND timeframe = ? AND is_holdout"
        )
        params: list = [symbol, timeframe]
        if start_ts is not None:
            query += " AND timestamp_utc >= ?"
            params.append(start_ts)
        if end_ts is not None:
            query += " AND timestamp_utc <= ?"
            params.append(end_ts)
        counts[table] = int(con.execute(query, params).fetchone()[0])
    return HoldoutScanResult(counts=counts)


def load_bars_for_window(
    db_path: Path | str,
    *,
    symbol: str = "USDJPY",
    timeframe: str = "H1",
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[DataFrame, int]:
    """Load bar window from DuckDB into a sorted DataFrame.

    Returns ``(df, raw_row_count)``.  ``raw_row_count`` is the row count
    BEFORE the in-Python window filter — used by callers to detect empty
    vs filtered windows.

    Raises ``TournamentEmptyWindow`` when no rows match the query (covers
    edge case 3: empty dataset path).

    Card 74760935 (reader schema adapter): accepts BOTH bars schemas —

    * legacy (pre-repair ``.bak`` artifacts): per-bar ``spread_pips`` is
      read from the column exactly as before;
    * current writer schema (post 8254eefb, no ``spread_pips`` column):
      ``spread_pips`` is synthesized from the Liora venue spread table
      (``forex_bot.factory.spread_costs.default_spread_costs`` — the same
      single source of truth the factory cost path uses).  A symbol with
      no venue entry raises ``KeyError``; the harness never invents a
      spread value.

    The df carries ``attrs["spread_pips_source"]`` (``"bars.spread_pips_column"``
    vs ``"venue_spread_table"``) so callers can record which path fed the
    run; ``TournamentHarness.run()`` surfaces it in ``bar_window_meta``.
    """
    db = Path(db_path)
    if not db.is_file():
        raise TournamentEmptyWindow(
            f"duckdb file not found: {db} — set AYUMI_DUCKDB_PATH or pass --db-path"
        )

    import pandas  # noqa: F401 — type only; duckdb.fetch_df returns a pandas DataFrame

    con: DuckDBPyConnection = duckdb.connect(str(db), read_only=True)
    try:
        has_spread_column = "spread_pips" in _bars_table_columns(con)
        select_cols = (
            "timestamp_utc, open, high, low, close, volume, spread_pips"
            if has_spread_column
            else "timestamp_utc, open, high, low, close, volume"
        )
        query = f"SELECT {select_cols} FROM bars WHERE symbol = ? AND timeframe = ?"
        params: list = [symbol.upper(), timeframe]

        start_ts: int | None = None
        end_ts: int | None = None
        if start_date is not None:
            start_ts = int(
                datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
            )
            query += " AND timestamp_utc >= ?"
            params.append(start_ts)
        if end_date is not None:
            end_ts = int(
                datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
                + 86399  # end-of-day inclusive
            )
            query += " AND timestamp_utc <= ?"
            params.append(end_ts)
        query += " ORDER BY timestamp_utc ASC"

        df = con.execute(query, params).fetch_df()
        # Card 6050b7f4 (m1): scan holdout registries on the SAME open
        # connection.  The raise itself happens AFTER the empty-window
        # guard below so an empty window still surfaces the window error
        # with priority (same ordering rule as the venue-spread fill).
        holdout = _holdout_flagged_bar_counts(
            con,
            symbol=symbol.upper(),
            timeframe=timeframe,
            start_ts=start_ts,
            end_ts=end_ts,
        )
    finally:
        con.close()

    if has_spread_column:
        df.attrs["spread_pips_source"] = "bars.spread_pips_column"
    else:
        df.attrs["spread_pips_source"] = "venue_spread_table"

    if df.empty:
        raise TournamentEmptyWindow(
            f"no {timeframe} bars for {symbol} in window "
            f"(start={start_date}, end={end_date}, db={db})"
        )

    if not has_spread_column:
        # Card 74760935: current writer schema — map the absent per-bar
        # spread onto the venue spread table (same fallback the factory
        # cost path uses).  AFTER the empty-window check so an empty
        # window surfaces the window error, not a symbol-coverage error.
        df["spread_pips"] = _venue_spread_pips(symbol)

    # Card 6050b7f4 (m1 governance): holdout exclusion is a HARD
    # precondition — a window overlapping burnt OOS never loads, no
    # strategy ever sees those bars.  Enforcement + the registry that
    # backed it travel with the df attrs so run() can state them in the
    # scorecard meta (the first-fire finding's meta requirement).
    if holdout.total > 0:
        raise TournamentHoldoutViolation(
            symbol=symbol.upper(),
            timeframe=timeframe,
            start_date=start_date,
            end_date=end_date,
            counts=holdout.counts,
        )
    df.attrs["holdout_exclusion"] = "enforced"
    df.attrs["holdout_registry"] = holdout.registry_description

    df["time_utc"] = df["timestamp_utc"].apply(
        lambda ts: datetime.fromtimestamp(int(ts), tz=timezone.utc)
    )
    df["date_utc"] = df["time_utc"].dt.date
    return df, len(df)


def _venue_spread_pips(symbol: str) -> float:
    """Return the symbol's spread from the Liora venue spread table.

    Card 74760935: the current writer bars schema has no ``spread_pips``
    column, so the reader maps absent per-bar spreads onto the venue
    ground-rule table the factory cost path already uses
    (:func:`forex_bot.factory.spread_costs.default_spread_costs`).  An
    unknown symbol raises: a silent 0.0 spread would smuggle in an
    invented cost assumption, which the Liora single-source-of-truth
    contract forbids.
    """
    table = _liora_spread_costs().default_spread_costs()
    try:
        return float(table.get(symbol).spread_pips)
    except KeyError as exc:
        raise KeyError(
            f"no venue spread-table entry for symbol '{symbol}': the bars "
            f"table has no spread_pips column (current writer schema) and "
            f"the Liora table covers {sorted(table.symbols)} — refusing to "
            f"invent a spread value"
        ) from exc


# ── Strategy import helper ───────────────────────────────────────────────────


# ── Bar loading ──────────────────────────────────────────────────────────────


# ── Trade simulator (deterministic, bar-by-bar) ──────────────────────────────


@dataclass
class _OpenTrade:
    """Internal state for an open position in the simulator."""

    entry_bar_index: int
    entry_price: float
    sl_price: float
    tp_price: float
    direction: int  # +1 long, -1 short
    r_fraction: float  # fraction of equity at risk (e.g. 0.005 = 0.5%)
    rr_target: float  # reward:risk ratio at TP1


def _cost_fraction_for_trade(
    *,
    entry_price: float,
    sl_price: float,
    cost_model: "CostModel",
    r_fraction: float,
    equity: float,
) -> float | None:
    """Compute per-trade cost as a fraction of equity (FTMO sizing).

    Card 05fa0065 precondition: cost-free scoring produces false positives.
    The cost is per-round-turn (entry + exit): the ``CostModel`` captures
    spread + slippage (entry + exit) + commission in dollar terms; this
    helper converts that to an equity fraction so it can be subtracted from
    ``pnl_fraction`` directly.

    qty_lots = (r_fraction × equity) / (sl_distance_pips × pip_value_per_lot)

    cost_per_trade = (spread_pips + 2×slippage_pips) × qty_lots × pip_value_per_lot
                   + commission_per_lot × qty_lots

    cost_fraction = cost_per_trade / equity

    Equity is taken at entry time (v1 approximation — the trade's r_fraction
    * equity is the risk budget, so cost as a fraction of starting equity is
    a tight approximation for the per-trade impact).  When ``sl_distance``
    is zero (degenerate signal), cost_fraction falls back to the worst-case
    ``spread_pips × pip_value_per_lot × qty + commission × qty`` evaluated
    at the trade's symbol-typical 10-pip SL distance to avoid division
    blow-up; this is a defensive fallback, not a primary path (signal
    validation rejects zero-SL upstream).  That fallback still produces a
    real non-zero cost, so the trade stays verdict-eligible.

    Card c0f284b8: this function returns ``None`` — NOT ``0.0`` — when the
    trade cannot be sized.  Returning ``0.0`` used to produce a *silently*
    cost-free trade: the row scored as if the round turn were free, which is
    precisely the false-positive class card 05fa0065 was raised to kill.
    ``None`` means "cost not modeled", and the caller flags the trade
    ``cost_modeled=False`` so the row can be excluded from verdict-grade
    ranking instead of quietly ranking as a winner.
    """
    sl_distance_price = abs(entry_price - sl_price)
    sl_distance_pips = sl_distance_price / cost_model.pip_size if cost_model.pip_size > 0 else 0.0
    if sl_distance_pips <= 0:
        # Defensive: treat as 10 pips so cost stays in a sane range.
        sl_distance_pips = 10.0
    pip_value = cost_model.pip_value_per_lot
    if getattr(cost_model, "rate_dependent", False):
        # Card 61f956c5: rate-dependent models (USDJPY) re-derive the pip
        # value from the PREVAILING rate — for a JPY-quoted pair the trade's
        # entry price IS the rate (JPY per USD).  Fail-closed: a non-positive
        # entry price leaves the trade unsized (None ⇒ cost_modeled=False),
        # never priced with a stale calibration default.
        if entry_price <= 0:
            return None
        pip_value = usdjpy_pip_value_per_lot(entry_price)
    if pip_value <= 0:
        # Can't size the trade — the cost is unknown, not zero.
        return None

    if equity <= 0:
        # No equity to express a fraction of; cost is unknown, not zero.
        return None

    # FTMO sizing: qty lots implied by risk budget.
    qty_lots = (r_fraction * equity) / (sl_distance_pips * pip_value)
    if qty_lots <= 0:
        # Risk budget is zero/non-positive — nothing can be sized.
        return None

    spread_cost = cost_model.spread_pips * qty_lots * pip_value
    slippage_cost = 2.0 * cost_model.slippage_pips * qty_lots * pip_value
    commission_cost = cost_model.commission_per_lot * qty_lots
    cost_per_trade = spread_cost + slippage_cost + commission_cost
    return cost_per_trade / equity


def _simulate_trades(
    df: DataFrame,
    signals: list[tuple[int, float, float, float]],  # (bar_idx, sl, tp1, dir)
    *,
    starting_equity: float = 1.0,
    risk_per_trade: float = 0.005,
    rr_target: float = 1.5,
    max_bars_held: int = 100,
    cost_model: "CostModel | None" = None,
) -> list[dict]:
    """Walk open trades against subsequent bars; emit closed-trade events.

    ``signals`` is a per-strategy tuple of ``(bar_idx, entry_price, sl, tp1, dir)``
    recorded when ``StrategySignal.direction`` was non-None.  When both SL
    and TP would be hit on the same bar, SL wins (worst-case; standard
    conservative venue convention for prop-firm backtests).

    Each closed trade emits a dict with keys ``pnl_fraction``, ``bars_held``,
    ``exit_reason``.  ``pnl_fraction`` is the fraction of equity at entry
    that the trade realized (positive = win, negative = loss).

    Card c0f284b8: every emitted trade also carries ``cost_modeled`` (bool).
    It is ``False`` when no ``cost_model`` was supplied, or when
    :func:`_cost_fraction_for_trade` could not size the trade.  Such trades
    keep ``cost_fraction == 0.0`` for backward compatibility, but the flag is
    what marks them as NOT cost-modeled so callers can exclude them from
    verdict-grade ranking.

    The function NEVER mutates ``df``.  Date partitioning for FTMO daily-DD
    bookkeeping lives in :func:`scorecard.build_scorecard_row`.
    """
    trades: list[dict] = []
    pending: list[_OpenTrade] = []

    def _close_at(trade: _OpenTrade, exit_price: float, reason: str, held: int) -> None:
        delta = (exit_price - trade.entry_price) * trade.direction
        # Convert price delta to "R-units": SL distance defines 1R.
        sl_distance = abs(trade.entry_price - trade.sl_price)
        r_units = delta / sl_distance if sl_distance > 0 else 0.0
        # Trade P&L as a fraction of equity at entry: r_units * r_fraction (1R = +0.5%).
        pnl_fraction = r_units * trade.r_fraction
        # Card c0f284b8: ``_cost_fraction_for_trade`` returns None when the
        # trade cannot be sized.  A None cost is NOT a zero cost — it is an
        # UNMODELED cost, recorded as ``cost_modeled=False`` so the row is
        # excluded from verdict-grade ranking rather than silently scoring
        # as a free round turn.  ``cost_fraction`` stays a float for
        # backward compatibility with existing consumers.
        cost_fraction: float | None = None
        cost_modeled = False
        if cost_model is not None:
            cost_fraction = _cost_fraction_for_trade(
                entry_price=trade.entry_price,
                sl_price=trade.sl_price,
                cost_model=cost_model,
                r_fraction=trade.r_fraction,
                equity=starting_equity,
            )
            cost_modeled = cost_fraction is not None
        # Cost applies to BOTH wins and losses equally (round-turn cost).
        pnl_fraction_net = pnl_fraction - (cost_fraction or 0.0)
        trades.append(
            {
                "pnl_fraction": pnl_fraction_net,
                "pnl_fraction_gross": pnl_fraction,
                "cost_fraction": cost_fraction or 0.0,
                "cost_modeled": cost_modeled,
                "bars_held": held,
                "exit_reason": reason,
                "entry_bar": trade.entry_bar_index,
            }
        )

    for i in range(len(df)):
        opens = df["open"].iloc[i]
        highs = df["high"].iloc[i]
        lows = df["low"].iloc[i]

        # 1. Close any pending trades where SL/TP would have been hit
        next_pending: list[_OpenTrade] = []
        for trade in pending:
            held = i - trade.entry_bar_index
            if held >= max_bars_held:
                _close_at(trade, opens, "max_hold", held)
                continue
            if trade.direction == 1:
                # Long: SL if low <= sl, TP if high >= tp
                if lows <= trade.sl_price and highs >= trade.tp_price:
                    _close_at(trade, trade.sl_price, "sl_first", held)  # worst-case
                elif lows <= trade.sl_price:
                    _close_at(trade, trade.sl_price, "sl", held)
                elif highs >= trade.tp_price:
                    _close_at(trade, trade.tp_price, "tp", held)
                else:
                    next_pending.append(trade)
            else:
                # Short: SL if high >= sl, TP if low <= tp
                if highs >= trade.sl_price and lows <= trade.tp_price:
                    _close_at(trade, trade.sl_price, "sl_first", held)  # worst-case
                elif highs >= trade.sl_price:
                    _close_at(trade, trade.sl_price, "sl", held)
                elif lows <= trade.tp_price:
                    _close_at(trade, trade.tp_price, "tp", held)
                else:
                    next_pending.append(trade)
        pending = next_pending

        # 2. Open any new trades whose signal was generated on bar i
        # (signal bar i means entry at bar i's close = next bar's open convention;
        # for the skeleton, we open at the SAME bar's close to keep the simulation
        # simple and the equity-curve entry semantics unambiguous).
        for sig_idx, sl_price, tp_price, direction in signals:
            if sig_idx != i:
                continue
            entry_price = float(df["close"].iloc[i])
            pending.append(
                _OpenTrade(
                    entry_bar_index=i,
                    entry_price=entry_price,
                    sl_price=float(sl_price),
                    tp_price=float(tp_price),
                    direction=int(direction),
                    r_fraction=risk_per_trade,
                    rr_target=rr_target,
                )
            )

    # Close any trades still open at the end (force-close at last close).
    last_close = float(df["close"].iloc[-1])
    for trade in pending:
        held = (len(df) - 1) - trade.entry_bar_index
        _close_at(trade, last_close, "eod", held)

    return trades


def _extract_signals_from_strategy(
    strategy_id: str,
    df: DataFrame,
    *,
    symbol: str | None = None,
    param_overrides: dict[str, float | int] | None = None,
) -> list[tuple[int, float, float, float]]:
    """Walk bars, run the strategy in dry-run mode, capture signals.

    Returns a flat list of tuples: ``(entry_bar_index, stop_loss, take_profit_1,
    direction)``.  ``direction`` is +1 for LONG, -1 for SHORT.

    ``param_overrides`` (card 6050b7f4 m2) forwards per-candidate strategy
    params into :func:`_build_strategy_instance`; ``None`` keeps the
    default-config construction byte-identical.

    No trades are placed; this is purely a signal-extraction pass.  The
    actual trade simulation runs separatey so the caller can compare
    signal frequency to trade outcome.

    Card b1bb93e8 — the dominant O(N²) hot path was the harness-side
    list-copy of ``bars_window`` when constructing ``MarketState``;
    each bar's ``MarketState(bars=list(bars_window))`` was O(N), so
    across N bars the harness did N²/2 list copies.  Verified by
    grep across ``src/forex_bot/strategies/*.py``: zero strategies
    mutate ``state.bars`` (no append/extend/insert/remove/pop/clear/
    __setitem__); passing the live ``bars_window`` reference is
    therefore safe and turns the harness from O(N²) to O(N) without
    any strategy-source change.

    The strategies' own indicator walks (ATR / RSI / ADX / EMA in
    each strategy's evaluate()) were already O(period) per call; the
    list-copy in MarketState was the dominant O(N²) component, not
    the indicators.  See ``tests/tournament/test_indicator_cache.py``
    for the indicator-cache module preserved as a future-useful
    additive library (NOT loaded by the harness in this iteration
    because the list-copy fix alone was sufficient and the cache
    introduced equivalence-drift risk across heterogeneous
    implementations).

    Card 1a08aed2 (F3, Stage B precondition): the REMAINING O(N²) is
    the per-strategy indicator re-walk for the F3-flagged hot
    functions.  ``tournament.strategy_indicator_cache`` installs
    ALGORITHM-MATCHED incremental caches (rsi_threshold two-slot
    Wilder RSI; dual_tf sliding-window mean-of-DX + Wilder-on-deltas;
    factory-template Wilder adx/rsi) right after strategy
    construction, advances them once per appended bar, and restores
    the original module attributes when the loop exits.  Strategy
    sources stay byte-identical; any unrecognised call shape falls
    back to the original implementation inside the wrapper, so the
    cache can cost performance but never correctness.  Equivalence is
    pinned by ``tests/tournament/test_f3_indicator_cache.py``.
    """
    from backtest.types import determine_session
    from core.types import Bar, MarketState, TradeDirection

    strategy = _build_strategy_instance(
        strategy_id, symbol=symbol, param_overrides=param_overrides
    )
    # Card 9e9aaf30 (adapter fix): only ISignalStrategy-style strategies
    # expose ``initialize``/``shutdown``. Non-ISignalStrategy strategies
    # (donchian_atr_trend_v1, killzone_momentum, london_breakout_retest,
    # momentum_m15, session_range_mean_reversion, volatility_regime_breakout,
    # volatility_squeeze, and the momentum trio) take all their config in
    # ``__init__`` and have no onboarding lifecycle.  Guarding with
    # ``hasattr`` keeps the harness's adapter uniform without forcing a
    # shape into the strategy sources.
    if hasattr(strategy, "initialize") and callable(strategy.initialize):
        strategy.initialize({})

    # Card 1a08aed2 (F3): install per-algorithm incremental indicator
    # caches BEFORE the bar loop.  Install never raises for unknown
    # modules (returns a no-op); a failure here degrades to the uncached
    # path, never to wrong signals.
    cache = None
    cache_restorer = None
    try:
        cache, cache_restorer, _cache_summary = install_strategy_indicator_cache(
            strategy, strategy_id
        )
    except Exception:  # pragma: no cover — defensive: cache is an optimisation
        logger.warning(
            "[tournament.harness] indicator-cache install failed for %s; "
            "continuing uncached",
            strategy_id,
            exc_info=True,
        )
        cache = None
        cache_restorer = None

    bars_window: list[Bar] = []
    signals: list[tuple[int, float, float, float]] = []
    it_open = df["open"].tolist()
    it_close = df["close"].tolist()
    it_high = df["high"].tolist()
    it_low = df["low"].tolist()
    it_time = df["time_utc"].tolist()
    it_spread = df["spread_pips"].fillna(0.0).tolist()

    bars_processed = 0
    # Card 4ce3261c: wall-clock floor for the previous progress line of
    # THIS strategy.  Only consulted in fork workers (see the emission
    # branch below); sequential runs keep the historical 1000-bar cadence
    # ungated and byte-identical.
    last_progress_emit: float | None = None
    try:
        for i in range(len(df)):
            bar = Bar(
                time=it_time[i],
                open=float(it_open[i]),
                high=float(it_high[i]),
                low=float(it_low[i]),
                close=float(it_close[i]),
                volume=0.0,
                period=None,  # type: ignore[arg-type]
                spread_pips=float(it_spread[i]),
            )
            bars_window.append(bar)
            if cache is not None:
                cache.advance_bar(bar)
            # Card b1bb93e8: skip the O(N) list-copy of `bars_window`
            # when constructing ``MarketState``.  The strategies
            # read but never mutate ``state.bars`` (verified by
            # grep across ``src/forex_bot/strategies/*.py``: zero
            # append/extend/insert/remove/pop/clear/__setitem__
            # operations on ``state.bars``); passing the live list
            # is therefore safe and turns the harness from O(N²)
            # (cumulative list-copy across N bars) to O(N).  This
            # is the dominant O(N²) bottleneck — the indicator walks
            # in the strategies are already O(period) per call.
            if len(bars_window) < 30:
                continue  # warm-up

            # Card 73cd78cd: derive session from the current bar's timestamp
            # using the live-engine session mapping (backtest.types.determine_session
            # mirrors engine.base.determine_session hour buckets) so session-gated
            # strategies (killzone/confluence families) can bind in backtests.
            state = MarketState(
                bars=bars_window,
                current_session=determine_session(bars_window[-1].time),
            )
            signal = strategy.evaluate(state)
            if signal is not None and signal.direction in (
                TradeDirection.LONG,
                TradeDirection.SHORT,
            ):
                direction = 1 if signal.direction == TradeDirection.LONG else -1
                signals.append(
                    (i, signal.stop_loss, signal.take_profit_1, direction)
                )

            # Progress logging — every 1000 bars (card c4b86732 AC4)
            # Observed at the inner-loop granularity so long runs are
            # observable (2026-09-14 GBPUSD run was 2h13m silent without
            # this line).  Logged at INFO so default verbosity shows it.
            bars_processed = i + 1
            if bars_processed % 1000 == 0:
                if _PARALLEL_WORKER_TAG:
                    # Card 4ce3261c scope item 4: in a fork worker the
                    # line is tagged with the worker (pid) AND the
                    # strategy, and the 1000-bar cadence is additionally
                    # wall-clock rate limited so an outside-trading-hours
                    # batch run over a long window cannot spam the log
                    # with per-worker chatter.  Sequential runs take the
                    # else branch below — the exact historical format,
                    # cadence, and emission rate, unchanged.
                    now = time.monotonic()
                    if (
                        last_progress_emit is None
                        or now - last_progress_emit
                        >= _PROGRESS_MIN_INTERVAL_SECONDS
                    ):
                        logger.info(
                            "[tournament.harness] progress worker=%s strategy=%s "
                            "bars_processed=%d signals_so_far=%d",
                            _PARALLEL_WORKER_TAG,
                            strategy_id,
                            bars_processed,
                            len(signals),
                        )
                        last_progress_emit = now
                else:
                    logger.info(
                        "[tournament.harness] progress strategy=%s bars_processed=%d signals_so_far=%d",
                        strategy_id,
                        bars_processed,
                        len(signals),
                    )
    finally:
        if cache_restorer is not None:
            cache_restorer.__exit__(None, None, None)
        if hasattr(strategy, "shutdown") and callable(strategy.shutdown):
            strategy.shutdown()

    return signals


# ── Tournament harness ──────────────────────────────────────────────────────


@dataclass
class CostModel:
    """FTMO-realistic per-round-turn cost model for one symbol.

    Per ``scripts/lbo_cost_stress.py`` and the card 05fa0065 spec:

      cost_per_trade_USD =
          (spread_pips + 2 × slippage_pips) × qty_lots × pip_value_per_lot
        + commission_per_lot × qty_lots

    Where ``qty_lots`` is derived from the FTMO risk budget::

        qty_lots = (r_fraction × equity) / (sl_distance_pips × pip_value_per_lot)

    and ``sl_distance_pips = abs(entry_price - sl_price) / pip_size``.

    All fields are required.  ``pip_size`` is the smallest price increment
    the venue calls a "pip" for this symbol (XAUUSD: 0.10, GBPUSD: 0.0001,
    USDJPY: 0.01, etc.).  ``pip_value_per_lot`` is the dollar value of one
    pip on a 1-lot position (XAUUSD/GBPUSD both = $10 at standard lot).

    The model is per-round-turn: cost is applied once per closed trade,
    regardless of partial exits (partial-exit cost attribution is a v2
    concern; v1 charges cost to the closing event).
    """

    spread_pips: float
    commission_per_lot: float
    slippage_pips: float
    pip_value_per_lot: float
    pip_size: float
    # Card 61f956c5: USDJPY's pip value is rate-dependent.  When True, the
    # harness derives the pip value from the trade's entry price (the
    # prevailing quote rate) instead of the static ``pip_value_per_lot``
    # calibration snapshot.  Default False keeps every pre-existing row
    # byte-identical (dataclass-equality pins in
    # tests/tournament/test_cost_models.py depend on it).
    rate_dependent: bool = False


# Card 05fa0065 acceptance: "FTMO-realistic costs as a PRECONDITION" —
# cost-free scoring produces false positives (council finding 2026-09-15).
# Per ``scripts/lbo_cost_stress.py`` conventions, the cost model is per-round-
# turn (entry + exit): spread + 2×slippage (entry/exit) + commission.
#
# Card c0f284b8 (Sprint E gate 2) — SINGLE SOURCE OF TRUTH
# -------------------------------------------------------
# Spread / commission / slippage used to be hardcoded here AND in
# ``forex_bot.factory.spread_costs`` (``default_spread_costs``), and the two
# disagreed: this table said XAUUSD 2.5 pips / GBPUSD 2.0 pips while the Liora
# ground-rule table said XAUUSD 3.0 pips / GBPUSD 1.5 pips.  Two copies of a
# cost constant means a matrix verdict can silently run on the wrong number.
#
# The Liora table (``forex_bot.factory.spread_costs``) is now the ONLY place
# these numbers are defined — its own module docstring already claims to be
# "the single source of truth for those defaults".  This module reads it and
# adds only the venue facts the Liora table does not carry (pip_size,
# pip_value_per_lot), which are sizing facts rather than cost assumptions.
#
# The load is defensive only about *how* the module is reached, never about
# *what* it contains: both branches below execute the same
# ``spread_costs.py`` file, so there is still exactly one constant.
#   1. Preferred: normal package import.
#   2. Fallback: direct file load.  Needed because ``forex_bot.factory.__init__``
#      eagerly imports ``bridge`` → ``from backtest.strategies... import ...``,
#      which is broken on this import root (no top-level ``backtest`` module),
#      so ``import forex_bot.factory.spread_costs`` currently raises
#      ModuleNotFoundError.  That is a separate pre-existing defect; the
#      tournament harness must not inherit it.
# If neither path works this raises — never silently falls back to a local
# hardcoded spread, which is the exact defect this card closes.
_LIORA_MODULE_NAME = "ayumi_liora_spread_costs"

# Process-wide cache. Rin iter-1 MEDIUM-3: the loader re-executed the file on
# every call, so two calls produced non-identical module objects with distinct
# SpreadCostTable classes. Once the factory import is repaired this resolves to
# the canonical forex_bot.factory.spread_costs module; the cache guarantees a
# single copy per process either way.
_LIORA_MODULE: object | None = None


def _liora_spread_costs():
    """Return the ``spread_costs`` module (the Liora ground-rule table).

    See the block comment above for why the direct-file fallback exists.
    Raises :exc:`ImportError` if neither route can load the single source of
    truth; it never substitutes a locally hardcoded spread.  The result is
    cached, so repeated calls return the identical module object.
    """
    global _LIORA_MODULE
    if _LIORA_MODULE is not None:
        return _LIORA_MODULE

    try:
        from forex_bot.factory import spread_costs  # noqa: PLC0415

        _LIORA_MODULE = spread_costs
        return _LIORA_MODULE
    except ImportError:
        pass

    path = Path(__file__).resolve().parents[1] / "forex_bot" / "factory" / "spread_costs.py"
    if not path.is_file():
        raise ImportError(
            "Liora spread-cost source of truth unreachable: neither "
            "'forex_bot.factory.spread_costs' nor "
            f"{path} could be loaded. Refusing to fall back to a hardcoded "
            "spread constant (card c0f284b8)."
        )
    spec = importlib.util.spec_from_file_location(_LIORA_MODULE_NAME, path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"could not build import spec for {path}")
    module = importlib.util.module_from_spec(spec)
    # Register before exec: the module uses ``from __future__ import
    # annotations`` + dataclasses, which resolve annotations through
    # sys.modules during class creation.
    sys.modules[_LIORA_MODULE_NAME] = module
    spec.loader.exec_module(module)
    _LIORA_MODULE = module
    return module


# pip_size / pip_value_per_lot are venue sizing facts, not Liora cost
# assumptions, so they stay local to the harness.
_VENUE_PIP_FACTS: dict[str, tuple[float, float]] = {
    # symbol: (pip_value_per_lot, pip_size)
    "XAUUSD": (10.0, 0.10),  # 1 pip = $0.10 price move on a 100-oz lot
    "GBPUSD": (10.0, 0.0001),  # 1 pip = $0.0001 on a 100K-base lot
    # Card 4681d023 (audit D-1): EURUSD was missing here despite the Liora
    # table defining its 1.5-pip spread, so ``cost_model_for("EURUSD")``
    # returned None and EURUSD cells ran GROSS with ``cost_modeled=False``.
    "EURUSD": (10.0, 0.0001),  # 1 pip = $0.0001 on a 100K-base lot
    # Card 61f956c5: USDJPY has NO row here — its pip value is NOT a static
    # venue fact (1000 JPY per pip-per-lot, USD value moves with the rate).
    # The former "deliberate None gate" left USDJPY runs GROSS while the
    # ledger claimed costed (F-mvf20-001).  It is now priced by the
    # CALIBRATED rate-dependent row built from ``_USDJPY_CALIBRATION`` /
    # ``usdjpy_pip_value_per_lot`` below and appended to
    # ``FTMO_COST_DEFAULTS`` — see tests/tournament/test_cost_models.py for
    # the gate-status pins.
}

# ── USDJPY rate-dependent pip value (card 61f956c5) ─────────────────────────
# F-mvf20-001 root cause: USDJPY's pip value is NOT a venue constant.  One
# pip = 0.01 JPY of price move on a 100,000-USD standard lot, i.e. exactly
# 1000 JPY per pip-per-lot; its USD value is 1000 / (prevailing USDJPY rate)
# and moves with the rate (6.49 USD at 154.00, 6.28 at 159.29 — matching the
# ``~6.5 at 154.00`` note in forex_bot/risk/sl_position_sizer.py).  Pricing
# it with any fixed number would silently re-price every trade whenever the
# rate regime moves, so the former deliberate None gate (cost_modeled=False,
# GROSS rows reported as costed) is replaced by a CALIBRATED rate-dependent
# model:
#
#   * ``usdjpy_pip_value_per_lot(rate)`` derives pip value FROM the rate
#     (fail-closed: a non-positive rate is rejected, never mapped to a
#     value).
#   * ``_USDJPY_CALIBRATION`` pins the calibration snapshot used for the
#     static table default, derived from the in-repo git-tracked H1 series
#     (md5-pinned) — never an invented constant.  The full-sample median
#     (110.29) spans the 2020-2022 low-rate era and is regime-stale; the
#     trailing 2000-bar H1 window (2026-03-02 → 2026-09-15) is the
#     prevailing-rate proxy.
USDJPY_PIP_VALUE_JPY_PER_LOT = 1000.0
"""JPY value of one pip on one standard lot (0.01 JPY × 100,000 USD)."""

_USDJPY_CALIBRATION: dict = {
    "card": "61f956c5-7423-4927-821c-23246156cad7",
    "derived_utc": "2026-11-20T21:40:00Z",
    "source": "data/exports/market_bars_deep/USDJPY_H1_full.csv",
    "source_md5": "af90df490e9f809fab2ecc4e3f913054",
    "method": "median of trailing 2000 H1 bar closes (prevailing-rate proxy)",
    "window_utc": ["2026-03-02 08:00:00", "2026-09-15 23:00:00"],
    "n_bars": 2000,
    "rate": 159.291,
    "pip_value_per_lot": 6.277818583598571,  # = 1000.0 / 159.291
}


def usdjpy_pip_value_per_lot(rate: float) -> float:
    """USD value of one pip on one standard USDJPY lot at ``rate``.

    Rate-dependent by construction (card 61f956c5): 1000 JPY per pip-per-lot
    converted at the prevailing USDJPY rate.  Fail-closed: a non-positive
    rate raises — an unknown rate must never map to a pip value.
    """
    if rate <= 0:
        raise ValueError(
            f"USDJPY pip value needs a positive prevailing rate, got {rate!r}"
        )
    return USDJPY_PIP_VALUE_JPY_PER_LOT / rate


_LIORA = _liora_spread_costs()

FTMO_COST_DEFAULTS: dict[str, CostModel] = {
    symbol: CostModel(
        spread_pips=_LIORA.default_spread_costs().get(symbol).spread_pips,
        commission_per_lot=_LIORA.COMMISSION_PER_LOT_USD,
        slippage_pips=_LIORA.PIP_SLIPPAGE,
        pip_value_per_lot=_VENUE_PIP_FACTS[symbol][0],
        pip_size=_VENUE_PIP_FACTS[symbol][1],
    )
    for symbol in _VENUE_PIP_FACTS
}

# Card 61f956c5 (F-mvf20-001 fix): USDJPY joins the cost table with a
# CALIBRATED, rate-dependent pip value.  Spread (1.2 pips), commission and
# slippage still come from the Liora ground-rule table — never a local
# literal (card c0f284b8).  ``pip_value_per_lot`` is the calibration
# snapshot (the static default for consumers without per-trade rate
# context); ``rate_dependent=True`` makes ``_cost_fraction_for_trade``
# re-derive the pip value from each trade's entry price, the prevailing
# quote rate.  This replaces the former deliberate None gate that left
# USDJPY rows GROSS while the ledger claimed costed.
FTMO_COST_DEFAULTS["USDJPY"] = CostModel(
    spread_pips=_LIORA.default_spread_costs().get("USDJPY").spread_pips,
    commission_per_lot=_LIORA.COMMISSION_PER_LOT_USD,
    slippage_pips=_LIORA.PIP_SLIPPAGE,
    pip_value_per_lot=usdjpy_pip_value_per_lot(_USDJPY_CALIBRATION["rate"]),
    pip_size=0.01,
    rate_dependent=True,
)


def cost_model_for(symbol: str) -> CostModel | None:
    """Return the canonical FTMO cost model for ``symbol``, or ``None``.

    Spread/commission/slippage come from the Liora ground-rule table
    (:func:`forex_bot.factory.spread_costs.default_spread_costs`), never a
    local literal (card c0f284b8).

    Symbols without a known cost model return ``None``; this mirrors the LBO
    cost-stress study.  A ``None`` model means the run is UNMODELED, not
    free: the harness marks those rows ``cost_modeled=False`` (card c0f284b8)
    so they cannot be mistaken for cost-free winners.

    Card 61f956c5: USDJPY is priced again.  Its pip value is rate-dependent,
    so the static venue table could not carry it — the calibrated model
    (``_USDJPY_CALIBRATION`` from the in-repo tracked H1 series) replaces
    the former deliberate None gate that produced exactly the F-mvf20-001
    GROSS-as-costed defect class.  Genuinely unknown symbols still return
    ``None``.
    """
    return FTMO_COST_DEFAULTS.get(symbol.upper())


def row_is_cost_modeled(row) -> bool:
    """Fail-closed check: is this row's cost actually modeled?

    Card c0f284b8 AC2.  Rin iter-1 MEDIUM-4: the previous
    ``getattr(row, "cost_modeled", True)`` silently PASSED dict rows that had
    no flag at all, and ``front_door.load_scorecard()`` returns ``list[dict]``
    -- so every dict row would have passed the gate by default.

    The rule is therefore: absent flag means NOT modeled.  A row only counts
    as verdict-grade when it positively proves its costs were modeled.  Handles
    both :class:`tournament.scorecard.ScorecardRow` and the plain dicts that
    come back from JSON loading.
    """
    if isinstance(row, dict):
        return bool(row.get("cost_modeled", False))
    return bool(getattr(row, "cost_modeled", False))


def verdict_grade_rows(rows):
    """Return only the rows whose costs were actually modeled.

    Card c0f284b8 AC2: a row that could not be costed must never enter a
    verdict-grade ranking.  This is the single place that answers "is this row
    eligible to be ranked?", so the tournament matrix (card 37078a83) and any
    later verdict consumer share one definition instead of re-deriving it.
    """
    return [row for row in rows if row_is_cost_modeled(row)]


# ── Parallel strategy evaluation (card 4ce3261c) ────────────────────────────

#: GATEWAY CAP ONLY (card 4ce3261c scope item 1): the default worker count
#: is ``min(#strategies, GATEWAY_WORKER_CAP)``.  No node assumption exists
#: anywhere in this module — nothing reads machine resources, node env
#: vars, or cpu counts.  The constant is the single gateway-box sizing
#: fact (ava-worker-local offline; acceptance scoped to gateway caps per
#: the Kaito council Q1 split).  An operator-passed ``--workers N`` is
#: honored as given; this cap sizes only the DEFAULT.
GATEWAY_WORKER_CAP = 6


def resolve_default_worker_count(n_strategies: int) -> int:
    """Default parallel worker count: ``min(#strategies, GATEWAY_WORKER_CAP)``.

    A pure function of the roster size (card 4ce3261c scope item 1,
    GATEWAY CAPS ONLY): the default NEVER inspects the machine — no
    ``os.cpu_count()``, no node sizing, no env probe.  Same roster, same
    answer, on any host.
    """
    if n_strategies < 1:
        raise ValueError(
            f"worker sizing needs >= 1 strategy, got {n_strategies!r}"
        )
    return max(1, min(int(n_strategies), GATEWAY_WORKER_CAP))


#: Parent-side bars-once handoff for fork workers (card 4ce3261c scope
#: item 2): set in the PARENT immediately before the pool spawns — the
#: bars DataFrame (and the harness instance) are inherited by fork
#: children copy-on-write, READ-ONLY.  No worker ever re-opens DuckDB.
#: Cleared when the pool shuts down.  Never pickled.
_PARALLEL_EVAL_CONTEXT: dict | None = None

#: Progress-line worker tag: "" in sequential/in-process runs (the exact
#: historical log line), ``pidNNNN`` inside fork workers (card 4ce3261c
#: scope item 4: per-worker progress lines tagged by strategy).
_PARALLEL_WORKER_TAG: str = ""

#: Wall-clock floor between two progress lines of ONE strategy inside a
#: fork worker (card 4ce3261c scope item 4: rate-limit the per-worker
#: chatter so outside-trading-hours batch runs over long windows cannot
#: spam the log on top of the 1000-bar cadence).  Sequential lines keep
#: the historical cadence ungated.  Module constant so targeted tests can
#: pin both branches deterministically without sleeps.
_PROGRESS_MIN_INTERVAL_SECONDS: float = 30.0


def _parallel_evaluate_strategy_task(
    task: dict,
) -> tuple[str, dict, "ScorecardRow | None"]:
    """Fork-worker entry: evaluate ONE strategy against the inherited bars.

    Runs in a fork child (card 4ce3261c).  The bars DataFrame and the
    harness instance are the PARENT's in-memory objects inherited at fork
    time (read-only, copy-on-write) — no bar data is re-read from DuckDB,
    and the only data pickled into the worker is this tiny task dict; the
    only data crossing back is the ``(strategy_id, run_meta_entry, row)``
    result tuple.

    Sets the module-level worker tag so the per-strategy progress lines
    are tagged ``worker=pidNNNN`` and rate limited (scope item 4), and
    flushes the harness logger's handlers before returning so lines
    written in the child actually reach the parent's log destinations
    even when the pool tears workers down without running atexit.

    Per-strategy evaluation failures stay skip-and-continue (captured
    inside :meth:`TournamentHarness._evaluate_single_strategy`); anything
    escaping this function is an infrastructure failure and propagates
    LOUDLY (future.result() re-raises in the parent — never swallowed).
    """
    global _PARALLEL_WORKER_TAG
    ctx = _PARALLEL_EVAL_CONTEXT
    if ctx is None:
        raise RuntimeError(
            "parallel eval context missing in fork worker — bars-once "
            "handoff broken (card 4ce3261c)"
        )
    _PARALLEL_WORKER_TAG = f"pid{os.getpid()}"
    try:
        strategy_id = task["strategy_id"]
        entry, row = ctx["harness"]._evaluate_single_strategy(
            strategy_id, ctx["df"]
        )
        return strategy_id, entry, row
    finally:
        # Child-side flush: pool workers can be torn down without running
        # atexit, so buffered progress lines would be lost without this.
        for _handler in logging.getLogger("ayumi.tournament.harness").handlers:
            try:
                _handler.flush()
            except Exception:  # noqa: BLE001 — a broken handler must never fail the run
                pass


@dataclass
class TournamentHarness:
    """Register strategies + run them on a single window.

    Parameters
    ----------
    strategy_ids
        Ordered list of strategy ids (must all be keys of
        :data:`STRATEGY_CLASS_MAP`).
    db_path
        DuckDB bar source.  ``None`` triggers
        :func:`resolve_default_duckdb_path`.
    symbol, timeframe
        Bar window selector.
    start_date, end_date
        Optional ``YYYY-MM-DD`` bounds.
    starting_equity
        Normalized starting equity for the simulator (default 1.0;
        scorecard returns ``return_pct`` as a fraction of starting equity
        so the absolute value is irrelevant — present for future cap
        extension).
    """

    strategy_ids: list[str]
    db_path: Path | str | None = None
    symbol: str = "USDJPY"
    timeframe: str = "H1"
    start_date: str | None = None
    end_date: str | None = None
    starting_equity: float = 1.0
    cost_model: CostModel | None = None
    #: Card 6050b7f4 (m2): per-strategy param overrides for candidate runs
    #: (strategy_class → params).  Default {} = the historical default-config
    #: behavior, byte-identical.
    param_overrides_by_strategy: dict[str, dict[str, float | int]] = field(
        default_factory=dict
    )

    # populated by ``run()``
    source: str = field(default="", init=False)
    bars_loaded: int = field(default=0, init=False)
    bar_window_meta: dict = field(default_factory=dict, init=False)

    # ── Self-checks (cheap, run at construction) ─────────────────────────
    def __post_init__(self) -> None:
        if not self.strategy_ids:
            raise ValueError("strategy_ids must be non-empty (edge case 1)")
        unknown = [s for s in self.strategy_ids if s not in STRATEGY_CLASS_MAP]
        if unknown:
            raise KeyError(
                f"unknown strategy_ids: {unknown} (known: {sorted(STRATEGY_CLASS_MAP)})"
            )
        # Card 6050b7f4 (m2): override keys must be REGISTERED strategy ids.
        unknown_overrides = [
            s for s in self.param_overrides_by_strategy if s not in STRATEGY_CLASS_MAP
        ]
        if unknown_overrides:
            raise KeyError(
                f"param_overrides_by_strategy keys not in STRATEGY_CLASS_MAP: "
                f"{unknown_overrides} (known: {sorted(STRATEGY_CLASS_MAP)})"
            )
        # Preserve insertion order, dedupe
        seen: set[str] = set()
        deduped: list[str] = []
        for sid in self.strategy_ids:
            if sid not in seen:
                deduped.append(sid)
                seen.add(sid)
        self.strategy_ids = deduped

    # ── The run ──────────────────────────────────────────────────────────
    def run(self, workers: int | None = None) -> Scorecard:
        """Run all strategies on the window; return ranked scorecard rows.

        Raises ``TournamentEmptyWindow`` if the loaded bar window is empty.

        ``workers`` (card 4ce3261c): ``None``/``1`` keeps the historical
        sequential in-process path — every existing consumer is unchanged.
        ``>= 2`` evaluates the roster in a fork-inherited process pool:
        the bars are loaded ONCE here, before the workers spawn (scope
        item 2 — no per-worker DuckDB re-read), and the merged scorecard
        is BYTE-IDENTICAL to the sequential run (same row order, same
        run_meta incl. per-strategy skip reasons — scope item 3).
        """
        if shutil.which("git") is None:
            # Tournament-specific guard: data-source resolution depends on
            # ``git worktree list``, but ``load_bars_for_window`` accepts an
            # explicit path too.  Log the absence; do not hard-fail.
            logger.debug("git binary not on PATH — main-tree duckdb auto-resolve disabled")

        duckdb_path = (
            Path(self.db_path)
            if self.db_path is not None
            else resolve_default_duckdb_path()
        )
        self.source = str(duckdb_path)

        df, raw_count = load_bars_for_window(
            duckdb_path,
            symbol=self.symbol,
            timeframe=self.timeframe,
            start_date=self.start_date,
            end_date=self.end_date,
        )
        self.bars_loaded = len(df)
        self.bar_window_meta = {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "raw_duckdb_rows": raw_count,
            "bars_loaded": int(len(df)),
            "spread_pips_source": df.attrs.get(
                "spread_pips_source", "bars.spread_pips_column"
            ),
            # Card 6050b7f4 (m1): state the holdout-governance outcome of
            # the load in the scorecard meta — "enforced" with the registry
            # that backed the assert, or "unknown" on legacy callers that
            # handed the harness a pre-loaded df.
            "holdout_exclusion": df.attrs.get("holdout_exclusion", "unknown"),
            "holdout_registry": df.attrs.get("holdout_registry", "unknown"),
            "first_bar_utc": df["time_utc"].iloc[0].isoformat(),
            "last_bar_utc": df["time_utc"].iloc[-1].isoformat(),
        }

        # Card 4ce3261c: the bars DataFrame above is loaded ONCE and shared
        # read-only with fork workers (no per-worker DuckDB re-read), and
        # per-strategy evaluation runs the SAME extracted code path in both
        # modes, so the merged scorecard is byte-identical to sequential
        # (row order = strategy_ids order, run_meta incl. per-strategy
        # skip reasons).
        effective_workers = self._resolve_effective_workers(workers)
        if effective_workers > 1:
            per_strategy = self._evaluate_all_parallel(df, effective_workers)
        else:
            per_strategy = [
                (sid, *self._evaluate_single_strategy(sid, df))
                for sid in self.strategy_ids
            ]

        rows = []
        run_meta: dict[str, dict] = {}
        for strategy_id, entry, row in per_strategy:
            run_meta[strategy_id] = entry
            if row is not None:
                rows.append(row)

        if not rows:
            # Edge case 1/2: every strategy was skipped or produced 0
            # signals.  Emit an empty scorecard; the CLI / worker_runner
            # applies the loud-exit guard (this is the single source of
            # truth for the silent-empty failure mode — card 82d33f73).
            logger.warning(
                "no scorecard rows produced (all %d strategies skipped or 0-signals)",
                len(self.strategy_ids),
            )

        ranked = self._scorecard_with_rank_or_unranked(rows)
        # Attach run metadata as a side-channel (deprecated part of the row schema).
        ranked.meta = {**ranked.meta, "run_meta": run_meta, "harness_meta": self.bar_window_meta}
        return ranked

    def _resolve_effective_workers(self, workers: int | None) -> int:
        """Clamp the requested worker count to the roster; ``<=1`` → sequential.

        Card 4ce3261c: ``None``/``1`` (and any single-strategy roster)
        never spawn a pool — the exact historical path, unchanged for
        existing consumers.  An explicit ``N >= 2`` is honored as given,
        clamped to the roster size so no worker idles.  The GATEWAY CAP
        (``min(#strategies, 6)``) sizes only the CLI DEFAULT — see
        :func:`resolve_default_worker_count`.
        """
        if workers is None or workers < 2:
            return 1
        return min(int(workers), len(self.strategy_ids))

    def _evaluate_single_strategy(
        self, strategy_id: str, df: DataFrame
    ) -> tuple[dict, "ScorecardRow | None"]:
        """Evaluate ONE strategy against the pre-loaded bar frame.

        Card 4ce3261c: extracted verbatim from the former inline loop in
        :meth:`run` so the sequential path and the fork-worker path
        execute the SAME code — identical extraction call shape, skip
        entries, log lines, trade simulation, and row builder.  Returns
        ``(run_meta_entry, row_or_None)``; ``row`` is None exactly when
        the strategy was skipped (skip-and-continue semantics, AC3).
        """
        try:
            signals = _extract_signals_from_strategy(
                strategy_id,
                df,
                symbol=self.symbol,
                param_overrides=self.param_overrides_by_strategy.get(strategy_id)
                or None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "strategy %s raised %s during signal extraction — skipping: %s",
                strategy_id,
                exc.__class__.__name__,
                exc,
            )
            return (
                {
                    "signals": 0,
                    "trades": 0,
                    "skipped": True,
                    "reason": "signal_extraction_error",
                    "error": str(exc),
                },
                None,
            )

        # Per-cell fail-loud guard (card 82d33f73, council binding #1+#3).
        # A registered strategy that processes 0 bars OR emits 0
        # signals over the window must NOT silently die — the loop
        # must mark this strategy as `signals_skipped=True` with the
        # strategy/symbol/window context in `error`, then continue
        # to the next strategy.  This unifies the silent-empty path
        # (was: import-error swallowed by `except Exception`, 0 rows,
        # exit 0) with the fail-loud path (was: signal-empty raised
        # TournamentNoSignals, exit 1).  Both now produce 0 rows for
        # this strategy; the CLI checks `if not scorecard.rows`
        # AFTER the loop and exits non-zero if every strategy was
        # empty (single source of truth).
        #
        # Council binding #3 (Kaito/Sora 2026-10-04): tolerate
        # TournamentNoSignals per-cell as skip-and-continue, not
        # card-blocking.  The matrix driver already handles per-cell
        # failures (worker_runner exit_code=3/4); this change makes
        # the single-cell CLI consistent.
        bars_processed = len(df)
        if bars_processed == 0 or len(signals) == 0:
            reason = (
                "warmup_window_too_small"
                if bars_processed == 0
                else "no_signals"
            )
            logger.error(
                "fail-loud guard: strategy=%s symbol=%s window=%s..%s "
                "bars_processed=%d signals=%d — skip-and-continue (reason=%s)",
                strategy_id, self.symbol, self.start_date, self.end_date,
                bars_processed, len(signals), reason,
            )
            return (
                {
                    "signals": 0,
                    "trades": 0,
                    "skipped": True,
                    "reason": reason,
                    "bars_processed": bars_processed,
                    "error": (
                        f"strategy '{strategy_id}' produced 0 signals on "
                        f"{self.symbol}/{self.timeframe} window "
                        f"{self.start_date}..{self.end_date} "
                        f"(bars_processed={bars_processed}, signals=0)"
                    ),
                },
                None,
            )

        trades = _simulate_trades(
            df, signals, cost_model=self.cost_model,
            starting_equity=self.starting_equity,
        )
        row = build_scorecard_row(
            strategy_id=strategy_id,
            symbol=self.symbol,
            timeframe=self.timeframe,
            starting_equity=self.starting_equity,
            trades=trades,
            dates=[d.isoformat() for d in df["date_utc"].tolist()],
            trade_entry_bars=[t["entry_bar"] for t in trades],
            source=self.source,
        )
        return (
            {
                "signals": len(signals),
                "trades": len(trades),
                "skipped": False,
            },
            row,
        )

    def _evaluate_all_parallel(
        self, df: DataFrame, n_workers: int
    ) -> list[tuple[str, dict, "ScorecardRow | None"]]:
        """Evaluate the roster in a fork-inherited process pool.

        Card 4ce3261c scope item 2: the bars DataFrame is loaded ONCE in
        the parent (in :meth:`run`) and shared READ-ONLY with the workers
        via fork copy-on-write — no worker ever re-opens DuckDB (the
        Sprint-E multi-day-ETA killer).  Results are reassembled in
        ``self.strategy_ids`` order so the merged scorecard is
        byte-identical to the sequential path (scope item 3, AC2).

        Per-strategy evaluation failures stay skip-and-continue (they are
        captured inside :meth:`_evaluate_single_strategy`); any exception
        that escapes a worker — infrastructure failure, worker death, OOM
        kill — propagates LOUDLY from this method (AC3), never swallowed.

        On a runtime without the fork start method, falls back to the
        sequential path with a loud warning: scorecard bytes are
        unaffected, only wall-time (parity first; parallelism is
        best-effort outside fork platforms).
        """
        try:
            mp_ctx = multiprocessing.get_context("fork")
        except ValueError:
            logger.warning(
                "fork start method unavailable on this platform — falling "
                "back to sequential evaluation (scorecard output unchanged; "
                "card 4ce3261c)"
            )
            return [
                (sid, *self._evaluate_single_strategy(sid, df))
                for sid in self.strategy_ids
            ]

        global _PARALLEL_EVAL_CONTEXT
        _PARALLEL_EVAL_CONTEXT = {"harness": self, "df": df}
        try:
            with concurrent.futures.ProcessPoolExecutor(
                max_workers=n_workers, mp_context=mp_ctx
            ) as pool:
                futures = [
                    pool.submit(
                        _parallel_evaluate_strategy_task,
                        {"strategy_id": sid},
                    )
                    for sid in self.strategy_ids
                ]
                collected: dict[str, tuple[dict, "ScorecardRow | None"]] = {}
                for fut in futures:
                    sid, entry, row = fut.result()
                    collected[sid] = (entry, row)
        finally:
            _PARALLEL_EVAL_CONTEXT = None

        # Assemble in strategy_ids order — the sequential row order.  A
        # missing key here means a task vanished without raising, which
        # is itself an infra failure: KeyError propagates loudly.
        return [(sid, *collected[sid]) for sid in self.strategy_ids]

    @staticmethod
    def _scorecard_with_rank_or_unranked(rows):
        """Return the scorecard ranked if a per-trial series is available.

        Sprint C card cc90a6b6 (1b.3) deprecates
        :func:`tournament.scorecard.rank_scorecard_rows` — the raw-return
        sort is replaced by Benjamini-Hochberg FDR on per-trial return
        series (see :mod:`forex_bot.factory.risk_adjusted_ranking`).

        The standalone :class:`TournamentHarness` runs a single bar
        window and does not have Optuna trial repetitions, so it cannot
        build the ``[T, N]`` matrix the new ranker needs.  Two options
        were considered:

        * Call the deprecated ``rank_scorecard_rows`` anyway and let
          it raise — this breaks every harness-integration test on
          every run, which is the silent-use problem the deprecation is
          supposed to solve.
        * Skip ranking here; the scorecard still carries every row,
          and the rank field is left at the default ``0`` for downstream
          consumers that do have per-trial data to wire in.

        The harness picks option (2): it produces an unranked
        :class:`Scorecard` for the standalone path.  Factory-driven
        callers (:func:`tournament.front_door.run_front_door`,
        :class:`forex_bot.factory.validation_runner.ValidationRunner`)
        own the ranking step now and must call
        :func:`forex_bot.factory.risk_adjusted_ranking.rank_from_trial_return_store`
        directly.
        """
        from tournament.scorecard import Scorecard

        return Scorecard(rows=list(rows), meta={})

    def score_selection_set(
        self,
        store: object,
        *,
        rows_by_candidate_id: dict | None = None,
        alpha: float | None = None,
        n_trials_selection: int | None = None,
        bars_per_year: int | None = None,
        bar_period_minutes: int = 60,
        dsr_alpha: float | None = None,
    ):
        """Score a whole multi-cell selection set with BH-FDR + DSR.

        Card 82b40a95 (Sprint E gate 6).  This is the wiring that closes
        the gap :meth:`run` leaves open: :meth:`run` covers ONE bar window
        and therefore has no per-trial series, so it can only return an
        unranked scorecard (AC2 keeps that behaviour unchanged).  A real
        selection set spans many cells, which is what a
        :class:`forex_bot.factory.validation_runner.TrialReturnStore`
        holds — feeding one here yields the verdict-grade ordering.

        The ranking itself is **not** implemented here; it is delegated to
        :func:`forex_bot.factory.risk_adjusted_ranking.rank_selection_set_with_dsr`,
        which in turn reuses ``rank_from_trial_return_store``.  This
        method's whole job is to connect the tournament path to that
        factory pass and attach the harness metadata.

        Parameters
        ----------
        store
            A ``TrialReturnStore`` (duck-typed: ``keys()``, ``matrix()``,
            ``trial_count()``).
        rows_by_candidate_id
            Optional ``candidate_id -> ScorecardRow`` map so the verdict
            scores annotate the rows this harness already backtested.
        alpha
            BH-FDR level; ``None`` uses the factory default (0.05).
        n_trials_selection
            Override for the DSR deflation denominator.  ``None`` means
            "every trial in the store" — the correct default for a sweep
            that chose its winner by comparing across cells.  Clamped UP
            to the store's own trial count; it can only make deflation
            harsher.
        bars_per_year
            Explicit annualisation factor for the REPORTED Sharpe.  When
            given it wins over ``bar_period_minutes``.
        bar_period_minutes
            Bar period of THIS harness's bars (60 = H1, 240 = H4,
            1440 = D1).  Rin iter-2 Q3: the library accepted a bar
            period but this call site dropped it, so every real
            tournament still annualised at H1's 6048 — reporting H4
            Sharpe 4x and D1 24x too high.  Affects the reported Sharpe
            only; never the DSR p-value.
        dsr_alpha
            Significance level the DSR must clear for a discovery claim.
            ``None`` uses the factory default.

        Returns
        -------
        Scorecard
            Ranked, verdict-grade scorecard whose ``meta["ranking"]``
            records N, the cell count, and the ordering key.
        """
        from forex_bot.factory.risk_adjusted_ranking import (  # late-import: scipy
            DEFAULT_DSR_ALPHA,
            DEFAULT_FDR_ALPHA,
            rank_selection_set_with_dsr,
        )
        from tournament.scorecard import ranked_scorecard_from_selection_set

        effective_alpha = DEFAULT_FDR_ALPHA if alpha is None else float(alpha)
        effective_dsr_alpha = (
            DEFAULT_DSR_ALPHA if dsr_alpha is None else float(dsr_alpha)
        )
        ranking = rank_selection_set_with_dsr(
            store,
            alpha=effective_alpha,
            n_trials_selection=n_trials_selection,
            bars_per_year=bars_per_year,
            bar_period_minutes=bar_period_minutes,
            dsr_alpha=effective_dsr_alpha,
        )
        return ranked_scorecard_from_selection_set(
            ranking,
            rows_by_candidate_id=rows_by_candidate_id,
            meta={"harness_meta": self.bar_window_meta},
        )
