"""Card a41fe19f (stale-order check 2/3): the pure fail-to-keep decision.

The table (spec section 5 + the added ``no_broker_id`` row), in precedence
order, as a pure function: no I/O, no broker call, no mode. Later
milestones add the family registry, the signal check and the hourly pass.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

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
        signal = check.get("signal")
        symbol_matched = bool(check.get("symbol_matched"))
        if (
            signal is not None
            and symbol_matched
            and _norm_direction(getattr(signal, "direction", None)) == _norm_direction(facts.get("direction"))
        ):
            return ("keep", "signal_valid")  # row 10
        base = ("cancel", "signal_invalid")  # row 11
    if base[0] == "cancel" and cancel_ok is False:
        return ("leave", "cancel_unconfirmed")  # row 12
    return base
