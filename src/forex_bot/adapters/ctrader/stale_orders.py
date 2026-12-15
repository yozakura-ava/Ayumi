"""Stale-order registry — card 631e2c1f (stale-order check 1/3).

One append-only JSONL record per LIMIT placement
(``stale_order_registry.jsonl``), living beside the ladder-state file in
the slot's own data directory (the same resolution as
``ForwardTestEngine._ladder_state_path``).

Binding rule (live trading engine): writing the record must NEVER be
able to change, delay or block an order.  Every public write here is
wrapped in its own ``try/except``: a failure is one warning line and
``False`` — nothing more.  The engine calls this only AFTER the
placement call has returned its result.

Records are append-only runtime state, untracked by git (like the
trade ledger beside it).  Closed orders keep their open record and get
a following ``type=close`` line with the reason; ``rehydrate_stale_orders``
returns only the still-open records and never raises on a truncated
or unreadable line (skip + log).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

REGISTRY_FILENAME = "stale_order_registry.jsonl"

_TERMINAL_REASONS = {
    "FILLED": "filled",
    "REJECTED": "rejected",
    "CANCELLED": "cancelled",
    # Card 631e2c1f rework r1 (F3): NOT_CONNECTED means the order never
    # reached the broker; leaving the record open would be a false
    # "still pending at the broker" row for child 2 — close it.
    "NOT_CONNECTED": "not_connected",
}


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _iso_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    return str(value)


def _order_type_name(order_type: Any) -> str:
    """Order-type discriminator without importing the proto enum module."""
    return str(getattr(order_type, "name", order_type) or "").upper()


def _direction_str(signal: Any) -> str:
    direction = getattr(signal, "direction", "")
    return str(getattr(direction, "value", None) or direction)


def _account_id(engine: Any) -> str:
    """Per-account scope token, mirroring the ladder-state resolution."""
    try:
        scope = engine._account_scope_key()
    except Exception:  # noqa: BLE001 — registry must never disturb the engine
        scope = None
    if scope:
        return str(scope)
    base = (os.environ.get("RSI_V2_LIVE_ARTIFACTS_DIR") or "").strip()
    if base:
        return f"env:{Path(base).name}"
    return "default"


def registry_directory(engine: Any) -> Path:
    """Same resolution order as ``_ladder_state_path`` (minus filename):
    an explicit roster-config ``ladder_state_path`` wins verbatim (the
    registry becomes a sibling of it), then the ``RSI_V2_LIVE_ARTIFACTS_DIR``
    env pin, then ``data/rsi_v2/live/<account_scope>/``, else the shared
    fallback ``data/rsi_v2/live/``.
    """
    explicit = getattr(getattr(engine, "_config", None), "ladder_state_path", None)
    if explicit:
        return Path(explicit).parent
    base = (os.environ.get("RSI_V2_LIVE_ARTIFACTS_DIR") or "").strip()
    if base:
        return Path(base)
    try:
        scope = engine._account_scope_key()
    except Exception:  # noqa: BLE001 — fallback path below
        scope = None
    if scope:
        return Path("data/rsi_v2/live") / scope
    return Path("data/rsi_v2/live")


def registry_path(engine: Any = None, *, path: Any = None) -> Path:
    """Resolve the registry file; ``path`` overrides everything (tests)."""
    if path is not None:
        return Path(path)
    return registry_directory(engine) / REGISTRY_FILENAME


def _append_line(path: Path, line: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, sort_keys=True, ensure_ascii=False) + "\n")


def record_stale_order_for_placement(
    engine: Any,
    order: Any,
    signal: Any,
    strategy_id: str,
    order_type: Any,
    *,
    path: Any = None,
) -> bool:
    """Write the one LIMIT-placement record; MARKET writes nothing.

    Returns True when a record was appended, False otherwise.  A write
    failure is one warning line — it never propagates into the order
    path (the engine call site keeps its own belt-and-braces guard).
    """
    if _order_type_name(order_type) != "LIMIT":
        return False
    price = getattr(order, "price", None)
    if price is None:
        price = getattr(signal, "entry_price", None)
    timeframe = ""
    # Rework r1 (F2): the record sources timeframe from the ENGINE, not the
    # signal (the signal object carries neither field): the engine's map
    # with the base bar period as the default (roster entries riding the
    # base tf are ABSENT from the map).
    minutes = None
    tf_map = getattr(engine, "_strategy_timeframes", None)
    name = str(strategy_id or getattr(signal, "strategy_id", "") or "")
    if isinstance(tf_map, dict) and name:
        minutes = tf_map.get(name)
    if minutes is None:
        minutes = getattr(
            getattr(engine, "_config", None), "bar_period_minutes", None
        )
    if minutes:
        timeframe = f"M{int(minutes)}"
    # Rework r1 (F2): the engine has no family map inside this card's
    # allowed files — write the explicit sentinel, never invent a mapping.
    strategy_family = "unknown"
    record = {
        "type": "open",
        "client_order_id": str(getattr(order, "order_id", "") or ""),
        "account_id": _account_id(engine),
        "symbol": str(getattr(order, "symbol", "") or getattr(signal, "symbol", "") or ""),
        "timeframe": timeframe,
        "direction": _direction_str(signal),
        "strategy_id": str(strategy_id or getattr(signal, "strategy_id", "") or ""),
        "strategy_family": strategy_family,
        "entry_level": float(price) if price is not None else None,
        "placed_at": _utc_now_iso(),
        "broker_created_at": None,
        "signal_time": _iso_or_none(getattr(signal, "timestamp", None)),
    }
    try:
        _append_line(registry_path(engine, path=path), record)
        return True
    except Exception as exc:  # noqa: BLE001 — one warning line, nothing else
        logger.warning(
            "stale-order registry record failed (order %s): %s",
            record.get("client_order_id", ""),
            exc,
        )
        return False


def _broker_created_at(message: Any) -> Any:
    """Best-effort broker event timestamp from the execution event."""
    if message is None:
        return None
    if isinstance(message, dict):
        for key in ("utcTimestamp", "timestamp", "utc_timestamp"):
            if message.get(key) is not None:
                return message[key]
        return None
    for attr in ("utcTimestamp", "timestamp"):
        value = getattr(message, attr, None)
        if value is not None:
            return value
    return None


def _registry_has_close(path: Path, client_order_id: str) -> bool:
    """True when a close line for this client id already exists.

    Rework r1 (F1): idempotency probe for close_stale_order. A failed or
    partial read returns False (never raises) so the close line goes
    through rather than being lost.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(record, dict)
                    and record.get("type") == "close"
                    and str(record.get("client_order_id", "") or "")
                    == str(client_order_id or "")
                ):
                    return True
    except OSError:
        return False
    return False


def close_stale_order(
    engine: Any,
    client_order_id: str,
    status: Any,
    message: Any = None,
    *,
    path: Any = None,
) -> bool:
    """Append the closing record with its reason for a terminal state."""
    status_name = str(getattr(status, "name", status) or "").upper()
    reason = _TERMINAL_REASONS.get(status_name) or "unknown"
    line = {
        "type": "close",
        "client_order_id": str(client_order_id or ""),
        "reason": reason,
        "closed_at": _utc_now_iso(),
        "broker_created_at": _broker_created_at(message),
    }
    resolved = registry_path(engine, path=path)
    # Rework r1 (F1): idempotent close — the first close for a client id
    # wins; a repeat appends nothing. The read lives in its own guard,
    # separate from the append's, and can never block the close.
    try:
        if _registry_has_close(resolved, line["client_order_id"]):
            return False
    except Exception as read_err:  # noqa: BLE001 — failed read: let the close through
        logger.debug(
            "stale-order registry close-probe read failed (order %s): %s — "
            "letting the close line through",
            line.get("client_order_id", ""),
            read_err,
        )
    try:
        _append_line(resolved, line)
        return True
    except Exception as exc:  # noqa: BLE001 — one warning line, nothing else
        logger.warning(
            "stale-order registry close failed (order %s): %s",
            line.get("client_order_id", ""),
            exc,
        )
        return False


def maybe_close_stale_order(
    engine: Any,
    client_order_id: str,
    status: Any,
    message: Any = None,
    *,
    path: Any = None,
) -> bool:
    """Close the registry record only for terminal placement outcomes.

    Rework r1 (F3): the immediate verdict path calls this after the
    outcome is known. FILLED / REJECTED / CANCELLED / NOT_CONNECTED get
    a closing record; SENT, TIMEOUT and any unmapped status append
    nothing (SENT/TIMEOUT close later via the late-callback seam).
    """
    name = str(getattr(status, "name", status) or "").upper()
    if name not in _TERMINAL_REASONS:
        return False
    return close_stale_order(engine, client_order_id, status, message, path=path)


def rehydrate_stale_orders(engine: Any = None, *, path: Any = None) -> dict:
    """Rehydrate the registry on engine start.

    Returns ``{"open": [records], "closed": [client_order_ids]}`` where
    ``open`` holds only still-open records (a record whose id has a
    closing line is not returned).  A truncated/unreadable line is
    skipped and logged — this never raises.  A missing file returns
    empty without creating it.
    """
    resolved = registry_path(engine, path=path)
    if not resolved.exists():
        return {"open": [], "closed": []}
    open_records: list[dict] = []
    closed_ids: set[str] = set()
    with open(resolved, "r", encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    for index, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            logger.warning(
                "stale-order registry: skipping unreadable (possibly "
                "truncated) line %d in %s",
                index + 1,
                resolved,
            )
            continue
        if not isinstance(record, dict):
            continue
        client_order_id = str(record.get("client_order_id", "") or "")
        if record.get("type") == "close":
            closed_ids.add(client_order_id)
        else:
            open_records.append(record)
    still_open = [
        record
        for record in open_records
        if str(record.get("client_order_id", "") or "") not in closed_ids
    ]
    return {"open": still_open, "closed": sorted(closed_ids)}
