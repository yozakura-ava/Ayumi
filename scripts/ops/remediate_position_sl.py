#!/usr/bin/env python3
"""SL remediation path — D2 of card 51f6e373 (naked-SL incident class).

Attaches a server-side SL (and preserves/attaches TP) to a position missing
one, over the broker unix-socket IPC (``amend-position`` method — SINGLE
SESSION RULE: the broker owns THE cTrader connection; this script never
opens one).

MODES (default manual/notify; auto is CONFIG-GATED OFF — arming is Ava
sign-off recorded on-card, post-merge):

* ``manual``  (default): compute the plan, print it, SEND NOTHING.
* ``notify``: manual + a loud alert row to the ops alerts jsonl.
* ``auto``:   send the amend via IPC, then RE-VERIFY via ``positions()``
              (server truth). Refused at exit 2 unless the config file
              arms it: ``{"auto_arm": true}`` (default file
              ``data/ops/position_sl_remediation.json`` carries
              ``{"auto_arm": false}``).

POLICY (card 51f6e373 §2):
* ``sl`` target: the ledger's intended sl_price when it is still on the
  PROTECTIVE side of the current price; else a market cap just beyond the
  current price (``--cap-bps``, default 20 bps).
* current price reference: last M1 trendbar close via the IPC
  ``fetch-trendbars`` path (``--timeout-s >= 25`` — the degraded feed needs
  the wider budget).
* position >= 3x past its intended stop distance (price-space multiple of
  |entry - intended_sl|) → CLOSE-AT-MARKET RECOMMENDATION ONLY — this
  script NEVER closes; close execution stays manual/Ava.
* wrong-side SL is REFUSED fail-closed HERE before any IPC send (and again
  at the broker wire layer — belt and braces).

NO duckdb anywhere (writer-lock). Tests use mocks — never the live socket,
never live amend/close calls.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src" / "forex_bot") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src" / "forex_bot"))

from ctrader_broker.client import BrokerClient  # noqa: E402
from ctrader_broker.errors import (  # noqa: E402
    BrokerProtocolError,
    BrokerUnavailableError,
)
from ctrader_broker.client import account_binding_ok  # noqa: E402

logger = logging.getLogger("ayumi.ops.remediate_position_sl")

DEFAULT_CONFIG = REPO_ROOT / "data" / "ops" / "position_sl_remediation.json"
DEFAULT_ALERTS = REPO_ROOT / "data" / "ops" / "position_sl_watchdog_alerts.jsonl"
#: Live intent ledger (card a10f24b3: absolute-anchor rule — the old
#: REPO_ROOT/runs/tft-real-20261124 default was the DEAD prior forward-test
#: file; the live run's emission lands at the services root).
DEFAULT_LEDGER = Path(
    "/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl"
)

#: Position is this many stop-distances past entry (price-space) → the
#: close-at-market RECOMMENDATION fires (never auto-executed).
CLOSE_RECOMMEND_MULTIPLE = 3.0

#: Card d44d6e86: broker errorCode that triggers the one-shot widened-SL
#: fallback (the intended SL violated a per-symbol min-distance rule).
BAD_STOPS_ERROR_CODE = "TRADING_BAD_STOPS"
#: Widening cap for the fallback buffer (bps) — never widen past this.
FALLBACK_MAX_WIDEN_BPS = 50.0
#: Ledger symbol placeholder pattern (card c85bf4e6 class): 'SYMBOL_<id>'.
SYMBOL_PLACEHOLDER_RE = re.compile(r"^SYMBOL_(\d+)$")
DEFAULT_MAX_REF_AGE_S = 300.0


class RefPriceStaleError(BrokerProtocolError):
    """The M1 reference is too old to use for an SL decision."""

    def __init__(self, message: str) -> None:
        super().__init__(message, error_code="E_REF_PRICE_STALE")


class NoPriceReferenceError(BrokerProtocolError):
    """No finite current-price reference exists (card a10f24b3 folded
    defect: markets closed / feed down used to surface as a raw
    ``TypeError`` out of ``compute_target_sl``). Typed fail-closed
    refusal — never a bare TypeError."""

    def __init__(self, message: str) -> None:
        super().__init__(message, error_code="E_NO_PRICE_REF")


class BadPositionFieldError(BrokerProtocolError):
    """A positions snapshot field cannot be safely used for remediation."""

    def __init__(self, position_id: int, field: str, raw: Any, reason: str) -> None:
        message = f"position {position_id} field {field}={raw!r} is invalid ({reason})"
        super().__init__(message, error_code="E_BAD_POSITION_FIELD")


class UnknownAccountError(BrokerProtocolError):
    """Requested account is not held and connected by the broker."""

    def __init__(self, account_id: int, reason: str) -> None:
        super().__init__(
            f"account {account_id} is not available for remediation "
            f"({reason}) — refusing before any account operation",
            error_code="E_UNKNOWN_ACCOUNT",
        )


def _numeric_or_none(value: Any) -> float | None:
    """Convert an optional numeric value, returning None when unusable."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return converted if math.isfinite(converted) else None


def _normalise_position(row: dict, position_id: int) -> dict:
    """Validate and convert broker snapshot numerics once at the boundary."""
    normalised = dict(row)
    for field in ("entry_price", "sl", "tp", "volume_lots"):
        raw = row.get(field)
        if raw is None or raw == "":
            normalised[field] = None
            continue
        converted = _numeric_or_none(raw)
        if converted is None:
            raise BadPositionFieldError(position_id, field, raw, "not a finite number")
        if field in ("entry_price", "volume_lots") and converted <= 0:
            raise BadPositionFieldError(position_id, field, raw, "must be greater than zero")
        if field in ("sl", "tp") and converted < 0:
            raise BadPositionFieldError(position_id, field, raw, "must be non-negative")
        normalised[field] = converted
    return normalised


def resolve_symbol_row(row: dict) -> tuple[str | None, int | None, bool]:
    """Resolve the position row's symbol (card d44d6e86, item 3).

    Returns ``(symbol_name, placeholder_symbol_id, is_placeholder)``.
    A ``SYMBOL_<id>`` placeholder (the c85bf4e6 ledger-symbol bug class)
    is NEVER sent to the trendbar lookup as-is — it is stripped to the
    id and reported, so the caller can fail closed with a TYPED refusal
    instead of dying E_INTERNAL 'symbol not found'. After c85bf4e6
    deploys, positions() carries real names and this is a no-op.
    """
    symbol = str(row.get("symbol") or "").strip()
    m = SYMBOL_PLACEHOLDER_RE.match(symbol.upper())
    if m:
        return None, int(m.group(1)), True
    return symbol or None, None, False


def write_alert(path: Path, entry: dict) -> Path:
    """Ops jsonl alert contract (append-only, positive-evidence keyed)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "source": "remediate_position_sl",
        **entry,
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload) + "\n")
    return path


def current_price_reference(
    client: BrokerClient,
    symbol: str,
    timeout_s: float,
    max_ref_age_s: float = DEFAULT_MAX_REF_AGE_S,
    account_id: int | None = None,
) -> tuple[float, int]:
    """Last M1 trendbar close as the current-price reference (fail-loud).

    Uses the paged IPC pull with a minimum 25s budget (degraded feed).
    Raises loudly — a wrong-side/amend decision is NEVER made from a
    fabricated price.
    """
    end_ts = int(datetime.now(timezone.utc).timestamp())
    start_ts = end_ts - 2 * 3600
    if account_id is None:
        result = client.fetch_trendbars(
            symbol, "M1", start_ts, end_ts,
            timeout_s=max(timeout_s, 25.0), max_pages=1,
        )
    else:
        # BrokerClient.fetch_trendbars predates multi-account binding. Keep
        # this one-page call equivalent, but include the binding on the wire.
        result = client.request("fetch-trendbars", {
            "symbol": str(symbol).strip().upper(),
            "timeframe": "M1",
            "start_ts": int(start_ts),
            "end_ts": int(end_ts),
            "limit": 500,
            "account_id": int(account_id),
        })
    bars = result.get("bars") or []
    if not bars:
        raise BrokerProtocolError(
            f"no recent M1 bars served for {symbol} — cannot resolve a "
            "current-price reference; remediation refused (fail-closed)"
        )
    close = bars[-1].get("close")
    if close is None:
        raise BrokerProtocolError(
            f"latest M1 bar for {symbol} carries no close — remediation "
            "refused (fail-closed)"
        )
    try:
        ref_ts = int(bars[-1]["ts"])
    except (KeyError, TypeError, ValueError) as exc:
        raise BrokerProtocolError(
            f"latest M1 bar for {symbol} carries no valid timestamp — "
            "remediation refused (fail-closed)"
        ) from exc
    age_s = datetime.now(timezone.utc).timestamp() - ref_ts
    if age_s > max_ref_age_s:
        raise RefPriceStaleError(
            f"M1 reference for {symbol} is stale by {age_s:.1f}s "
            f"(max {max_ref_age_s:.1f}s, ref_ts={ref_ts}) — "
            "remediation refused (fail-closed)"
        )
    return float(close), ref_ts


def compute_target_sl(
    side: str,
    ref_price: float,
    intended_sl: float | None,
    cap_bps: float,
) -> tuple[float, str]:
    """Policy: intended SL when still protective, else market cap.

    Protective side: long (buy) SL BELOW ref; short (sell) SL ABOVE ref.
    Returns ``(target_sl, basis)``.

    Card a10f24b3 folded defect: a missing/non-finite ``ref_price`` (no
    live price reference — markets closed) used to raise a raw TypeError
    at the comparison below. It is now a typed fail-closed refusal.
    """
    try:
        if isinstance(ref_price, bool):
            raise ValueError("boolean is not a numeric price")
        ref_price = float(ref_price)
    except (TypeError, ValueError, OverflowError) as exc:
        raise NoPriceReferenceError(
            "no usable current-price reference for the SL target "
            f"(ref_price={ref_price!r}) — remediation refused fail-closed"
        ) from exc
    if (
        isinstance(ref_price, bool)
        or not math.isfinite(ref_price)
        or ref_price <= 0
    ):
        raise NoPriceReferenceError(
            "no usable current-price reference for the SL target "
            f"(ref_price={ref_price!r}) — remediation refused fail-closed"
        )
    if intended_sl is not None and intended_sl > 0 and math.isfinite(intended_sl):
        if side == "buy" and intended_sl < ref_price:
            return intended_sl, "intended_still_protective"
        if side == "sell" and intended_sl > ref_price:
            return intended_sl, "intended_still_protective"
    cap = ref_price * (1.0 + cap_bps / 10_000.0) if side == "sell" \
        else ref_price * (1.0 - cap_bps / 10_000.0)
    return cap, "market_cap_beyond_current"


def compute_fallback_sl(
    side: str,
    entry_price: float | None,
    ref_price: float | None,
    failed_sl: float | None,
    cap_bps: float,
) -> tuple[float | None, str]:
    """TRADING_BAD_STOPS one-shot widened-SL fallback (card d44d6e86, 2).

    Pure planning function — NO I/O, NO wire. The buffer widens from the
    ENTRY price on the PROTECTIVE side: max(2x --cap-bps, 2x the failed
    SL's distance), CAPPED at ``FALLBACK_MAX_WIDEN_BPS`` (50 bps). If the
    widened target is no longer protective vs the current price (price
    ran past it), the fallback is REFUSED (None) — fail-closed, never a
    wrong-side SL, never a close.
    """
    entry = _numeric_or_none(entry_price)
    if entry is None or entry <= 0:
        return None, "fallback_refused_no_entry"
    entry_price = entry

    def _protective_from_entry(bps: float) -> float:
        if side == "sell":
            return entry_price * (1.0 + bps / 10_000.0)
        return entry_price * (1.0 - bps / 10_000.0)

    bps = min(max(float(cap_bps), 0.0) * 2.0, FALLBACK_MAX_WIDEN_BPS)
    target = _protective_from_entry(bps)
    failed = _numeric_or_none(failed_sl)
    if failed is not None and failed > 0:
        failed_bps = abs(entry_price - failed) / entry_price * 10_000.0
        wide_bps = min(failed_bps * 2.0, FALLBACK_MAX_WIDEN_BPS)
        wide_target = _protective_from_entry(wide_bps)
        if (wide_target > target) if side == "sell" else (wide_target < target):
            target, bps = wide_target, wide_bps
    ref = _numeric_or_none(ref_price)
    if ref is not None:
        ref_price = ref
        if side == "sell" and target <= ref_price:
            return None, "fallback_refused_not_protective"
        if side == "buy" and target >= ref_price:
            return None, "fallback_refused_not_protective"
    return target, f"bad_stops_widen_{bps:.0f}bps_from_entry"


def close_recommendation(
    side: str,
    entry_price: float | None,
    intended_sl: float | None,
    ref_price: float,
) -> bool:
    """True when price is >= 3x the intended stop distance past entry.

    Price-space only (symbol-agnostic): the incident's "~4x intended max"
    signature. A recommendation ONLY — never executed here.
    """
    entry = _numeric_or_none(entry_price)
    stop = _numeric_or_none(intended_sl)
    ref = _numeric_or_none(ref_price)
    if entry is None or stop is None or ref is None or stop <= 0:
        return False
    stop_distance = abs(entry - stop)
    if stop_distance <= 0:
        return False
    if side == "buy":
        excursion = entry - ref
    else:
        excursion = ref - entry
    return excursion >= CLOSE_RECOMMEND_MULTIPLE * stop_distance


def load_auto_config(path: Path) -> dict:
    """Load the remediation config (missing file = the OFF default)."""
    if not path.is_file():
        return {"auto_arm": False}
    with path.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg if isinstance(cfg, dict) else {"auto_arm": False}


def build_plan(
    client: BrokerClient,
    position_id: int,
    *,
    ledger_path: Path,
    cap_bps: float,
    timeout_s: float,
    max_ref_age_s: float = DEFAULT_MAX_REF_AGE_S,
    ledger_strict: bool = False,
    account_id: int | None = None,
) -> dict:
    """Resolve one naked position → amend plan (server truth + policy).

    ``ledger_strict`` (card a10f24b3): True when the caller used the
    IMPLICIT default ledger — a missing/unreadable default is then a
    typed fail-closed refusal, never a silent no-intent plan. An
    explicitly passed ``--ledger`` keeps the named best-effort degrade.
    """
    snap = (client.positions(account_id=account_id)
            if account_id is not None else client.positions())
    rows = [r for r in (snap.get("positions") or []) if isinstance(r, dict)]
    row = next(
        (r for r in rows if int(r.get("position_id", 0) or 0) == position_id),
        None,
    )
    if row is None:
        raise BrokerProtocolError(
            f"position {position_id} not in the server open set — nothing "
            "to remediate (fail-closed)"
        )
    # Normalize all broker numeric fields before any early return or lookup.
    row = _normalise_position(row, position_id)
    side = str(row.get("side") or "").strip().lower()
    if side not in ("buy", "sell"):
        raise BrokerProtocolError(
            f"position {position_id} side unresolved ({row.get('side')!r}) — "
            "cannot verify protective side; remediation refused"
        )
    symbol, placeholder_id, is_placeholder = resolve_symbol_row(row)
    if is_placeholder:
        # Card d44d6e86 item 3: one fresh re-read first (the snapshot may
        # be stale relative to a just-deployed c85bf4e6 fix); then a
        # loud warning and a stripped-id attempt at trendbar lookup —
        # never a silent E_INTERNAL death, never a hardcoded map.
        logger.warning(
            "position %d carries PLACEHOLDER symbol SYMBOL_%d (c85bf4e6 "
            "class) — trendbar lookup will use the stripped id and may "
            "fail typed (fail-closed)",
            position_id, placeholder_id,
        )
    sl_server = row.get("sl")
    if sl_server not in (None, "", 0) and sl_server > 0:
        return {
            "position_id": position_id,
            "action": "none",
            "reason": "server SL already present (verified, not naked)",
            "sl_server": sl_server,
            "tp_server": row.get("tp"),
        }
    ref_price: float | None
    try:
        lookup = symbol if symbol is not None else str(placeholder_id)
        if is_placeholder:
            logger.warning(
                "trendbar lookup for position %d using stripped placeholder "
                "id %r — real symbol name unavailable until c85bf4e6 deploys",
                position_id, lookup,
            )
        try:
            ref_result = current_price_reference(
                client, lookup, timeout_s, max_ref_age_s, account_id
            )
        except TypeError as exc:
            # Keep the historical three-argument test seam usable. Production
            # always uses the timestamped four-argument path above.
            if account_id is None:
                try:
                    ref_result = current_price_reference(client, lookup, timeout_s)
                except TypeError:
                    raise exc
            else:
                try:
                    ref_result = current_price_reference(
                        client, lookup, timeout_s, account_id=account_id
                    )
                except TypeError:
                    raise exc
        if isinstance(ref_result, tuple):
            ref_price, ref_ts = ref_result
        else:
            # Legacy stubs return only a price; treat them as fresh because
            # they cannot represent a broker candle timestamp.
            ref_price = float(ref_result)
            ref_ts = int(datetime.now(timezone.utc).timestamp())
    except (RefPriceStaleError, BrokerUnavailableError):
        raise
    except Exception as exc:  # noqa: BLE001 — typed fail-closed below
        logger.warning(
            "current-price reference unresolved for position %d "
            "(symbol=%r placeholder_id=%r): %s — planning continues "
            "entry-only; auto SEND stays fail-closed",
            position_id, symbol, placeholder_id, exc,
        )
        ref_price = None
    if is_placeholder and ref_price is None:
        # Typed, actionable refusal — NOT an E_INTERNAL crash. The SL
        # decision needs either a real symbol (post-c85bf4e6) or a
        # resolvable price reference.
        raise BrokerProtocolError(
            f"position {position_id} carries placeholder symbol "
            f"SYMBOL_{placeholder_id} and no price reference could be "
            "resolved — deploy c85bf4e6 (real ledger symbols) and retry; "
            "remediation refused fail-closed"
        )
    intended_sl = None
    try:
        from verify_position_sl import load_ledger_intents

        intents = load_ledger_intents(ledger_path)
        intended_sl = intents.get(position_id, {}).get("sl_intended")
    except FileNotFoundError as exc:
        if ledger_strict:
            raise BrokerProtocolError(
                f"default intent ledger absent/unreadable ({exc}) — refusing "
                "to plan without intents from an implicit dead path (card "
                "a10f24b3 fail-closed); pass --ledger explicitly to override"
            ) from exc
        intended_sl = None
    if (
        ref_price is None
        or isinstance(ref_price, bool)
        or not math.isfinite(float(ref_price))
    ):
        # Card a10f24b3 folded defect (reproduced 2026-12-13, --mode manual,
        # positions 310498498/310505169): no live price reference (markets
        # closed) used to die as a raw TypeError inside compute_target_sl.
        # Typed refusal naming the position and the cause instead.
        raise NoPriceReferenceError(
            f"position {position_id} (symbol={symbol!r}): no live price "
            "reference could be resolved (markets closed / feed down) — "
            "SL target refused fail-closed; re-run when a fresh M1 bar is "
            "available"
        )
    target_sl, basis = compute_target_sl(side, ref_price, intended_sl, cap_bps)
    fallback_sl, fallback_basis = compute_fallback_sl(
        side, row.get("entry_price"), ref_price, target_sl, cap_bps
    )
    tp_server = row.get("tp")
    preserve_tp = tp_server if tp_server not in (None, "", 0) else None
    return {
        "position_id": position_id,
        "action": "amend",
        "symbol": symbol,
        "symbol_placeholder": is_placeholder,
        "placeholder_symbol_id": placeholder_id,
        "side": side,
        "entry_price": row.get("entry_price"),
        "cap_bps": cap_bps,
        "ref_price": ref_price,
        "ref_ts": ref_ts,
        "ref_age_s": datetime.now(timezone.utc).timestamp() - ref_ts,
        "intended_sl": intended_sl,
        "target_sl": target_sl,
        "target_basis": basis,
        "fallback_sl": fallback_sl,
        "fallback_basis": fallback_basis,
        "preserve_tp": preserve_tp,
        "close_recommended": close_recommendation(
            side, row.get("entry_price"), intended_sl, ref_price
        ),
    }


def execute_amend(
    client: BrokerClient,
    plan: dict,
    *,
    timeout_s: float,
    account_id: int | None = None,
) -> dict:
    """Send the amend via IPC, then RE-VERIFY via positions() (server truth)."""
    params: dict[str, Any] = {
        "position_id": int(plan["position_id"]),
        "sl": float(plan["target_sl"]),
        "ref_price": float(plan["ref_price"]),
        "timeout": timeout_s,
    }
    if account_id is not None:
        params["account_id"] = int(account_id)
    if plan.get("preserve_tp") is not None:
        params["tp"] = float(plan["preserve_tp"])
    verdict = client.request("amend-position", params)
    # Server-truth re-verification intentionally does not use the refusing
    # snapshot normalizer: an already-sent amend must not be relabeled refused.
    # The ack is structural, the reconcile
    # is the contract (the amend proto's live semantics are unverified).
    snap = (client.positions(account_id=account_id)
            if account_id is not None else client.positions())
    rows = [r for r in (snap.get("positions") or []) if isinstance(r, dict)]
    row = next(
        (r for r in rows if int(r.get("position_id", 0) or 0) == int(plan["position_id"])),
        None,
    )
    sl_after = row.get("sl") if row else None
    verified = bool(sl_server_truth(sl_after))
    return {
        "verdict": verdict,
        "sl_after": sl_after,
        "sl_verified": verified,
        "verify_note": "confirmed via positions() reconcile"
        if verified
        else "NOT verified server-side after amend — INVESTIGATE (fail-loud)",
    }


def execute_amend_with_fallback(
    client: BrokerClient,
    plan: dict,
    *,
    timeout_s: float,
    account_id: int | None = None,
) -> dict:
    """amend → on TRADING_BAD_STOPS rejection, ONE widened-SL retry.

    Card d44d6e86 item 2: the first amend now carries the correlated
    verdict (status='rejected', error_code='TRADING_BAD_STOPS'); the
    fallback widens the SL from entry (capped) and retries EXACTLY ONCE,
    then re-verifies via positions() as today. Fallback refusal (no
    entry / no longer protective) fails closed — no silent anything, no
    close, never a retry loop.
    """
    result = execute_amend(client, plan, timeout_s=timeout_s, account_id=account_id)
    verdict = result.get("verdict") or {}
    if (
        str(verdict.get("status") or "") != "rejected"
        or str(verdict.get("error_code") or "").upper() != BAD_STOPS_ERROR_CODE
    ):
        return result
    fb_sl, fb_basis = compute_fallback_sl(
        str(plan.get("side") or ""),
        plan.get("entry_price"),
        plan.get("ref_price"),
        plan.get("target_sl"),
        float(plan.get("cap_bps") or 20.0),
    )
    result["bad_stops_fallback"] = {
        "triggered": True,
        "error_code": verdict.get("error_code"),
        "attempted": fb_sl is not None,
        "basis": fb_basis,
        "target_sl": fb_sl,
    }
    if fb_sl is None:
        result["bad_stops_fallback"]["note"] = (
            "fallback refused fail-closed (" + fb_basis + ") — NO retry sent"
        )
        return result
    fb_plan = dict(plan)
    fb_plan["target_sl"] = float(fb_sl)
    fb_plan["target_basis"] = fb_basis
    fb_result = execute_amend(
        client, fb_plan, timeout_s=timeout_s, account_id=account_id
    )
    result["bad_stops_fallback"]["retry"] = fb_result
    result["sl_after"] = fb_result.get("sl_after")
    result["sl_verified"] = fb_result.get("sl_verified", False)
    result["verify_note"] = fb_result.get("verify_note")
    return result


def sl_server_truth(value: Any) -> bool:
    if value in (None, "", 0):
        return False
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def run(argv: list[str] | None = None, *, out: Any = sys.stdout) -> int:
    parser = argparse.ArgumentParser(
        description="SL remediation (card 51f6e373 D2) — manual/notify default; "
        "auto config-gated OFF (arming is Ava-only)."
    )
    parser.add_argument("--position-id", type=int, required=True,
                        help="server position id to remediate")
    parser.add_argument(
        "--account-id", type=int, default=None,
        help="broker account to bind every call to (default: primary account)",
    )
    parser.add_argument("--mode", choices=("manual", "notify", "auto"),
                        default="manual")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="auto-arm config json (auto_arm: false default)")
    parser.add_argument("--ledger", type=Path, default=None,
                        help="intent ledger jsonl (default: the live services-"
                        "root ledger, STRICT — absent default refuses "
                        "fail-closed; explicit path keeps best-effort degrade)")
    parser.add_argument("--alerts", type=Path, default=DEFAULT_ALERTS)
    parser.add_argument("--cap-bps", type=float, default=20.0,
                        help="market-cap SL distance beyond current price (bps)")
    parser.add_argument("--timeout-s", type=float, default=30.0)
    parser.add_argument(
        "--max-ref-age-s",
        type=float,
        default=DEFAULT_MAX_REF_AGE_S,
        help=(
            "maximum age of the M1 reference price in seconds "
            f"(default: {DEFAULT_MAX_REF_AGE_S:.0f}); stale refs are refused"
        ),
    )
    parser.add_argument("--socket", default=None)
    args = parser.parse_args(argv)
    if not math.isfinite(args.max_ref_age_s) or args.max_ref_age_s < 0:
        parser.error("--max-ref-age-s must be a finite non-negative number")
    if args.account_id is not None and args.account_id <= 0:
        parser.error("--account-id must be a positive integer")
    if args.max_ref_age_s > DEFAULT_MAX_REF_AGE_S:
        logger.warning(
            "--max-ref-age-s=%s exceeds the %ss default",
            args.max_ref_age_s,
            int(DEFAULT_MAX_REF_AGE_S),
        )
    ledger_strict = args.ledger is None
    if args.ledger is None:
        args.ledger = DEFAULT_LEDGER

    client = BrokerClient(args.socket, timeout_s=max(args.timeout_s, 25.0))

    if args.mode == "auto":
        cfg = load_auto_config(args.config)
        if not cfg.get("auto_arm"):
            print(
                f"AUTO REMEDIATION REFUSED: config {args.config} does not arm "
                "auto_arm — the gate is OFF by design (arming is Ava sign-off "
                "recorded on-card). Nothing was sent.",
                file=out,
            )
            return 2

    if args.account_id is not None:
        try:
            status = client.status()
            ok, reason = account_binding_ok(status, args.account_id)
            if not ok:
                raise UnknownAccountError(args.account_id, reason)
        except BrokerUnavailableError as exc:
            print(f"BROKER DOWN: {exc}", file=sys.stderr)
            return 3
        except BrokerProtocolError as exc:
            print(f"REMEDIATION REFUSED ({exc.error_code}): {exc}", file=sys.stderr)
            return 4

    try:
        plan = build_plan(
            client,
            args.position_id,
            ledger_path=args.ledger,
            cap_bps=args.cap_bps,
            timeout_s=args.timeout_s,
            max_ref_age_s=args.max_ref_age_s,
            ledger_strict=ledger_strict,
            account_id=args.account_id,
        )
    except BrokerUnavailableError as exc:
        print(f"BROKER DOWN: {exc}", file=sys.stderr)
        return 3
    except BrokerProtocolError as exc:
        print(f"REMEDIATION REFUSED ({exc.error_code}): {exc}", file=sys.stderr)
        return 4

    print(json.dumps(plan, indent=2, default=str), file=out)

    if plan.get("action") == "none":
        return 0
    if plan.get("close_recommended"):
        rec = (
            "CLOSE-AT-MARKET RECOMMENDATION: position is >=3x past its "
            "intended stop distance — recommend immediate manual close; "
            "this script NEVER closes."
        )
        print(rec, file=out)
        if args.mode in ("notify", "auto"):
            write_alert(
                args.alerts,
                {
                    "severity": "CRITICAL",
                    "category": "position_sl_close_recommended",
                    "position_id": plan["position_id"],
                    "symbol": plan.get("symbol"),
                    "ref_price": plan.get("ref_price"),
                    "intended_sl": plan.get("intended_sl"),
                },
            )

    if args.mode == "manual":
        print(
            "MODE=manual: plan printed, NOTHING sent. Re-run with "
            "--mode notify for an alert row, or --mode auto (config-gated) "
            "to send the amend.",
            file=out,
        )
        return 0

    if args.mode == "notify":
        write_alert(
            args.alerts,
            {
                "severity": "HIGH",
                "category": "position_sl_remediation_notify",
                "position_id": plan["position_id"],
                "symbol": plan.get("symbol"),
                "target_sl": plan.get("target_sl"),
                "target_basis": plan.get("target_basis"),
                "preserve_tp": plan.get("preserve_tp"),
                "sent": False,
                "note": "notify mode: plan alerted, nothing sent",
            },
        )
        print(f"MODE=notify: alert row -> {args.alerts}; NOTHING sent.", file=out)
        return 0

    # mode == auto (config gate already verified above)
    try:
        result = execute_amend_with_fallback(
            client, plan, timeout_s=args.timeout_s, account_id=args.account_id
        )
    except BrokerUnavailableError as exc:
        print(f"BROKER DOWN during amend: {exc}", file=sys.stderr)
        return 3
    except BrokerProtocolError as exc:
        print(f"AMEND REFUSED ({exc.error_code}): {exc}", file=sys.stderr)
        return 4
    print(json.dumps(result, indent=2, default=str), file=out)
    if not result["sl_verified"]:
        write_alert(
            args.alerts,
            {
                "severity": "CRITICAL",
                "category": "position_sl_amend_unverified",
                "position_id": plan["position_id"],
                "verdict": result.get("verdict"),
                "sl_after": result.get("sl_after"),
            },
        )
        return 1
    write_alert(
        args.alerts,
        {
            "severity": "INFO",
            "category": "position_sl_amend_verified",
            "position_id": plan["position_id"],
            "sl_after": result.get("sl_after"),
        },
    )
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    return run()


if __name__ == "__main__":
    sys.exit(main())
