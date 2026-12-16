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

Rework r2 (Rin F1/F2):
- First-close-wins is enforced by a per-registry-file lock plus an
  in-memory set of closed registry keys — the close path does NO file
  read (the set is loaded once per process, the same pass rehydrate
  already does) and the append is queued on a single-thread writer, so
  the caller's thread spends only a lock acquisition (bounded at 2 s)
  and a set operation.
- Every record carries a stable ``registry_key`` minted at placement
  (``<intent_id or 'no-intent'>-<placed_at>-<8 hex>``); closes key on
  it, so an empty or later-changing broker order id cannot collide.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Card f1841553: the SDK protoc enums are PLAIN INTS (LIMIT = 2, no
# ``.name``), so ``getattr(order_type, 'name', order_type)`` returned
# "2" and the registry recorded nothing live. Reuse the adapter's
# existing wire-value map instead of keeping a second copy (no import
# cycle: broker_feed_adapter does not import stale_orders).
from .broker_feed_adapter import PROTO_ORDER_TYPE_NAMES  # noqa: E402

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

# Rework r2 (F1): per-registry-file concurrency control. One lock and
# one closed-key set per resolved path; the live system has exactly one
# registry file per engine process, so no pruning.
_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}
_CLOSED: dict[str, set[str]] = {}
_OPEN: dict[str, set[str]] = {}
_LOADED: set[str] = set()
_WRITER: ThreadPoolExecutor | None = None
_WRITER_LOCK = threading.Lock()
_LOCK_TIMEOUT_S = 2.0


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
    """Order-type discriminator (card f1841553).

    Resolves plain wire ints through the adapter's cTrader map first
    (this SDK's ``ProtoOAOrderType`` members are plain ints); enum-like
    objects (``.name``) and raw strings fall through unchanged. An
    unresolvable value resolves to its ``str()`` — never to LIMIT or
    MARKET — and never raises.
    """
    if isinstance(order_type, bool):
        return str(order_type).strip().upper()
    if isinstance(order_type, int):
        return PROTO_ORDER_TYPE_NAMES.get(order_type, str(order_type))
    name = getattr(order_type, "name", None)
    if name is None:
        try:
            return PROTO_ORDER_TYPE_NAMES.get(
                int(order_type), str(order_type).strip().upper()
            )
        except (TypeError, ValueError):
            return str(order_type).strip().upper()
    return str(name).strip().upper()


def _order_type_gate(order_type: Any, context: str) -> bool:
    """Placement gate (card f1841553 scope 2-3). True only for LIMIT.

    MARKET stays silent (scope 2). Any other value — resolvable
    (STOP, ...) or unresolvable (unknown int, None) — logs ONE warning
    naming the value and returns False: a non-MARKET order is never
    skipped silently.
    """
    name = _order_type_name(order_type)
    if name == "LIMIT":
        return True
    if name == "MARKET":
        return False
    logger.warning(
        "stale-order registry: %s: unresolved order type %r — record skipped",
        context,
        order_type,
    )
    return False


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


def _path_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        if key not in _CLOSED:
            _CLOSED[key] = set()
        return lock


def _closed_set(path: Path) -> set[str]:
    return _CLOSED.setdefault(str(path), set())


def _open_set(path: Path) -> set[str]:
    """Registry keys with a written OPEN record (rework r2 F2). Lets a
    close for an unknown key return False without any file read."""
    return _OPEN.setdefault(str(path), set())


def _writer_executor() -> ThreadPoolExecutor:
    """Single-thread writer: queued close appends never run on the
    caller's (callback) thread. Created lazily."""
    global _WRITER
    with _WRITER_LOCK:
        if _WRITER is None:
            _WRITER = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="stale-order-registry"
            )
        return _WRITER


def _scan_closed_into_set(resolved: Path, closed: set[str]) -> None:
    """One bounded pass over the file collecting close keys. Runs once
    per process per path, inside the per-path lock; an unreadable line
    is skipped, an unreadable file is logged and treated as empty."""
    if not resolved.exists():
        return
    try:
        with open(resolved, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("type") == "close":
                    closed.add(str(record.get("registry_key", "") or ""))
                    closed.add(str(record.get("client_order_id", "") or ""))
    except OSError as exc:
        logger.warning(
            "stale-order registry: closed-key scan of %s failed: %s — "
            "proceeding with in-memory tracking only",
            resolved,
            exc,
        )


def _append_line(path: Path, line: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, sort_keys=True, ensure_ascii=False) + "\n")


def stale_order_keys(engine: Any) -> dict:
    """The engine-instance map from ``id(order)`` to its registry key
    (rework r2 F2). Lives on the engine instance, never module-global,
    so tests can reset it."""
    keys = getattr(engine, "_stale_order_keys", None)
    if keys is None:
        keys = {}
        engine._stale_order_keys = keys
    return keys


def register_stale_order(
    engine: Any,
    order: Any,
    signal: Any,
    strategy_id: str,
    order_type: Any,
    *,
    intent_id: str | None = None,
    path: Any = None,
) -> str:
    """Mint the stable registry key, write the LIMIT record, and hold the
    key on the engine map (rework r2 F2).

    Returns the registry key on success, ``""`` when nothing was
    recorded (MARKET, or a failed write). Never raises.
    """
    if not _order_type_gate(order_type, "register_stale_order"):
        return ""
    placed_at = _utc_now_iso()
    registry_key = f"{intent_id or 'no-intent'}-{placed_at}-{uuid.uuid4().hex[:8]}"
    ok = record_stale_order_for_placement(
        engine,
        order,
        signal,
        strategy_id,
        order_type,
        path=path,
        registry_key=registry_key,
        placed_at=placed_at,
    )
    if ok:
        stale_order_keys(engine)[id(order)] = registry_key
        return registry_key
    return ""


def record_stale_order_for_placement(
    engine: Any,
    order: Any,
    signal: Any,
    strategy_id: str,
    order_type: Any,
    *,
    path: Any = None,
    intent_id: str | None = None,
    registry_key: str | None = None,
    placed_at: str | None = None,
) -> bool:
    """Write the one LIMIT-placement record; MARKET writes nothing.

    Synchronous append under the per-path lock (this path already runs
    after the order verdict and is not a callback). Returns True when a
    record was appended. A write failure is one warning line — it never
    propagates into the order path.
    """
    if not _order_type_gate(order_type, "record_stale_order_for_placement"):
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
    # Card d1e6ec34: the family comes from the roster via the engine's
    # per-label map (launcher-built, card a41fe19f). No second map, no
    # parsing of instance ids. When the roster does not know the label
    # (legacy path), the explicit sentinel stays.
    _fam_map = getattr(engine, "_strategy_families", None)
    strategy_family = "unknown"
    if isinstance(_fam_map, dict) and name:
        strategy_family = str(_fam_map.get(name) or "unknown")
    if placed_at is None:
        placed_at = _utc_now_iso()
    if not registry_key:
        # Rework r2 (F2): stable key minted at placement when the engine
        # did not pass one; the intent id keeps re-dispatches of the same
        # intent distinguishable, the 8 hex make same-second placements
        # distinct.
        registry_key = (
            f"{intent_id or 'no-intent'}-{placed_at}-{uuid.uuid4().hex[:8]}"
        )
    record = {
        "type": "open",
        "registry_key": str(registry_key),
        "client_order_id": str(getattr(order, "order_id", "") or ""),
        "account_id": _account_id(engine),
        "symbol": str(getattr(order, "symbol", "") or getattr(signal, "symbol", "") or ""),
        "timeframe": timeframe,
        "direction": _direction_str(signal),
        "strategy_id": str(strategy_id or getattr(signal, "strategy_id", "") or ""),
        "strategy_family": strategy_family,
        "entry_level": float(price) if price is not None else None,
        "placed_at": placed_at,
        "broker_created_at": None,
        # Card d1e6ec34: signal_time is the close time of the bar the
        # signal was computed on (signal.bar_close_time, threaded by the
        # engine call site). When it is unknown the record carries null
        # and ONE warning naming the instance — never wall-clock time;
        # signal.timestamp keeps its own meaning for its other readers.
        "signal_time": _iso_or_none(getattr(signal, "bar_close_time", None)),
    }
    if record["signal_time"] is None:
        logger.warning(
            "stale-order record: bar close time unknown for instance %s — signal_time null",
            record.get("strategy_id", ""),
        )
    resolved = registry_path(engine, path=path)
    lock = _path_lock(resolved)
    if not lock.acquire(timeout=_LOCK_TIMEOUT_S):
        logger.warning(
            "stale-order registry lock timeout (order %s) — record skipped",
            record.get("client_order_id", ""),
        )
        return False
    try:
        _append_line(resolved, record)
        _open_set(resolved).add(str(record["registry_key"]))
        return True
    except Exception as exc:  # noqa: BLE001 — one warning line, nothing else
        logger.warning(
            "stale-order registry record failed (order %s): %s",
            record.get("client_order_id", ""),
            exc,
        )
        return False
    finally:
        lock.release()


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


def close_stale_order(
    engine: Any,
    registry_key: str,
    status: Any,
    message: Any = None,
    *,
    client_order_id: str = "",
    path: Any = None,
    on_durable: Any = None,
) -> bool:
    """First-close-wins closing record for a terminal state.

    Rework r2 (F1): the caller's thread spends only a bounded lock
    acquisition and a set lookup — no file read. The append is queued on
    the single-thread writer; ``True`` means ACCEPTED, not written. A
    queued write failure logs one warning and releases the key for a
    later retry.
    """
    key = str(registry_key or "")
    if not key:
        return False
    resolved = registry_path(engine, path=path)
    lock = _path_lock(resolved)
    if not lock.acquire(timeout=_LOCK_TIMEOUT_S):
        logger.warning(
            "stale-order registry lock timeout (key %s) — close skipped", key
        )
        return False
    try:
        if str(resolved) not in _LOADED:
            # One load per process per path (the same pass rehydrate does);
            # steady-state closes after this are pure set lookups.
            _scan_closed_into_set(resolved, _closed_set(resolved))
            _LOADED.add(str(resolved))
        # Rework r2 (F2): a key with no OPEN record (unknown key, or the
        # record write failed) appends nothing.
        if key not in _open_set(resolved):
            return False
        closed = _closed_set(resolved)
        if key in closed:
            return False
        closed.add(key)
        _open_set(resolved).discard(key)
    finally:
        lock.release()
    status_name = str(getattr(status, "name", status) or "").upper()
    line = {
        "type": "close",
        "registry_key": key,
        "client_order_id": str(client_order_id or ""),
        "reason": _TERMINAL_REASONS.get(status_name) or "unknown",
        "closed_at": _utc_now_iso(),
        "broker_created_at": _broker_created_at(message),
    }

    def _write_job() -> None:
        try:
            _append_line(resolved, line)
        except Exception as exc:  # noqa: BLE001 — one warning line, release key
            logger.warning(
                "stale-order registry close write failed (key %s): %s — "
                "key released for retry",
                key,
                exc,
            )
            job_lock = _path_lock(resolved)
            if job_lock.acquire(timeout=_LOCK_TIMEOUT_S):
                try:
                    _closed_set(resolved).discard(key)
                    _open_set(resolved).add(key)  # record still open
                finally:
                    job_lock.release()
            return
        # Rework r3 (F1): the module owns the key until the line is
        # durable — the caller's cleanup runs only after a successful
        # append, inside its own guard.
        if on_durable is not None:
            try:
                on_durable()
            except Exception as exc:  # noqa: BLE001 — one warning line
                logger.warning(
                    "stale-order registry on_durable callback failed (key %s): %s",
                    key,
                    exc,
                )

    _writer_executor().submit(_write_job)
    return True


def maybe_close_stale_order(
    engine: Any,
    registry_key: str,
    status: Any,
    message: Any = None,
    *,
    client_order_id: str = "",
    path: Any = None,
    on_durable: Any = None,
) -> bool:
    """Close the registry record only for terminal placement outcomes.

    FILLED / REJECTED / CANCELLED / NOT_CONNECTED get a closing record;
    SENT, TIMEOUT and any unmapped status append nothing (SENT/TIMEOUT
    close later via the late-callback seam).
    """
    key = str(registry_key or "")
    if not key:
        return False
    name = str(getattr(status, "name", status) or "").upper()
    if name not in _TERMINAL_REASONS:
        return False
    return close_stale_order(
        engine,
        key,
        status,
        message,
        client_order_id=client_order_id,
        path=path,
        on_durable=on_durable,
    )


def rehydrate_stale_orders(engine: Any = None, *, path: Any = None) -> dict:
    """Rehydrate the registry on engine start.

    Returns ``{"open": [records], "closed": [keys/ids]}`` where ``open``
    holds only still-open records. Also populates the in-memory closed
    set (rework r2 F1) so the first close after a start needs no file
    read. A truncated/unreadable line is skipped and logged — this
    never raises. A missing file returns empty without creating it.
    """
    resolved = registry_path(engine, path=path)
    if not resolved.exists():
        return {"open": [], "closed": []}
    open_records: list[dict] = []
    closed_keys: set[str] = set()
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
        if record.get("type") == "close":
            closed_keys.add(str(record.get("registry_key", "") or ""))
            closed_keys.add(str(record.get("client_order_id", "") or ""))
        else:
            open_records.append(record)
    still_open = [
        record
        for record in open_records
        if str(record.get("registry_key", "") or "") not in closed_keys
        and str(record.get("client_order_id", "") or "") not in closed_keys
    ]
    lock = _path_lock(resolved)
    acquired = lock.acquire(timeout=_LOCK_TIMEOUT_S)
    try:
        _closed_set(resolved).update(k for k in closed_keys if k)
        _open_set(resolved).update(
            str(r.get("registry_key", "") or "")
            for r in open_records
            if r.get("registry_key", "")
        )
        _LOADED.add(str(resolved))
    finally:
        if acquired:
            lock.release()
    return {"open": still_open, "closed": sorted(k for k in closed_keys if k)}


def list_open_stale_records(path: Any) -> list[dict]:
    """Card a41fe19f: READ-ONLY scan of a registry file listing open records.

    Open means: the ``registry_key`` has an OPEN line and NO close line in
    the same file. Pure file read: no lock, no write, no in-memory state
    change, never calls ``rehydrate_stale_orders``. Returns records in
    file order (first open line wins per key). A blank or unparseable
    line (e.g. a truncated last line) is skipped without raising; an
    unreadable file logs one warning and returns [].
    """
    resolved = Path(path)
    if not resolved.exists():
        return []
    opens: dict[str, dict] = {}
    closed: set[str] = set()
    try:
        with open(resolved, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                key = str(record.get("registry_key", "") or "")
                if not key:
                    continue
                rtype = record.get("type")
                if rtype == "close":
                    closed.add(key)
                elif rtype == "open" and key not in opens and key not in closed:
                    opens[key] = record
    except OSError as exc:
        logger.warning(
            "stale-order registry read of %s failed: %s — treated as empty",
            resolved,
            exc,
        )
        return []
    return [rec for key, rec in opens.items() if key not in closed]
