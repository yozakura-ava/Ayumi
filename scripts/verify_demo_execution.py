#!/usr/bin/env python3
"""One-shot cTrader DEMO execution verification — VIA THE BROKER (CB2).

Owner directive 2026-11-02, CB2 migration (card d7776922): this script NO
LONGER opens its own cTrader session. It proves the staged strategies'
execution path end-to-end through the connection broker's IPC:

    BrokerFeedClient.subscribe(order) → send-order (0.01 lot XAUUSD market)
    → fill event dispatched back by the broker → close via send-order
    (action=close) → report.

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
    PYTHONPATH=src/forex_bot:src .venv/bin/python scripts/verify_demo_execution.py
    scripts/verify_demo_execution.py --close-position 12345   # orphan cleanup

Exit codes (consumer exit-3 taxonomy is DISTINCT from broker-internal
exit-3: this is a consumer process; 3 = broker unavailable/refused):
    0 verified; 2 no valid broker session/credentials; 3 broker down or
    order refused by IPC; 4 no fill within timeout; 5 order rejected;
    6 fill without position_id; 7 close failed.
"""

from __future__ import annotations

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


def main() -> int:
    from ctrader_broker import BrokerFeedClient, BrokerUnavailableError

    # Optional orphan cleanup: scripts/verify_demo_execution.py --close-position 12345
    close_only = None
    for a in sys.argv[1:]:
        if a.startswith("--close-position="):
            raw = a.split("=", 1)[1]
            try:
                close_only = int(raw)
            except ValueError:
                log.error("--close-position needs an integer, got %r", raw)
                return 2

    # ── Pre-submit consumer-side gate (RiskAuthority posture) ──────────
    # Fixed minimal DEMO shape; refuse anything larger before submit.
    volume_lots = 0.01
    if close_only is None and volume_lots > 0.01:
        log.error("refusing to submit > 0.01 lots (consumer-side risk gate)")
        return 2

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
            client.subscribe(["order"], [SYMBOL])
        except BrokerUnavailableError as exc:
            log.error("broker unavailable — order round-trip NOT attempted: %s", exc)
            return 3

        try:
            status = client.request("status")
        except BrokerUnavailableError as exc:
            log.error("broker status unavailable: %s", exc)
            return 3
        if not status.get("connected"):
            log.error("broker session not operational (state=%s) — refusing to submit",
                      status.get("session_state"))
            return 2
        log.info("broker session operational account=%s — submitting via IPC",
                 status.get("account_id"))

        if close_only is not None:
            ack = client.send_order({"action": "close", "position_id": close_only,
                                     "volume_lots": volume_lots})
            ok = bool(ack.get("accepted"))
            print(f"ORPHAN-CLOSE position_id={close_only} ok={ok}", flush=True)
            return 0 if ok else 7

        # ── Order round-trip VIA BROKER (0.01 lot market order) ─────────
        ack = client.send_order({"symbol": SYMBOL, "side": "buy", "type": "market",
                                 "volume_lots": volume_lots,
                                 "comment": "wave5-demo-verify-cb2"})
        if not ack.get("accepted"):
            log.error("order not accepted by broker: %s", ack)
            return 3
        outcome["order_id"] = ack.get("order_id")
        log.info("market order submitted via broker IPC: order_id=%s", ack.get("order_id"))

        if not fill.wait(timeout=FILL_TIMEOUT_S):
            log.error("no fill within %.0fs — order NOT confirmed (order_id=%s)",
                      FILL_TIMEOUT_S, outcome.get("order_id"))
            return 4
        if outcome.get("disconnected"):
            return 3
        if outcome.get("rejected"):
            log.error("order REJECTED by demo broker: %s", outcome["rejected"])
            return 5
        pos_id = outcome.get("position_id")
        log.info("FILLED on demo: status=%s position_id=%s price=%s",
                 outcome.get("status"), pos_id, outcome.get("filled_price"))
        if not pos_id:
            log.error("fill without position_id — cannot verify/close")
            return 6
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
            return 6

        # ── Close the position via broker IPC ───────────────────────────
        ack_close = client.send_order({"action": "close", "position_id": pos_id_int,
                                       "volume_lots": volume_lots})
        ok = bool(ack_close.get("accepted"))
        log.info("close_position(%s) via broker -> %s", pos_id, ok)

        print(f"DEMO-EXECUTION-VERIFIED-VIA-BROKER position_id={pos_id} close_ok={ok}",
              flush=True)
        return 0 if ok else 7
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
