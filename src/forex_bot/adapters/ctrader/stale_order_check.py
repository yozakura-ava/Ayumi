"""Card a41fe19f (stale-order check 2/3): the pure fail-to-keep decision.

The table (spec section 5 + the added ``no_broker_id`` row), in precedence
order, as a pure function: no I/O, no broker call, no mode. Later
milestones add the family registry, the signal check and the hourly pass.

Rework R2 — recorded trade-offs (documented, NOT fixed in this card):
1. The bar-cache generation used for the identity recheck is ENGINE-WIDE
   (one integer for every symbol/timeframe). A write for an UNRELATED
   symbol or timeframe during a check turns that check's result into a
   keep (``bar_changed``), and continuous unrelated writes can delay a
   cancel indefinitely. This is safe by construction — it can never cause
   a false cancel — but it is a liveness trade-off.
2. A bar written AFTER the identity recheck and BEFORE the cancel call is
   a remaining narrow race the recheck protocol cannot close (the capture
   and the cancel are not atomic). It can only delay a cancel decision
   made on a marginally stale snapshot; the recorded decision still
   requires captured == latest at recheck time.
"""

from __future__ import annotations

import importlib
import json
import logging
import queue
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from .stale_orders import REGISTRY_FILENAME, list_open_stale_records, registry_directory

UNDER_1H_SECONDS = 3600
OVER_24H_SECONDS = 86400

# Rework R2/F2: bounded wait for the shared evaluate worker. Default
# 30.0 s: the slowest roster strategy is the HTF family at about 328
# closed bars, whose ``evaluate`` is pure-python indicator arithmetic
# measured in milliseconds; 30 s is ~2 orders of magnitude of headroom
# while bounding how long a hung evaluator delays ONE record (never the
# engine lock — see StrategyEvaluateWorker).
DEFAULT_EVALUATE_TIMEOUT_S = 30.0

VALID_MODES = ("dry", "enforce")

# Age classes returned by classify_age — the ONE classifier for elapsed
# time (rework R2/F1: nothing else in this module compares ages).
AGE_UNKNOWN = "age_unknown"
AGE_UNDER_1H = "under_1h"
AGE_SIGNAL_CHECK = "signal_check"
AGE_OVER_24H = "over_24h"


def classify_age(now: datetime, placed: Optional[datetime]) -> str:
    """Rework R2/F1: classify the REAL (fractional) elapsed seconds.

    The single source of age truth: the eligibility gate, the decision
    table and the pass-ordering helper all read this class; no code path
    compares a truncated integer. Strictly greater than 86400.0 seconds
    is over-24h whatever the fraction; 3600.0 and 86400.0 exactly are
    inside the signal-check interval (inclusive lower / inclusive upper).
    """
    if placed is None:
        return AGE_UNKNOWN
    age = (now - placed).total_seconds()
    if age < UNDER_1H_SECONDS:
        return AGE_UNDER_1H
    if age > OVER_24H_SECONDS:
        return AGE_OVER_24H
    return AGE_SIGNAL_CHECK


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _norm_direction(value: Any) -> str:
    text = str(value or "").lower()
    if "long" in text or "buy" in text:
        return "long"
    if "short" in text or "sell" in text:
        return "short"
    return text


def decide_stale_order(
    now: datetime,
    facts: dict,
    record: Optional[dict],
    *,
    check: Optional[dict] = None,
    cancel_ok: Optional[bool] = None,
) -> tuple[str, str]:
    """The fail-to-keep table, in precedence order. Returns (decision, reason).

    ``now``: current UTC time. ``facts``: the pending order's facts
    (``placed_at``, ``client_order_id``, ...). ``record``: its registry
    record or None. ``check``: signal-check outcome dict — None when the
    strategy/family is unsupported, otherwise
    ``{"status": "bars_unavailable"|"error"|"ok", "signal": ..., "symbol_matched": bool}``.
    ``cancel_ok``: enforce-mode cancel call outcome; False turns a due
    cancel into (leave, cancel_unconfirmed) — the pure function never
    sees the mode.
    """
    placed = _parse_ts(facts.get("placed_at"))
    if placed is None:
        return ("keep", "age_unknown")  # row 1
    age_class = classify_age(now, placed)  # rework R2/F1: the ONE classifier
    if age_class == AGE_UNDER_1H:
        return ("keep", "under_1h")  # row 2 (under 3600 s, real seconds)
    if record is not None and not str(record.get("client_order_id") or "").strip():
        return ("keep", "no_broker_id")  # row 3 (added): no broker id → never cancellable
    if age_class == AGE_OVER_24H:
        if record is not None:
            base = ("cancel", "over_24h")  # row 4
        else:
            base = ("cancel", "over_24h_unregistered")  # row 5
    elif record is None:
        return ("keep", "unregistered")  # row 6 (1h..24h inclusive)
    elif check is None:
        return ("keep", "strategy_unsupported")  # row 7
    else:
        status = check.get("status")
        if status == "bars_unavailable":
            return ("keep", "bars_unavailable")  # row 8
        if status == "error":
            return ("keep", "check_error")  # row 9
        if status == "bar_changed":
            # rework F2: a bar-cache write landed during the check; the
            # snapshot may be stale relative to the engine — never cancel.
            return ("keep", "bar_changed")
        if status == "bar_identity_unknown":
            # rework F2: the engine's latest-bar identity is unknown —
            # the equality proof cannot be made, so keep.
            return ("keep", "bar_identity_unknown")
        if status == "lock_owned":
            # rework R2/F2: the caller PROVABLY owns the engine lock;
            # evaluate was never run (it would hold the lock) — keep.
            return ("keep", "lock_owner")
        if status == "evaluate_timeout":
            # rework R2/F2: the shared worker's bounded wait expired —
            # IRREVOCABLE keep; no late result can change this row.
            return ("keep", "evaluate_timeout")
        if status == "evaluate_busy":
            # rework R2/F2: the single worker is busy/stuck on another
            # record — the same irrevocable keep, without waiting.
            return ("keep", "evaluate_busy")
        signal = check.get("signal")
        symbol_matched = bool(check.get("symbol_matched"))
        direction_matches = _norm_direction(
            getattr(signal, "direction", None)
        ) == _norm_direction(facts.get("direction"))
        if (
            signal is not None
            and symbol_matched
            and direction_matches
        ):
            return ("keep", "signal_valid")  # row 10
        base = ("cancel", "signal_invalid")  # row 11
    if base[0] == "cancel" and cancel_ok is False:
        return ("leave", "cancel_unconfirmed")  # row 12
    return base


# ── Family minimum bars (the named danger, settled) ─────────────────────
# Each minimum is a pure function of the strategy's OWN parameters,
# mirroring the strategy's bar-count guard verbatim:
#   killzone_adx_grid_v5     strategies_confluence.py:65  len < max(breakout_lookback, adx_period*2+2) + 2
#   donchian_rsi_grid_v5     strategies_confluence.py:115  len < donchian_period + rsi_period + 3
#   donchian_rsi_htf_grid_v7  strategies_htf.py:129-133  len < max(donchian+rsi+3, (60//tf)*(htf_ema+2))
# ``evaluate`` returns None BOTH below these counts and on a genuine
# no-signal evaluation, so the check decides ``bars_unavailable`` from
# this explicit minimum BEFORE calling evaluate — a cold engine with
# short bars never cancels on an untrusted None.


def _killzone_adx_minimum(strategy: Any, tf_minutes: int) -> int:
    return max(strategy.breakout_lookback, strategy.adx_period * 2 + 2) + 2


def _donchian_rsi_minimum(strategy: Any, tf_minutes: int) -> int:
    return strategy.donchian_period + strategy.rsi_period + 3


def _donchian_rsi_htf_minimum(strategy: Any, tf_minutes: int) -> int:
    return max(
        strategy.donchian_period + strategy.rsi_period + 3,
        (60 // max(1, int(tf_minutes))) * (strategy.htf_ema_period + 2),
    )


SUPPORTED_FAMILIES: dict[str, Any] = {
    "killzone_adx_grid_v5": _killzone_adx_minimum,
    "donchian_rsi_grid_v5": _donchian_rsi_minimum,
    "donchian_rsi_htf_grid_v7": _donchian_rsi_htf_minimum,
}


def family_minimum(family: str, strategy: Any, tf_minutes: int) -> Optional[int]:
    """The family's own minimum bar count, or None when unsupported."""
    fn = SUPPORTED_FAMILIES.get(str(family or ""))
    if fn is None:
        return None
    return int(fn(strategy, tf_minutes))


def _tf_minutes_from_record(record: dict, engine: Any) -> int:
    text = str(record.get("timeframe") or "").upper()
    if text.startswith("M") and text[1:].isdigit():
        return int(text[1:])
    return int(getattr(getattr(engine, "_config", None), "bar_period_minutes", 5) or 5)


# ── Rework R2/F2: the ONE shared engine-owned evaluate worker ─────────────


class _EvaluateCell:
    """One submitted job's output cell. After a timeout the checker marks
    the cell abandoned and never reads it again: a late result lands in a
    cell nobody reads and is discarded (it can commit no row, no journal
    line and no engine state)."""

    __slots__ = ("result", "error", "done", "picked", "abandoned")

    def __init__(self):
        self.result = None
        self.error = None
        self.done = threading.Event()
        self.picked = threading.Event()
        self.abandoned = False


class StrategyEvaluateWorker:
    """ONE shared daemon worker, owned by the engine, slot of one.

    Rework R2/F2 (the mechanism Rin named, after two alternatives were
    rejected as unsound): ``strategy.evaluate`` must NEVER run on a thread
    that owns the engine lock. A per-record thread cannot be stopped on
    timeout (hung evaluators would accumulate), and a bare RLock has no
    public ownership query, so ownership detection by ``acquire(False)``
    is impossible. This worker is the fix: at most ONE live thread for
    the engine's whole lifetime, at most one active task at a time.

    The worker never touches the engine, the lock or the registry: it
    receives a plain callable (closing over the bounded bar copy and a
    bt_types.MarketState — plain data) and returns plain data.
    """

    THREAD_NAME = "forward-test-stale-eval-worker"
    _IDLE_POLL_S = 0.25

    def __init__(self) -> None:
        self._queue: "queue.Queue[Tuple[_EvaluateCell, Callable[[], Any]]]" = queue.Queue(maxsize=1)
        self._submit_lock = threading.Lock()
        self._inflight = False
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    def submit(self, fn: Callable[[], Any], timeout: float) -> Tuple[str, Any]:
        """Run ``fn`` on the worker, wait up to ``timeout`` seconds.

        Returns ("ok", result) | ("error", exception) | ("timeout", None)
        | ("busy", None). "busy" means the slot is already taken — the
        caller keeps without waiting. After "timeout" the cell is marked
        abandoned: nothing that arrives later may commit anything.
        """
        with self._submit_lock:
            if self._inflight:
                return ("busy", None)
            self._inflight = True
        cell = _EvaluateCell()
        try:
            self._queue.put_nowait((cell, fn))
        except queue.Full:  # unreachable under _inflight, kept fail-safe
            with self._submit_lock:
                self._inflight = False
            return ("busy", None)
        self._ensure_thread()
        # The bounded wait covers EVALUATION, not pickup: wait for the
        # worker to take the job first, then wait for the result.
        if not cell.picked.wait(timeout):
            cell.abandoned = True  # a late write lands here and is discarded
            return ("timeout", None)
        if not cell.done.wait(timeout):
            cell.abandoned = True  # a late write lands here and is discarded
            return ("timeout", None)
        if cell.error is not None:
            return ("error", cell.error)
        return ("ok", cell.result)

    def _ensure_thread(self) -> None:
        with self._submit_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run,
                name=self.THREAD_NAME,
                daemon=True,
            )
            self._thread.start()

    def _release_slot(self, cell: _EvaluateCell) -> None:
        cell.done.set()
        with self._submit_lock:
            self._inflight = False

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                cell, fn = self._queue.get(timeout=self._IDLE_POLL_S)
            except queue.Empty:
                continue
            cell.picked.set()
            if cell.abandoned:
                # timed out before pickup: never evaluate, never commit
                self._release_slot(cell)
                continue
            try:
                cell.result = fn()
            except BaseException as exc:  # noqa: BLE001 — row 9 semantics, contained
                cell.error = exc
            self._release_slot(cell)

    def stop(self, join_timeout: float = 2.0) -> None:
        """End the worker WITHOUT blocking on a hung evaluator: bounded
        join, and the thread is a daemon, so a stuck ``evaluate`` cannot
        hold stop() open."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(join_timeout)

    def live_thread_count(self) -> int:
        thread = self._thread
        return 1 if thread is not None and thread.is_alive() else 0


def _worker_for(engine: Any) -> StrategyEvaluateWorker:
    """The engine's single worker, created lazily ONLY when the stale-order
    check is enabled (the only caller of this path is an enabled pass)."""
    worker = getattr(engine, "_stale_evaluate_worker", None)
    if worker is None:
        worker = StrategyEvaluateWorker()
        engine._stale_evaluate_worker = worker
    return worker


def _lock_owned_by_current_thread(engine: Any) -> bool:
    """True only when the engine's lock PROVES the current thread owns it.
    A plain RLock (no ownership query) answers False — conservatively:
    evaluation proceeds on the shared worker instead."""
    lock = getattr(engine, "_lock", None)
    query = getattr(lock, "is_owned_by_current_thread", None)
    return bool(query()) if callable(query) else False


def _evaluate_on_worker(engine: Any, strategy: Any, state: Any) -> dict:
    """Submit ONE evaluate to the shared worker with a bounded wait."""
    config = getattr(engine, "_config", None)
    timeout = float(
        getattr(config, "stale_order_evaluate_timeout", DEFAULT_EVALUATE_TIMEOUT_S)
        or DEFAULT_EVALUATE_TIMEOUT_S
    )
    status, payload = _worker_for(engine).submit(
        lambda: strategy.evaluate(state), timeout=timeout
    )
    if status == "busy":
        return {"status": "evaluate_busy", "signal": None, "symbol_matched": False}
    if status == "timeout":
        return {"status": "evaluate_timeout", "signal": None, "symbol_matched": False}
    if status == "error":
        return {
            "status": "error",
            "error": str(payload),
            "signal": None,
            "symbol_matched": False,
        }
    return {"status": "ok", "signal": payload, "symbol_matched": None}


def _capture_bars_and_identity(engine: Any, key: str) -> tuple[list, Any]:
    """Rework F2: an immutable copy of the closed bars for ``key`` AND the
    engine's bar-cache generation, captured in ONE critical section under
    the engine's lock. The lock is never held by the caller afterwards:
    the bounded copy (at most ``max_bars_per_symbol`` bars) is the only
    work inside it, so a slow or hung ``evaluate`` cannot stall the live
    loop."""
    lock = getattr(engine, "_lock", None)
    store = getattr(engine, "_bars", {}) or {}
    if lock is not None:
        with lock:
            bars = list(store.get(key) or [])
            generation = getattr(engine, "_bar_cache_generation", None)
    else:
        bars = list(store.get(key) or [])
        generation = getattr(engine, "_bar_cache_generation", None)
    return bars, generation


def _read_identity(engine: Any) -> Any:
    """Re-read the engine's latest closed-bar identity under the same lock."""
    lock = getattr(engine, "_lock", None)
    if lock is not None:
        with lock:
            return getattr(engine, "_bar_cache_generation", None)
    return getattr(engine, "_bar_cache_generation", None)


def signal_check(engine: Any, record: dict) -> Optional[dict]:
    """Re-run the order's own strategy entry condition on CLOSED bars.

    Returns None when the strategy label is unknown to the engine or the
    family is not one of the three supported (row 7); otherwise
    ``{"status": ..., "signal": ..., "symbol_matched": ...}``. The forming
    bar is never read (only ``engine._bars``); the limit price is never
    compared.

    Rework R2/F2: a caller that PROVABLY owns the engine lock gets a keep
    with its own reason (``lock_owned``) and ``evaluate`` is never run;
    otherwise ``evaluate`` is submitted to the ONE shared engine-owned
    daemon worker (slot of one) with a bounded wait. The lock is never
    held during evaluation by anyone, whoever calls the check.
    """
    label = str(record.get("strategy_id") or "")
    strategy = None
    for candidate in getattr(engine, "_strategies", []) or []:
        if candidate.name == label:
            strategy = candidate
            break
    families = getattr(engine, "_strategy_families", {}) or {}
    family = families.get(label)
    if strategy is None or family not in SUPPORTED_FAMILIES:
        return None
    # Rework R2/F2: proven lock ownership → keep WITHOUT evaluation, before
    # any bar-cache read. evaluate would otherwise run re-entrantly under
    # the caller's lock and stall every other lock user.
    if _lock_owned_by_current_thread(engine):
        return {"status": "lock_owned", "signal": None, "symbol_matched": False}
    symbol = str(record.get("symbol") or "").upper().replace("/", "")
    tf_minutes = _tf_minutes_from_record(record, engine)
    bars, captured = _capture_bars_and_identity(engine, f"{symbol}:{tf_minutes}")
    try:
        minimum = int(SUPPORTED_FAMILIES[family](strategy, tf_minutes))
    except Exception as exc:  # noqa: BLE001 — a bad minimum is a check error, never a cancel
        return {"status": "error", "error": str(exc), "signal": None, "symbol_matched": False}
    if len(bars) < minimum:
        return {"status": "bars_unavailable", "signal": None, "symbol_matched": False}
    # importlib keeps this module light (no pandas-weighted backtest
    # package chain at engine-thread import time).
    bt_types = importlib.import_module("backtest.types")

    latest = bars[-1] if bars else None
    session = (
        bt_types.determine_session(latest.time)
        if latest
        else bt_types.SessionType.OUTSIDE
    )
    state = bt_types.MarketState(bars=bars, current_session=session)
    declared = {str(s).upper().replace("/", "") for s in (getattr(strategy, "symbols", None) or [])}
    symbol_matched = symbol in declared if declared else False
    # Rework R2/F2: evaluate runs on the ONE shared daemon worker owned by
    # the engine — never on this thread, never under the engine lock. A
    # slow or hung evaluator delays at most THIS record for the bounded
    # wait; the lock stays free for the live bar writer the whole time.
    check = _evaluate_on_worker(engine, strategy, state)
    if check["status"] != "ok":
        check["symbol_matched"] = symbol_matched
        return check
    signal = check["signal"]
    identity = _read_identity(engine)
    if captured is None or identity is None:
        return {
            "status": "bar_identity_unknown",
            "signal": None,
            "symbol_matched": symbol_matched,
        }
    if identity != captured:
        # A cache write (any writer) landed during the check: the result
        # may have been computed on a stale snapshot — fail closed to keep.
        return {
            "status": "bar_changed",
            "signal": None,
            "symbol_matched": symbol_matched,
        }
    return {"status": "ok", "signal": signal, "symbol_matched": symbol_matched}


# ── The hourly pass (M4) ────────────────────────────────────────────────

logger = logging.getLogger("ayumi.forward_test")


def _is_over_24h(record: dict, now: datetime) -> bool:
    # Rework R2/F1: the pass-ordering helper reads the SAME age classifier
    # as everything else — a fraction over 24 h is handled first.
    placed = _parse_ts(record.get("placed_at"))
    return classify_age(now, placed) == AGE_OVER_24H


CHECKS_FILENAME = "stale_order_checks.jsonl"


def checks_path(engine: Any) -> Path:
    return Path(registry_directory(engine)) / CHECKS_FILENAME


def _append_row(path: Path, row: dict) -> None:
    """One jsonl row; a failed append is one warning line and nothing else."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001 — never propagate into the engine
        logger.warning("stale-order check row append failed: %s", exc)


def _handle_one(engine: Any, record: dict, mode: str, now: datetime, path: Path) -> None:
    facts = {
        "client_order_id": str(record.get("client_order_id") or ""),
        "placed_at": record.get("placed_at"),
        "direction": record.get("direction"),
        "symbol": record.get("symbol"),
        "strategy_id": record.get("strategy_id"),
    }
    placed = _parse_ts(facts["placed_at"])
    age_class = classify_age(now, placed)  # rework R2/F1: the ONE classifier
    # The integer below is a journal FIELD ONLY — it never decides (R2/F1).
    age_seconds = int((now - placed).total_seconds()) if placed is not None else None
    # Rework F1: precedence BEFORE strategy work. Rows 1–6 and the
    # over-24-hour pair are decided with NO strategy evaluation and no
    # bar-cache read; signal_check runs only for a record with a broker
    # id, aged 3600–86400 s inclusive (real, untruncated seconds). An
    # over-24-hour cancel therefore never depends on any strategy's
    # evaluate finishing.
    eligible = (
        age_class == AGE_SIGNAL_CHECK
        and record is not None
        and bool(str(record.get("client_order_id") or "").strip())
    )
    check = signal_check(engine, record) if eligible else None
    decision, reason = decide_stale_order(now, facts, record, check=check)

    cancel_sent: Optional[bool] = None
    if decision == "cancel" and mode == "enforce":
        # The ONLY broker call in this module. A permission-gate refusal
        # comes back False; an exception is contained here (row 12).
        try:
            ok = bool(engine._market_feed.cancel_order(facts["client_order_id"]))
            cancel_sent = ok
        except Exception as exc:  # noqa: BLE001 — row 12
            cancel_sent = False
            logger.warning(
                "stale-order check cancel_order raised (order %s): %s",
                facts["client_order_id"],
                exc,
            )
        decision, reason = decide_stale_order(
            now, facts, record, check=check, cancel_ok=cancel_sent
        )

    row = {
        "ts": now.isoformat(),
        "registry_key": record.get("registry_key"),
        "client_order_id": facts["client_order_id"],
        "account_id": record.get("account_id"),
        "symbol": facts["symbol"],
        "timeframe": record.get("timeframe"),
        "direction": facts["direction"],
        "strategy_id": facts["strategy_id"],
        "age_seconds": age_seconds,
        "decision": decision,
        "reason": reason,
        "mode": mode,
        "cancel_sent": cancel_sent,
    }
    if reason == "check_error" and isinstance(check, dict):
        row["error"] = str(check.get("error") or "")
    logger.info(
        "stale-order check: order=%s key=%s symbol=%s tf=%s dir=%s strategy=%s "
        "age=%s decision=%s reason=%s mode=%s cancel_sent=%s",
        row["client_order_id"],
        row["registry_key"],
        row["symbol"],
        row["timeframe"],
        row["direction"],
        row["strategy_id"],
        row["age_seconds"],
        decision,
        reason,
        mode,
        cancel_sent,
    )
    _append_row(path, row)


def run_stale_order_pass(engine: Any, *, now: Optional[datetime] = None) -> int:
    """One pass: read open registry records; no records → do nothing at all."""
    mode = getattr(getattr(engine, "_config", None), "stale_order_check_mode", "dry")
    now = now or datetime.now(timezone.utc)
    try:
        path = checks_path(engine)
        records = list_open_stale_records(
            Path(registry_directory(engine)) / REGISTRY_FILENAME
        )
    except Exception as exc:  # noqa: BLE001 — one warning line
        logger.warning("stale-order check pass could not read the registry: %s", exc)
        return 0
    if not records:
        return 0
    # Rework F1: over-24-hour records go first, so a slow or hung
    # ``evaluate`` on an eligible record can never delay their cancel.
    overdue = [r for r in records if _is_over_24h(r, now)]
    rest = [r for r in records if not _is_over_24h(r, now)]
    handled = 0
    for record in overdue + rest:
        try:
            _handle_one(engine, record, mode, now, path)
            handled += 1
        except Exception as exc:  # noqa: BLE001 — one record failing never stops the pass
            logger.warning(
                "stale-order check record %s failed: %s",
                record.get("registry_key"),
                exc,
            )
    return handled
