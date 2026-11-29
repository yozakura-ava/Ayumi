#!/usr/bin/env python3
"""Close ONE open broker position via the broker IPC socket (ops tool).

Card 0b27abc1: broker-socket ONLY — this script NEVER opens a cTrader
session and never imports the adapter's direct-connect feed/API client
classes (RULE #1; the broker owns THE connection). Flow:

    BrokerClient.positions()  → verify the position exists (+ volume)
    BrokerFeedClient.send_order({action: close, position_id, volume_lots})
    poll positions() until the position_id disappears (--wait-seconds bound)

Usage:
    PYTHONPATH=src/forex_bot:src .venv/bin/python scripts/close_broker_position.py \
        --position-id 12345 --volume-lots 0.01 [--symbol EURUSD]

Exit taxonomy:
    0 close verified (position gone from the live snapshot)
    2 bad CLI args (shape validation, argparse)
    3 broker unavailable / E_NOT_CONNECTED (session not operational)
    4 position not found on the live snapshot
    5 close rejected / failed / submit_failed (loud verdict, no retry)
    6 position still present after --wait-seconds (indeterminate —
      check the broker logs / hub order events before re-sending)
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src" / "forex_bot"))
sys.path.insert(0, str(REPO / "src"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("close_broker_position")

#: Exit taxonomy (module-level so tests can pin it).
EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_BROKER_UNAVAILABLE = 3
EXIT_POSITION_NOT_FOUND = 4
EXIT_CLOSE_FAILED = 5
EXIT_STILL_PRESENT = 6

#: Environment override for the broker IPC socket (same env the broker
#: itself honors — ctrader_broker.config.SOCKET_ENV).
SOCKET_ENV = "AYUMI_CTRADER_BROKER_SOCKET"
DEFAULT_SOCKET = "/home/<user>/projects/Ayumi/data/ctrader-broker.sock"

#: Positions poll cadence while waiting for the close to land.
_POLL_INTERVAL_S = 0.5

#: Card 0b27abc1 r3: the account_state relay's unknown-name placeholder
#: (SYMBOL_<symbolId>) — NOT a real symbol; never forward it with a close.
_RELAY_SYMBOL_ARTIFACT = re.compile(r"^SYMBOL_[0-9]+$")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Close ONE open broker position via the broker IPC socket.",
    )
    parser.add_argument("--position-id", type=int, required=True,
                        help="numeric position id to close (required)")
    parser.add_argument("--volume-lots", type=float, required=True,
                        help="explicit positive volume in lots (required — "
                             "no silent default; a wrong volume is a "
                             "partial close)")
    parser.add_argument("--symbol", default=None,
                        help="position symbol name (card 0b27abc1 r3: "
                             "forwarded to the broker close so it uses the "
                             "per-symbol wire lot size; auto-filled from the "
                             "positions row when that row carries a real "
                             "name)")
    parser.add_argument("--socket", default=None,
                        help=f"broker IPC socket path (default: ${SOCKET_ENV} "
                             f"or {DEFAULT_SOCKET})")
    parser.add_argument("--wait-seconds", type=float, default=30.0,
                        help="max seconds to poll for the position to "
                             "disappear (default 30)")
    return parser


def validate_args(args: argparse.Namespace) -> int | None:
    """Shape-validate parsed args; return an exit code or None when ok."""
    if args.position_id is None or isinstance(args.position_id, bool) \
            or args.position_id <= 0:
        log.error("--position-id must be a positive integer, got %r",
                  args.position_id)
        return EXIT_BAD_ARGS
    vol = args.volume_lots
    if vol is None or not isinstance(vol, (int, float)) or isinstance(vol, bool) \
            or not math.isfinite(float(vol)) or float(vol) <= 0:
        log.error("--volume-lots must be a positive finite number, got %r", vol)
        return EXIT_BAD_ARGS
    if args.wait_seconds is None or float(args.wait_seconds) <= 0:
        log.error("--wait-seconds must be positive, got %r", args.wait_seconds)
        return EXIT_BAD_ARGS
    return None


def resolve_socket(cli_value: str | None) -> str:
    """--socket flag → env override → canonical default path."""
    return str(cli_value or os.environ.get(SOCKET_ENV) or DEFAULT_SOCKET)


def find_position(payload: dict[str, Any], position_id: int) -> dict | None:
    """Extract ONE position row from a broker positions payload.

    Card 0b27abc1 r2 (rin BLOCKER-1): the live relay
    (account_state._position_to_dict) sends str(positionId) — wire ids
    are Decimal-safe strings. Coerce each row's id through int() so the
    int CLI needle matches the str wire value; unparseable rows are
    skipped (never matched, never a crash).
    """
    rows = payload.get("positions") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            if int(row.get("position_id")) == position_id:
                return row
        except (TypeError, ValueError):
            continue
    return None


def effective_symbol(cli_symbol: str | None, row: dict | None) -> str | None:
    """Resolve the symbol forwarded with the close (card 0b27abc1 r3).

    Precedence: --symbol wins; else the positions row's symbol WHEN it is
    a real name. Relay artifacts (``^SYMBOL_[0-9]+$`` — the account_state
    relay's unknown-name placeholder) are SKIPPED so the broker-side
    reconcile fallback engages instead of closing on a bogus name.
    """
    if cli_symbol:
        return str(cli_symbol).strip().upper().replace("/", "") or None
    if isinstance(row, dict):
        sym = str(row.get("symbol") or "").strip()
        if sym and not _RELAY_SYMBOL_ARTIFACT.match(sym.upper()):
            return sym.upper().replace("/", "")
    return None


def volume_matches(row: dict, volume_lots: float) -> bool:
    """Compare a position row's volume_lots (Decimal-safe str ok) to the
    requested close volume. Mismatch is a LOUD WARNING, not an abort —
    the broker is authoritative on volumes."""
    raw = row.get("volume_lots")
    try:
        row_vol = float(raw)
    except (TypeError, ValueError):
        log.warning("position %s reports unreadable volume_lots=%r — cannot "
                    "verify against requested %.6f", row.get("position_id"),
                    raw, volume_lots)
        return False
    return math.isclose(row_vol, float(volume_lots), rel_tol=0.0, abs_tol=1e-6)


def classify_ack(ack: Any) -> int | None:
    """Map a send-order ack to an exit code (None = proceed to polling).

    Card 0b27abc1: ``accepted`` is read off the verdict dict's own field —
    never truthy-dict. status submit_failed / rejected → EXIT_CLOSE_FAILED;
    an indeterminate-submitted ack (accepted True, close may still land)
    proceeds to the positions poll, which decides OK vs STILL_PRESENT.
    """
    if not isinstance(ack, dict):
        log.error("send-order returned a non-dict ack: %r", ack)
        return EXIT_CLOSE_FAILED
    if not bool(ack.get("accepted")):
        log.error("close NOT accepted: status=%s reason=%s ack=%s",
                  ack.get("status"), ack.get("reason"), ack)
        return EXIT_CLOSE_FAILED
    if str(ack.get("status", "")) == "submit_failed":
        log.error("close submit_failed: %s", ack)
        return EXIT_CLOSE_FAILED
    log.info("close ack accepted: order_id=%s status=%s",
             ack.get("order_id"), ack.get("status"))
    return None


def _query_positions(socket_path: str) -> dict:
    """One-shot positions query over the broker socket (plain request
    client — sanctioned consumer path; no direct cTrader contact)."""
    from ctrader_broker import BrokerClient

    client = BrokerClient(socket_path)
    return client.positions()


def _send_close(socket_path: str, position_id: int, volume_lots: float,
                symbol: str | None = None) -> dict:
    """Send send-order {action: close} over ONE persistent feed client
    (send-order needs the persistent client — the request client has no
    order routing). Mirrors scripts/verify_demo_execution.py's
    connect/subscribe pattern. Card 0b27abc1 r3: ``symbol`` rides along
    when resolved (CLI flag or a real positions-row name) so the
    broker-side close uses the per-symbol wire lot size.
    """
    from ctrader_broker import BrokerFeedClient

    client = BrokerFeedClient(socket_path)
    try:
        client.subscribe(["order"], [])
        params: dict[str, Any] = {
            "action": "close", "position_id": int(position_id),
            "volume_lots": float(volume_lots),
        }
        if symbol:
            params["symbol"] = str(symbol)
        return client.send_order(params, timeout_s=30.0)
    finally:
        client.close()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    bad = validate_args(args)
    if bad is not None:
        return bad

    socket_path = resolve_socket(args.socket)
    position_id = int(args.position_id)
    volume_lots = float(args.volume_lots)
    deadline = time.monotonic() + float(args.wait_seconds)

    from ctrader_broker.errors import BrokerError, BrokerUnavailableError

    # ── 1. positions query: verify the position exists ─────────────────
    try:
        payload = _query_positions(socket_path)
    except BrokerUnavailableError as exc:
        log.error("broker unavailable — close NOT attempted: %s", exc)
        return EXIT_BROKER_UNAVAILABLE
    except BrokerError as exc:
        code = getattr(exc, "error_code", getattr(exc, "code", ""))
        log.error("broker refused positions query (code=%s): %s", code, exc)
        return EXIT_BROKER_UNAVAILABLE  # E_NOT_CONNECTED et al: session down

    row = find_position(payload, position_id)
    if row is None:
        log.error("position %d not found on the live snapshot "
                  "(count=%s) — nothing to close", position_id,
                  payload.get("count") if isinstance(payload, dict) else "?")
        return EXIT_POSITION_NOT_FOUND
    if not volume_matches(row, volume_lots):
        log.warning(
            "VOLUME MISMATCH: position %d live volume_lots=%r != requested "
            "close %.6f — proceeding anyway (broker is authoritative; this "
            "may PARTIALLY close the position)",
            position_id, row.get("volume_lots"), volume_lots,
        )
    log.info("position %d found: %s %s volume_lots=%s entry=%s",
             position_id, row.get("symbol"), row.get("side"),
             row.get("volume_lots"), row.get("entry_price"))

    # ── 2. send the close via the persistent client ────────────────────
    # Card 0b27abc1 r3: resolve the symbol to forward (--symbol wins; the
    # row's real name auto-feeds it; SYMBOL_<id> relay artifacts are
    # skipped so the broker-side reconcile fallback engages).
    symbol = effective_symbol(args.symbol, row)
    if symbol:
        log.info("forwarding symbol=%r with the close (per-symbol wire "
                 "lot size, card 0b27abc1 r3)", symbol)
    else:
        log.info("no usable symbol (CLI absent; row artifact/absent) — "
                 "broker close resolves via reconcile fallback")
    try:
        ack = _send_close(socket_path, position_id, volume_lots, symbol)
    except BrokerUnavailableError as exc:
        log.error("broker unavailable during close submit: %s", exc)
        return EXIT_BROKER_UNAVAILABLE
    except BrokerError as exc:
        code = getattr(exc, "error_code", getattr(exc, "code", ""))
        log.error("broker refused close (code=%s): %s", code, exc)
        return EXIT_BROKER_UNAVAILABLE  # E_NOT_CONNECTED et al: session down

    verdict = classify_ack(ack)
    if verdict is not None:
        return verdict

    # ── 3. poll until the position disappears (bounded) ────────────────
    while True:
        try:
            payload = _query_positions(socket_path)
        except BrokerError as exc:
            log.error("broker unavailable while polling positions: %s", exc)
            return EXIT_BROKER_UNAVAILABLE
        if find_position(payload, position_id) is None:
            log.info("position %d GONE from the live snapshot — close "
                     "verified", position_id)
            return EXIT_OK
        if time.monotonic() >= deadline:
            break
        time.sleep(_POLL_INTERVAL_S)

    log.error(
        "position %d STILL PRESENT after %.1fs — close indeterminate "
        "(check broker logs / hub order events before re-sending)",
        position_id, float(args.wait_seconds),
    )
    return EXIT_STILL_PRESENT


if __name__ == "__main__":
    sys.exit(main())
