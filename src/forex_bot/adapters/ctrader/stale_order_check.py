"""Card a41fe19f (stale-order check 2/3): the pure fail-to-keep decision.

The table (spec section 5 + the added ``no_broker_id`` row), in precedence
order, as a pure function: no I/O, no broker call, no mode. Later
milestones add the family registry, the signal check and the hourly pass.
"""

from __future__ import annotations

import importlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .stale_orders import REGISTRY_FILENAME, list_open_stale_records, registry_directory

UNDER_1H_SECONDS = 3600
OVER_24H_SECONDS = 86400

VALID_MODES = ("dry", "enforce")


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
    age = (now - placed).total_seconds()
    if age < UNDER_1H_SECONDS:
        return ("keep", "under_1h")  # row 2 (under 3600 s)
    if record is not None and not str(record.get("client_order_id") or "").strip():
        return ("keep", "no_broker_id")  # row 3 (added): no broker id → never cancellable
    if age > OVER_24H_SECONDS:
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

    Rework F2: the snapshot and the engine's bar-cache generation are
    captured atomically under the engine's lock; ``evaluate`` runs with
    the lock released; the identity is re-read under the lock afterwards.
    An unknown identity or any accepted cache write between capture and
    recheck yields a keep (``bar_changed`` / ``bar_identity_unknown``) —
    a cancel requires captured == latest.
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
    try:
        # The lock is NOT held here: a slow or hung evaluate must never
        # stall the engine's live loop (rework F2).
        signal = strategy.evaluate(state)
    except Exception as exc:  # noqa: BLE001 — row 9: keep with check_error
        return {"status": "error", "error": str(exc), "signal": None, "symbol_matched": False}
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
    placed = _parse_ts(record.get("placed_at"))
    if placed is None:
        return False
    return (now - placed).total_seconds() > OVER_24H_SECONDS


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
    age_seconds = int((now - placed).total_seconds()) if placed is not None else None
    # Rework F1: precedence BEFORE strategy work. Rows 1–6 and the
    # over-24-hour pair are decided with NO strategy evaluation and no
    # bar-cache read; signal_check runs only for a record with a broker
    # id, aged 3600–86400 s inclusive. An over-24-hour cancel therefore
    # never depends on any strategy's evaluate finishing.
    eligible = (
        placed is not None
        and age_seconds is not None
        and UNDER_1H_SECONDS <= age_seconds <= OVER_24H_SECONDS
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
