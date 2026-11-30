#!/usr/bin/env python3
"""One-shot cTrader DEMO execution verification — VIA THE BROKER (CB2).

Owner directive 2026-11-02, CB2 migration (card d7776922): this script NO
LONGER opens its own cTrader session. It proves the staged strategies'
execution path end-to-end through the connection broker's IPC:

    BrokerFeedClient.subscribe(order) → send-order (0.01 lot XAUUSD market)
    → fill event dispatched back by the broker → protective SL/TP via
    amend-position (card 0fa826ac) → close via send-order (action=close)
    → report.

Card 0fa826ac (2026-11-30):
- ``--account <id>`` is REQUIRED — no default; without it the script
  refuses BEFORE any IPC traffic (a naked submit would route to the broker
  default = PRIMARY/research account).
- ``--help`` / ``--dry-run`` never submit anything (the pre-card script
  ignored argv and went straight live).
- Protective SL + TP are amended onto the position immediately after fill
  (fixed pips offsets from the fill price; the IPC send-order surface is
  market+limit only — card b761beaf). If the protective amend fails, the
  position is closed immediately (fail-safe) and the run exits 8.

RULE #1: ONE cTrader connection server-wide. The broker owns it; this
consumer NEVER connects to demo.ctraderapi.com directly. There is NO
direct-connect fallback — broker down = loud failure (exit 3).

RiskAuthority stays CONSUMER-SIDE pre-submit (CB2 ruling): the broker
performs no risk evaluation; this script's minimal fixed 0.01-lot DEMO
shape IS the consumer-side risk gate.

Fails closed: DEMO broker only (the broker's own config pins the host);
any missing credential or refusal aborts non-zero before mutating
anything.  DEMO ONLY.

Usage:
    scripts/verify_demo_execution.py --account <id>
    scripts/verify_demo_execution.py --account <id> --dry-run
    scripts/verify_demo_execution.py --account <id> --close-position 12345

Exit codes (consumer exit-3 taxonomy is DISTINCT from broker-internal
exit-3: this is a consumer process; 3 = broker unavailable/refused):
    0 verified; 2 bad/missing args (incl. missing --account) or session not
    operational; 3 broker down or order refused by IPC; 4 no fill within
    timeout; 5 order rejected; 6 fill without position_id; 7 close failed;
    8 protective SL/TP amend failed (position was closed defensively).
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src" / "forex_bot"))
sys.path.insert(0, str(REPO / "src"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("verify_demo")

SYMBOL = "XAUUSD"
FILL_TIMEOUT_S = 45.0
#: XAUUSD price movement per "pip" on this venue (0.1 price units).
PIP_SIZE = 0.1
#: Protective offsets (card 0fa826ac: fixed pips offsets; ATR-free default).
DEFAULT_SL_PIPS = 300.0
DEFAULT_TP_PIPS = 300.0

EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_BROKER_DOWN = 3
EXIT_NO_FILL = 4
EXIT_REJECTED = 5
EXIT_NO_POSITION = 6
EXIT_CLOSE_FAILED = 7
EXIT_SLTP_FAILED = 8


def mask_account(account_id: int | None) -> str:
    """HR55-friendly display form: last 4 digits only."""
    raw = str(account_id or "")
    return ("****" + raw[-4:]) if len(raw) >= 4 else "****"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="0.01-lot XAUUSD demo round-trip via broker IPC "
        "(--account REQUIRED; --help/--dry-run submit nothing).",
    )
    parser.add_argument("--account", type=int, required=True,
                        help="target broker account id (REQUIRED, no default)")
    parser.add_argument("--close-position", type=int, default=None, metavar="ID",
                        help="orphan cleanup: close ONE position id, then exit")
    parser.add_argument("--sl-pips", type=float, default=DEFAULT_SL_PIPS,
                        help=f"protective stop distance in pips (default {DEFAULT_SL_PIPS:g})")
    parser.add_argument("--tp-pips", type=float, default=DEFAULT_TP_PIPS,
                        help=f"protective take-profit distance in pips (default {DEFAULT_TP_PIPS:g})")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan and exit 0 WITHOUT any broker traffic")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.sl_pips <= 0 or args.tp_pips <= 0:
        log.error("--sl-pips/--tp-pips must be positive")
        return EXIT_BAD_ARGS

    if args.dry_run:
        print(
            f"DRY-RUN account={mask_account(args.account)} symbol={SYMBOL} "
            f"volume_lots=0.01 sl_pips={args.sl_pips:g} tp_pips={args.tp_pips:g} "
            "— nothing submitted (no broker traffic).",
            flush=True,
        )
        return EXIT_OK

    from ctrader_broker import BrokerFeedClient, BrokerUnavailableError

    fill = threading.Event()
    outcome: dict = {}

    def on_event(kind: str, data: dict) -> None:
        if kind != "order":
            return
        if outcome.get("order_id") and data.get("order_id") != outcome["order_id"]:
            return
        if data.get("kind") == "filled":
            outcome.update(status=data.get("status", "filled"),
                           position_id=data.get("position_id"),
                           filled_price=data.get("filled_price"))
            fill.set()
        elif data.get("kind") == "rejected":
            outcome["rejected"] = data.get("reason", "unknown")
            fill.set()

    def on_disconnect(reason: str) -> None:
        # AC-5 fail-loud: no silent stream death mid-round-trip.
        log.error("BROKER FEED DISCONNECTED: %s — aborting verification", reason)
        outcome["disconnected"] = reason
        fill.set()

    client = BrokerFeedClient(on_event=on_event, on_disconnect=on_disconnect)
    try:
        try:
            # Card 0fa826ac: bind the stream to the NAMED account so fill/
            # reject events route back from THAT account (no default bleed).
            client.subscribe(["order"], [SYMBOL], account_id=args.account)
        except BrokerUnavailableError as exc:
            log.error("broker unavailable — order round-trip NOT attempted: %s", exc)
            return EXIT_BROKER_DOWN

        try:
            status = client.request("status")
        except BrokerUnavailableError as exc:
            log.error("broker status unavailable: %s", exc)
            return EXIT_BROKER_DOWN
        held = {str(a) for a in (status.get("accounts_held") or [])}
        if held and str(args.account) not in held:
            log.error(
                "account %s is not held by the broker (accounts_held=%s) — refusing",
                mask_account(args.account),
                sorted(mask_account(int(a)) for a in status.get("accounts_held") or []),
            )
            return EXIT_BAD_ARGS
        acct_snapshot = (status.get("accounts") or {}).get(str(args.account)) or {}
        if acct_snapshot and not acct_snapshot.get("connected"):
            log.error("account %s not connected — refusing to submit",
                      mask_account(args.account))
            return EXIT_BAD_ARGS
        if not status.get("connected"):
            log.error("broker session not operational (state=%s) — refusing to submit",
                      status.get("session_state"))
            return EXIT_BAD_ARGS
        log.info("broker session operational account=%s — submitting via IPC",
                 mask_account(args.account))

        if args.close_position is not None:
            ack = client.send_order({"action": "close", "position_id": args.close_position,
                                     "volume_lots": 0.01, "account_id": args.account})
            ok = bool(ack.get("accepted"))
            print(f"ORPHAN-CLOSE account={mask_account(args.account)} "
                  f"position_id={args.close_position} ok={ok}", flush=True)
            return EXIT_OK if ok else EXIT_CLOSE_FAILED

        # ── Order round-trip VIA BROKER (0.01 lot market order) ─────────
        # Card 0fa826ac: account_id on the order params — the daemon-level
        # dispatch routes send-order by params.account_id (default =
        # PRIMARY); never let the proof trade the research account.
        ack = client.send_order({"symbol": SYMBOL, "side": "buy", "type": "market",
                                 "volume_lots": 0.01,
                                 "account_id": args.account,
                                 "comment": "wave5-demo-verify-cb2"})
        if not ack.get("accepted"):
            log.error("order not accepted by broker: %s", ack)
            return EXIT_BROKER_DOWN
        outcome["order_id"] = ack.get("order_id")
        log.info("market order submitted via broker IPC: order_id=%s account=%s",
                 ack.get("order_id"), mask_account(args.account))

        if not fill.wait(timeout=FILL_TIMEOUT_S):
            log.error("no fill within %.0fs — order NOT confirmed (order_id=%s)",
                      FILL_TIMEOUT_S, outcome.get("order_id"))
            return EXIT_NO_FILL
        if outcome.get("disconnected"):
            return EXIT_BROKER_DOWN
        if outcome.get("rejected"):
            log.error("order REJECTED by demo broker: %s", outcome["rejected"])
            return EXIT_REJECTED
        pos_id = outcome.get("position_id")
        log.info("FILLED on demo: status=%s position_id=%s price=%s account=%s",
                 outcome.get("status"), pos_id, outcome.get("filled_price"),
                 mask_account(args.account))
        if not pos_id:
            log.error("fill without position_id — cannot verify/protect/close")
            return EXIT_NO_POSITION
        # CB2 r2 (rin L3): position ids arrive Decimal-safe STRINGS from the
        # adapter; a non-numeric string must not crash with an uncaught
        # ValueError traceback (exit 1) — fail taxonomy exit 6 instead.
        try:
            pos_id_int = int(pos_id)
        except (TypeError, ValueError):
            log.error(
                "fill delivered non-numeric position_id %r — cannot close "
                "(needs manual orphan cleanup via --close-position)", pos_id,
            )
            return EXIT_NO_POSITION

        # ── Protective SL/TP (card 0fa826ac) ────────────────────────────
        filled_price = outcome.get("filled_price")
        try:
            ref = float(filled_price)
        except (TypeError, ValueError):
            log.error("fill price %r not numeric — cannot place protective "
                      "SL/TP; closing defensively", filled_price)
            return _defensive_close(client, args, pos_id_int)
        sl = round(ref - args.sl_pips * PIP_SIZE, 2)   # buy → stop below
        tp = round(ref + args.tp_pips * PIP_SIZE, 2)   # buy → target above
        try:
            ack_sltp = client.request("amend-position", {
                "position_id": pos_id_int, "sl": sl, "tp": tp, "ref_price": ref,
            })
            sltp_ok = str(ack_sltp.get("status", "ok")).lower() in (
                "ok", "accepted", "success", "updated",
            )
        except Exception as exc:  # noqa: BLE001 — any IPC failure = unprotected
            log.error("protective SL/TP amend raised: %s — closing defensively", exc)
            sltp_ok = False
        if not sltp_ok:
            return _defensive_close(client, args, pos_id_int)
        log.info("protective SL/TP set: sl=%s tp=%s (ref=%s)", sl, tp, ref)

        # ── Close the position via broker IPC ───────────────────────────
        ack_close = client.send_order({"action": "close", "position_id": pos_id_int,
                                       "volume_lots": 0.01, "account_id": args.account})
        ok = bool(ack_close.get("accepted"))
        log.info("close_position(%s) via broker -> %s", pos_id, ok)

        print(f"DEMO-EXECUTION-VERIFIED-VIA-BROKER account={mask_account(args.account)} "
              f"position_id={pos_id} sl={sl} tp={tp} close_ok={ok}", flush=True)
        return EXIT_OK if ok else EXIT_CLOSE_FAILED
    finally:
        client.close()


def _defensive_close(client, args, pos_id_int: int) -> int:
    ack_close = client.send_order({"action": "close", "position_id": pos_id_int,
                                   "volume_lots": 0.01, "account_id": args.account})
    if not bool(ack_close.get("accepted")):
        log.error("DEFENSIVE CLOSE FAILED for position %s — MANUAL CLEANUP "
                  "REQUIRED via --close-position", pos_id_int)
    else:
        log.info("defensive close ok for position %s (naked exposure avoided)",
                 pos_id_int)
    return EXIT_SLTP_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
