"""RSI2-1/RSI2-15 LIVE adaptation: per-trade emission from the live roster.

Card 3a4b6f1a (RSI v2 B1a) — the live-side twin of ``rsi_v2.emission``.
The replay side builds rows from simulated bars; THIS module shapes rows
from LIVE verdicts (broker fill, terminal close, orchestrator rejection)
into the SAME ``tft_trade_v1`` contract shape with ``verdict_source=live``,
so the v2 mining loop sees live data through one schema.

Medium: versioned live-run artifacts (spec RSI2-1/RSI2-15 — the card notes'
``tft_raw`` DuckDB staging sketch is NOT in the spec and is superseded by
the handoff manifest; the roster process never opens DuckDB).

Layout under the configured artifacts dir:
    <dir>/tft_trade_v1.jsonl   # append-only rows, ONE JSON line per verdict
                               # event, contract-validated before write
    <dir>/tft_trade_v1.jsonl.sha256
    <dir>/run.json             # CURRENT run manifest (identity of the run
                               # process that most recently initialised an
                               # emitter here) + sha256 sidecar

Exactly-once: rows are keyed ``<event>:<order/position key>``; the key set
is rebuilt from the rows file at every emitter construction, so a restart
that re-observes the same order cannot duplicate a row. Single-writer
(the roster process); readers verify the sidecar at read time per RSI2-15
ingestion and may observe an in-flight write between the rows-file rename
and the sidecar update (documented; ingestion is out-of-band, never
concurrent with the writer in-process).

LOUD-not-fatal: emission failure is logged at ERROR with a ``dropped_rows``
counter and NEVER raises into the trading path (fire-and-forget, mirroring
the v1 ``SignalStatsRecorder`` contract).

Row honesty (live vs replay fields — all ``REQUIRED_TRADE_FIELDS`` present):
  * live-verifiable: identity, symbol, side, entry/exit ts, prices,
    ``outcome_r`` (= realized pnl / order risk amount), ``exit_reason``
    (v1-book strings ``tp_hit``/``sl_hit``/``rejected``/``open``).
  * not measurable at emission: bar indices, bars_held, MFE/MAE → None
    (blocked, never approximated); RSI2-16 provenance for feature groups
    is attached downstream, so rows ship ``features={}``/``provenance={}``
    and validate via ``contract.validate_row(strict_features=False)`` —
    the replay TFT builder's strict pass remains the ingestion gate for
    feature-complete partitions.
  * costs: commission is not modeled live → ``cost_modeled=False``,
    ``cost_fraction=0.0``, ``outcome_r_gross == outcome_r`` (gross==net).

This module NEVER touches live services and never raises for caller
convenience: ``emit_*`` return False + count a drop instead.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from rsi_v2.artifacts import (
    write_atomic,
    write_checksum_sidecar,
    write_json_atomic,
)
from rsi_v2.contract import TFT_ROWS_NAME, TFT_SCHEMA, validate_row
from rsi_v2.per_trade_emission import (  # card eb8063b8: ONE memo-reason source
    CONFLUENCE_NULL_REASON,
)

logger = logging.getLogger("rsi_v2.live_emission")

#: Versioned manifest for a live emission run (RSI2-15 style: versioned
#: schema per artifact family).
LIVE_RUN_MANIFEST_SCHEMA = "rsi_v2_live_run_manifest_v1"

RUN_MANIFEST_NAME = "run.json"

#: Extra (non-contract) fields every live row carries. Kept in one tuple so
#: tests and future consumers can distinguish contract vs live-adapter keys.
LIVE_ROW_EXTRA_FIELDS = (
    "event", "row_key", "verdict_source",
    "run_id", "service", "code_commit", "run_start_utc", "emitted_at_utc",
    "order_id", "position_id",
)

#: Environment override for the code commit recorded in run identity
#: (deploy-time pinning; falls back to ``git rev-parse`` then ``unknown``).
CODE_COMMIT_ENV = "AYUMI_CODE_COMMIT"


# ---------------------------------------------------------------------------
# entry-side sizing + memo meta block (card eb8063b8 — ONE shared
# implementation; downstream cards d157eaa7 parts 1-2 import THIS, never
# re-implement).  Sizing facts the live wire does not carry stay ``None``
# with a machine-readable ``*_reason`` — NEVER a fabricated value (the
# per_trade_emission.py null-with-reason pattern).
# ---------------------------------------------------------------------------
SIZING_SOURCE_UNTRACKED = (
    "no tracked sizer/order context for this fill (late or unmapped fill)"
)
PIP_VALUE_UNTRACKED = "pip value per lot not tracked on the order context"
IMPLIED_RISK_UNTRACKED = (
    "implied risk needs sl distance x pip value x lots; components not "
    "all tracked on the fill context"
)


def sizing_meta_block(*, sizing_source: Any = None,
                      pip_value_per_lot_used: Any = None,
                      risk_amount_target: Any = None,
                      risk_amount_implied: Any = None) -> dict[str, Any]:
    """Sizing-fields block for entry rows (card eb8063b8 AC3).

    Every component degrades independently and HONESTLY: a missing value
    ships ``None`` plus a ``*_reason`` string, never a default.
    """
    return {
        "sizing_source": str(sizing_source) if sizing_source else None,
        "sizing_source_reason": None if sizing_source else SIZING_SOURCE_UNTRACKED,
        "pip_value_per_lot_used": pip_value_per_lot_used,
        "pip_value_per_lot_used_reason": (
            None if pip_value_per_lot_used is not None else PIP_VALUE_UNTRACKED
        ),
        "risk_amount_target": risk_amount_target,
        "risk_amount_target_reason": (
            None if risk_amount_target is not None else "tracked risk amount unavailable"
        ),
        "risk_amount_implied": risk_amount_implied,
        "risk_amount_implied_reason": (
            None if risk_amount_implied is not None else IMPLIED_RISK_UNTRACKED
        ),
    }


REGIME_LABEL_UNAVAILABLE = (
    "RegimeDetector H1 label unavailable at emission (insufficient H1 "
    "history or detector failure); PartB-2 card 9351d23d"
)


def memo_meta_block(*, regime_label: Any = None,
                    regime_label_reason: Any = None) -> dict[str, Any]:
    """Memo-schema fields entry rows carry (PartB-2, card 9351d23d).

    ``regime_label`` carries the caller's RegimeDetector H1 label when one
    was computed; a missing label degrades HONESTLY to None + a reason
    string (never a fabricated default, never ``quiet`` for no-data).
    ``entry_confidence`` STAYS null-with-reason: ConfluenceScorer wiring is
    DEFERRED to the PartB-3 follow-up card.
    """
    label = str(regime_label) if regime_label else None
    if label:
        label_reason: Any = None
    else:
        label_reason = (
            str(regime_label_reason) if regime_label_reason
            else REGIME_LABEL_UNAVAILABLE
        )
    return {
        "entry_confidence": None,
        "entry_confidence_reason": CONFLUENCE_NULL_REASON,
        "regime_label": label,
        "regime_label_reason": label_reason,
    }


# ---------------------------------------------------------------------------
# run identity
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class LiveRunIdentity:
    """Identity of the live roster process emitting rows (manifest m1)."""

    service: str
    code_commit: str
    run_start: datetime

    @property
    def run_start_utc(self) -> str:
        return self.run_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def run_id(self) -> str:
        return f"live-{self.service}-{self.run_start_utc}"


def resolve_code_commit(repo_root: str | Path) -> str:
    """Code commit for run identity: env pin → git rev-parse → 'unknown'.

    Never raises: identity metadata must not take the trading path down.
    """
    pinned = os.environ.get(CODE_COMMIT_ENV, "").strip()
    if pinned:
        return pinned
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root), capture_output=True, text=True, timeout=5, check=True,
        )
        commit = out.stdout.strip()
        return commit or "unknown"
    except Exception as exc:  # noqa: BLE001 — identity is best-effort metadata
        logger.warning("live emission: code commit resolution failed (%r) — "
                       "recording 'unknown'", exc)
        return "unknown"


# ---------------------------------------------------------------------------
# row shaping (contract-true; schema reused from rsi_v2.contract — no fork)
# ---------------------------------------------------------------------------
def _side_int(direction: Any) -> int | None:
    """Normalize a signal direction to the replay rows' int side (1/-1)."""
    text = str(direction or "").strip().upper()
    if text in {"LONG", "BUY", "1"}:
        return 1
    if text in {"SHORT", "SELL", "-1"}:
        return -1
    return None


_SESSION_IMPORT_WARNED = False


def _session_at_entry(entry_ts: Any) -> Any:
    """v1 session taxonomy at entry (same helper the replay rows use).

    Best-effort: a missing/unusable engine taxonomy degrades this ONE
    optional advisory field to None (with a loud warning) instead of
    dropping the row.
    """
    global _SESSION_IMPORT_WARNED
    if not isinstance(entry_ts, datetime):
        return None
    try:
        from backtest.types import determine_session  # engine session taxonomy
        return determine_session(entry_ts).value
    except Exception as exc:  # noqa: BLE001
        if not _SESSION_IMPORT_WARNED:
            _SESSION_IMPORT_WARNED = True
            logger.warning("live emission: session taxonomy unavailable (%r) — "
                           "session_at_entry degrades to None", exc)
        return None


def _ts(value: Any) -> Any:
    """datetimes → ISO strings; everything else passes through (None stays)."""
    return value.isoformat() if isinstance(value, datetime) else value


def _base_row(*, event: str, row_key: str, trade_id: str, symbol: Any,
              direction: Any, strategy: Any, timeframe: Any, run: LiveRunIdentity,
              now: datetime) -> dict[str, Any]:
    """The common tft_trade_v1-shaped skeleton for one live verdict row.

    Every ``contract.REQUIRED_TRADE_FIELDS`` key is present (values None
    where live emission cannot know them honestly — the contract validator
    runs before every write).
    """
    strategy = str(strategy) if strategy else "unknown"
    symbol = str(symbol) if symbol else "unknown"
    entry_ts = _ts(now) if event == "rejection" else None  # refined by caller
    return {
        "schema": TFT_SCHEMA,
        # -- live adapter identity --
        "event": event,
        "row_key": str(row_key),
        "verdict_source": "live",
        "run_id": run.run_id,
        "service": run.service,
        "code_commit": run.code_commit,
        "run_start_utc": run.run_start_utc,
        "emitted_at_utc": now.isoformat(),
        # -- broker/order identity (card 568cdccf: late fills carry the
        #    order identity; position_id when the adapter event provides it) --
        "order_id": None,
        "position_id": None,
        # -- contract trade identity + outcome set (RSI2-1) --
        "trade_id": str(trade_id),
        "cell_id": f"live:{strategy}@{symbol}",
        "family": strategy,
        "label": "live",
        "symbol": symbol,
        "timeframe": str(timeframe) if timeframe else "unknown",
        "window": "live",
        "entry_ts": entry_ts,
        "exit_ts": None,
        "entry_bar_idx": None,   # not measurable live — never approximated
        "exit_bar_idx": None,
        "bars_held": None,
        "side": _side_int(direction),
        "exit_reason": None,
        "outcome_r": None,
        "outcome_r_gross": None,
        "mfe_r": None,           # not measurable at emission — None, loud downstream
        "mae_r": None,
        "cost_modeled": False,   # commission not modeled live
        # -- live context (extra, beyond the contract minimum) --
        "entry_price": None,
        "sl_price": None,
        "tp_price": None,
        "exit_price": None,
        "risk_amount": None,
        "lots": None,
        "position_id": None,
        "cost_fraction": 0.0,
        "rejection_reason": None,
        "session_at_entry": None,
        # -- feature sections ship empty; strict feature attachment is a
        #    downstream stage (rows validate strict_features=False here) --
        "features": {},
        "provenance": {},
    }


def build_fill_row(*, row_key: str, trade_id: str, symbol: Any, direction: Any,
                   entry_ts: Any, entry_price: Any, sl_price: Any, tp_price: Any,
                   strategy_sl_price: Any = None, strategy_tp_price: Any = None,
                   strategy: Any, run: LiveRunIdentity, now: datetime,
                   timeframe: Any = "unknown", risk_amount: Any = None,
                   lots: Any = None, order_id: Any = None,
                   position_id: Any = None,
                   sizing_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Row for the FILL verdict: entry-side truth, exit still open.

    ``order_id``/``position_id`` carry the broker identity when known
    (card 568cdccf — late fills identify by order when the verdict message
    dropped the positionId). ``sizing_meta`` (card eb8063b8) merges the
    sizing + memo meta block into the row's ``features`` section; callers
    build it via :func:`sizing_meta_block` / :func:`memo_meta_block`.
    """
    row = _base_row(event="fill", row_key=row_key, trade_id=trade_id, symbol=symbol,
                    direction=direction, strategy=strategy, timeframe=timeframe,
                    run=run, now=now)
    row.update({
        "entry_ts": _ts(entry_ts),
        "exit_reason": "open",
        "entry_price": entry_price,
        "sl_price": sl_price,
        "tp_price": tp_price,
        # Card 87a0d80a r2: pre-relocation STRATEGY targets (signal
        # stop_loss/take_profit_1) alongside the wire values — ops surfaces
        # must be able to see both what the broker holds and what the
        # strategy aimed at. None when the caller had no signal context.
        "strategy_sl_price": strategy_sl_price,
        "strategy_tp_price": strategy_tp_price,
        "risk_amount": risk_amount,
        "lots": lots,
        "order_id": str(order_id) if order_id is not None else None,
        "position_id": position_id,
        "session_at_entry": _session_at_entry(entry_ts),
    })
    if sizing_meta:
        row["features"].update(sizing_meta)
    return row


def build_close_row(*, row_key: str, trade_id: str, symbol: Any, pnl: float,
                    run: LiveRunIdentity, now: datetime,
                    direction: Any = None, entry_ts: Any = None,
                    entry_price: Any = None, sl_price: Any = None,
                    tp_price: Any = None, exit_price: Any = None,
                    strategy: Any = None, timeframe: Any = "unknown",
                    risk_amount: Any = None,
                    exit_reason: Any = None,
                    position_id: Any = None,
                    extra_fields: dict[str, Any] | None = None) -> dict[str, Any]:
    """Row for the TERMINAL CLOSE verdict (SL/TP/manual/server-side).

    ``outcome_r`` = realized pnl / order risk amount (the R multiple the
    mining loop consumes); None when no risk amount is known (degraded
    post-restart closes) — the row still lands, honestly outcome-less.
    Card df83a7e6: ``pnl=None`` (realized PnL not on the broker wire for
    SL/TP closes) likewise stays honestly outcome-less — outcome_r=None,
    exit_reason=None (never a fabricated tp_hit/sl_hit/0.0-R), while the
    position-linked close row itself still lands exactly once.
    ``exit_ts`` defaults to the verdict time; ``exit_reason`` defaults to
    the v1 book's coarse strings (``tp_hit``/``sl_hit``) for compatibility.
    """
    row = _base_row(event="close", row_key=row_key, trade_id=trade_id, symbol=symbol,
                    direction=direction, strategy=strategy, timeframe=timeframe,
                    run=run, now=now)
    # Card df83a7e6: an R multiple needs BOTH the realized pnl numerator and
    # the tracked risk denominator — an unknown either stays None (honest),
    # never a fabricated 0.0-R or a tp_hit/sl_hit guess.
    outcome_r = None
    if pnl is not None and risk_amount is not None:
        try:
            risk = float(risk_amount)
            if risk > 0:
                outcome_r = float(pnl) / risk
        except (TypeError, ValueError):
            outcome_r = None
    if exit_reason:
        resolved_exit_reason: Any = str(exit_reason)
    elif pnl is not None and pnl > 0:
        resolved_exit_reason = "tp_hit"
    elif pnl is not None and pnl < 0:
        resolved_exit_reason = "sl_hit"
    else:
        resolved_exit_reason = None
    row.update({
        "entry_ts": _ts(entry_ts),
        "exit_ts": now.isoformat(),  # the terminal-close verdict time
        "exit_reason": resolved_exit_reason,
        "outcome_r": outcome_r,
        "outcome_r_gross": outcome_r,  # gross==net: costs not modeled live
        "entry_price": entry_price,
        "sl_price": sl_price,
        "tp_price": tp_price,
        "exit_price": exit_price,
        "risk_amount": risk_amount,
        "position_id": position_id,
    })
    if extra_fields:
        # Card eb8063b8: exit-ledger extras (realised pnl, deal facts,
        # honest None-with-reason entries) merge at TOP LEVEL, beyond the
        # contract minimum (validate_row checks presence, not exclusion).
        row.update(extra_fields)
    return row


def build_rejection_row(*, row_key: str, trade_id: str, symbol: Any,
                        strategy: Any, run: LiveRunIdentity, now: datetime,
                        direction: Any = None, entry_ts: Any = None,
                        timeframe: Any = "unknown",
                        rejection_reason: str = "") -> dict[str, Any]:
    """Row for a REJECTED signal (v1 book records these; keep compatible)."""
    row = _base_row(event="rejection", row_key=row_key, trade_id=trade_id,
                    symbol=symbol, direction=direction, strategy=strategy,
                    timeframe=timeframe, run=run, now=now)
    row.update({
        "entry_ts": _ts(entry_ts),
        "exit_reason": "rejected",
        "rejection_reason": str(rejection_reason or ""),
        "session_at_entry": _session_at_entry(entry_ts),
    })
    return row


# ---------------------------------------------------------------------------
# the emitter (atomic append + exactly-once + LOUD-not-fatal)
# ---------------------------------------------------------------------------
class LiveTradeEmitter:
    """Append-only tft_trade_v1.jsonl writer for one live artifacts dir.

    * atomic: every append is read-existing → concat → temp → os.replace
      (``rsi_v2.artifacts.write_atomic``) + checksum sidecar rewrite;
    * exactly-once: rows deduped by ``<event>:<row_key>``; the key set is
      rebuilt from the rows file at construction (restart-safe);
    * LOUD-not-fatal: any failure logs ERROR, bumps ``dropped_rows``,
      returns False — never raises into the trading path;
    * thread-safe: a single RLock serializes writers (verdicts can arrive
      from the strategy loop and broker-feed callbacks).
    """

    def __init__(self, artifacts_dir: str | Path, run: LiveRunIdentity,
                 now_fn: Callable[[], datetime] | None = None):
        self._dir = Path(artifacts_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._run = run
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._rows_path = self._dir / TFT_ROWS_NAME
        self._lock = threading.RLock()
        self.emitted_rows = 0
        self.dropped_rows = 0
        self.duplicate_skips = 0
        self._emitted_keys = self._scan_existing_keys()
        self._write_run_manifest()

    # -- public API ------------------------------------------------------
    def emit_fill(self, **kwargs: Any) -> bool:
        """Emit the fill-verdict row (exactly-once by row_key).

        ``alias_row_key`` (card 06e90a1a): an alternative key for the SAME
        logical fill (order-key form vs position-key form). Both directions
        dedupe: emitting under either key skips when the other is already
        present, and a successful emit retires both keys.
        """
        alias_row_key = kwargs.pop("alias_row_key", None)
        now = self._now_fn()
        row = build_fill_row(run=self._run, now=now, **kwargs)
        return self._emit("fill", row, alias_row_key=alias_row_key)

    def emit_close(self, **kwargs: Any) -> bool:
        """Emit the terminal-close-verdict row (exactly-once by row_key)."""
        now = self._now_fn()
        row = build_close_row(run=self._run, now=now, **kwargs)
        return self._emit("close", row)

    def emit_prebuilt(self, event: str, row: dict[str, Any]) -> bool:
        """Emit an already-shaped row (card eb8063b8: exit-ledger rows built
        from broker deal facts by ``rsi_v2.exit_ledger``). Same exactly-once
        + contract gate + LOUD-not-fatal path as the verdict emitters."""
        return self._emit(event, row)

    def has_row(self, event: str, row_key: str) -> bool:
        """True when this exact event/row_key already landed (incl. rows
        scanned from disk at construction — restart-safe)."""
        return f"{event}:{row_key}" in self._emitted_keys

    def emit_rejection(self, **kwargs: Any) -> bool:
        """Emit the rejection-verdict row (exactly-once by row_key)."""
        now = self._now_fn()
        row = build_rejection_row(run=self._run, now=now, **kwargs)
        return self._emit("rejection", row)

    def stats(self) -> dict[str, Any]:
        """Counters for health/observability (dropped is the loud one)."""
        return {
            "emitted_rows": self.emitted_rows,
            "dropped_rows": self.dropped_rows,
            "duplicate_skips": self.duplicate_skips,
            "rows_file": str(self._rows_path),
            "run_id": self._run.run_id,
        }

    # -- internals -------------------------------------------------------
    def _emit(self, event: str, row: dict[str, Any],
              alias_row_key: str | None = None) -> bool:
        key = f"{event}:{row['row_key']}"
        alias_key = f"{event}:{alias_row_key}" if alias_row_key else None
        with self._lock:
            if key in self._emitted_keys or (
                alias_key is not None and alias_key in self._emitted_keys
            ):
                self.duplicate_skips += 1
                logger.info("live emission: duplicate %s skipped (exactly-once)", key)
                return False
            try:
                # Contract gate — reused, not forked (loud before any IO).
                validate_row(row, strict_features=False)
                line = (json.dumps(row, default=str, sort_keys=True) + "\n").encode("utf-8")
                existing = self._rows_path.read_bytes() if self._rows_path.exists() else b""
                write_atomic(self._rows_path, existing + line)
                write_checksum_sidecar(self._rows_path)
            except Exception as exc:  # noqa: BLE001 — never into the trading path
                self.dropped_rows += 1
                logger.error(
                    "RSI v2 live emission FAILED — row DROPPED, trading path "
                    "unaffected (event=%s key=%s dropped_total=%d): %r",
                    event, key, self.dropped_rows, exc,
                )
                return False
            self._emitted_keys.add(key)
            if alias_key:
                # Card 06e90a1a key convergence: a row emitted under its
                # position key also retires its order-key alias (and vice
                # versa via the pre-check above), so a fill first written as
                # fill:late:<order_id> can never duplicate as fill:<position_id>
                # once the id propagates.
                self._emitted_keys.add(alias_key)
            self.emitted_rows += 1
            return True

    def _scan_existing_keys(self) -> set[str]:
        """Rebuild the exactly-once key set from rows on disk (restart-safe)."""
        keys: set[str] = set()
        if not self._rows_path.exists():
            return keys
        corrupt = 0
        for lineno, raw in enumerate(
                self._rows_path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = raw.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                keys.add(f"{row['event']}:{row['row_key']}")
            except (json.JSONDecodeError, KeyError, TypeError):
                corrupt += 1
        if corrupt:
            logger.error(
                "live emission restart scan: %d corrupt line(s) in %s cannot "
                "back the exactly-once set (LOUD) — proceeding with the "
                "parseable remainder", corrupt, self._rows_path,
            )
        return keys

    def _write_run_manifest(self) -> None:
        """Write the CURRENT run manifest (atomically, checksummed)."""
        payload = {
            "schema": LIVE_RUN_MANIFEST_SCHEMA,
            "run_id": self._run.run_id,
            "service": self._run.service,
            "code_commit": self._run.code_commit,
            "run_start_utc": self._run.run_start_utc,
            "rows_file": TFT_ROWS_NAME,
            "row_schema": TFT_SCHEMA,
            "emitted_rows_at_start": len(self._emitted_keys),
        }
        manifest_path = self._dir / RUN_MANIFEST_NAME
        write_json_atomic(manifest_path, payload)
        write_checksum_sidecar(manifest_path)
