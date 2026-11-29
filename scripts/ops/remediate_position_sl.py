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

logger = logging.getLogger("ayumi.ops.remediate_position_sl")

DEFAULT_CONFIG = REPO_ROOT / "data" / "ops" / "position_sl_remediation.json"
DEFAULT_ALERTS = REPO_ROOT / "data" / "ops" / "position_sl_watchdog_alerts.jsonl"
DEFAULT_LEDGER = REPO_ROOT / "runs" / "tft-real-20261124" / "tft_trade_v1.jsonl"

#: Position is this many stop-distances past entry (price-space) → the
#: close-at-market RECOMMENDATION fires (never auto-executed).
CLOSE_RECOMMEND_MULTIPLE = 3.0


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


def current_price_reference(client: BrokerClient, symbol: str, timeout_s: float) -> float:
    """Last M1 trendbar close as the current-price reference (fail-loud).

    Uses the paged IPC pull with a minimum 25s budget (degraded feed).
    Raises loudly — a wrong-side/amend decision is NEVER made from a
    fabricated price.
    """
    end_ts = int(datetime.now(timezone.utc).timestamp())
    start_ts = end_ts - 2 * 3600
    result = client.fetch_trendbars(
        symbol,
        "M1",
        start_ts,
        end_ts,
        timeout_s=max(timeout_s, 25.0),
        max_pages=1,
    )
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
    return float(close)


def compute_target_sl(
    side: str,
    ref_price: float,
    intended_sl: float | None,
    cap_bps: float,
) -> tuple[float, str]:
    """Policy: intended SL when still protective, else market cap.

    Protective side: long (buy) SL BELOW ref; short (sell) SL ABOVE ref.
    Returns ``(target_sl, basis)``.
    """
    if intended_sl is not None and intended_sl > 0 and math.isfinite(intended_sl):
        if side == "buy" and intended_sl < ref_price:
            return intended_sl, "intended_still_protective"
        if side == "sell" and intended_sl > ref_price:
            return intended_sl, "intended_still_protective"
    cap = ref_price * (1.0 + cap_bps / 10_000.0) if side == "sell" \
        else ref_price * (1.0 - cap_bps / 10_000.0)
    return cap, "market_cap_beyond_current"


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
    if entry_price is None or intended_sl is None or intended_sl <= 0:
        return False
    stop_distance = abs(entry_price - intended_sl)
    if stop_distance <= 0:
        return False
    if side == "buy":
        excursion = entry_price - ref_price
    else:
        excursion = ref_price - entry_price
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
) -> dict:
    """Resolve one naked position → amend plan (server truth + policy)."""
    snap = client.positions()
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
    side = str(row.get("side") or "").strip().lower()
    if side not in ("buy", "sell"):
        raise BrokerProtocolError(
            f"position {position_id} side unresolved ({row.get('side')!r}) — "
            "cannot verify protective side; remediation refused"
        )
    symbol = str(row.get("symbol") or "")
    sl_server = row.get("sl")
    if sl_server not in (None, "", 0) and float(sl_server) > 0:
        return {
            "position_id": position_id,
            "action": "none",
            "reason": "server SL already present (verified, not naked)",
            "sl_server": float(sl_server),
            "tp_server": row.get("tp"),
        }
    ref_price = current_price_reference(client, symbol, timeout_s)
    intended_sl = None
    try:
        from verify_position_sl import load_ledger_intents

        intents = load_ledger_intents(ledger_path)
        intended_sl = intents.get(position_id, {}).get("sl_intended")
    except FileNotFoundError:
        intended_sl = None
    target_sl, basis = compute_target_sl(side, ref_price, intended_sl, cap_bps)
    tp_server = row.get("tp")
    preserve_tp = float(tp_server) if tp_server not in (None, "", 0) else None
    return {
        "position_id": position_id,
        "action": "amend",
        "symbol": symbol,
        "side": side,
        "ref_price": ref_price,
        "intended_sl": intended_sl,
        "target_sl": target_sl,
        "target_basis": basis,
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
) -> dict:
    """Send the amend via IPC, then RE-VERIFY via positions() (server truth)."""
    params: dict[str, Any] = {
        "position_id": int(plan["position_id"]),
        "sl": float(plan["target_sl"]),
        "ref_price": float(plan["ref_price"]),
        "timeout": timeout_s,
    }
    if plan.get("preserve_tp") is not None:
        params["tp"] = float(plan["preserve_tp"])
    verdict = client.request("amend-position", params)
    # Server-truth re-verification: the ack is structural, the reconcile
    # is the contract (the amend proto's live semantics are unverified).
    snap = client.positions()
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
    parser.add_argument("--mode", choices=("manual", "notify", "auto"),
                        default="manual")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="auto-arm config json (auto_arm: false default)")
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--alerts", type=Path, default=DEFAULT_ALERTS)
    parser.add_argument("--cap-bps", type=float, default=20.0,
                        help="market-cap SL distance beyond current price (bps)")
    parser.add_argument("--timeout-s", type=float, default=30.0)
    parser.add_argument("--socket", default=None)
    args = parser.parse_args(argv)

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

    try:
        plan = build_plan(
            client,
            args.position_id,
            ledger_path=args.ledger,
            cap_bps=args.cap_bps,
            timeout_s=args.timeout_s,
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
        result = execute_amend(client, plan, timeout_s=args.timeout_s)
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
