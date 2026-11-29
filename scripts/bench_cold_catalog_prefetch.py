#!/usr/bin/env python3
"""Card 787e1cae — cold-catalog restart-to-first-signal BEFORE/AFTER bench.

Measures the latency from SessionOrderApi construction to the first
successful send_order verdict ("first signal") under a simulated wire
latency, in two modes:

  lazy   (BEFORE): no prefetch at wiring — the first send_order pays the
         SymbolsListReq + ProtoOASymbolByIdReq round-trips inline, inside
         the synchronous order dispatch (triage 0c3fb6b0 T0 behavior).
  warm   (AFTER): prefetch_symbol_catalog() at wiring (the session_owner
         _attach_feed_source wiring), so the first order skips the
         catalog entirely.

FakeSession adds a fixed per-send wire latency (default 150 ms) to model
the cold demo-server round-trip degradation observed on 2026-11-20.
No network, no credentials — pure in-process harness.

Usage:
    python3 scripts/bench_cold_catalog_prefetch.py [--wire-ms 150]
"""
from __future__ import annotations

import argparse
import time
from types import SimpleNamespace

import adapters.ctrader.broker_order_state as boa
from adapters.ctrader.broker_order_state import SessionOrderApi
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOASymbolByIdReq,
    ProtoOASymbolsListReq,
)

_ACCOUNT_ID = 12345
SYMBOL_PAIRS = {"EURUSD": 3, "USDJPY": 5}


class LatencySession:
    """Duck-typed session with a fixed per-send wire latency."""

    def __init__(self, wire_s: float) -> None:
        self.wire_s = wire_s
        self.handlers: dict[int, list] = {}
        self.sends = 0
        self.new_order_sent_at: float | None = None

    def register_message_handler(self, payload_type, handler) -> None:
        self.handlers.setdefault(payload_type, []).append(handler)

    def send(self, req, client_msg_id, timeout=30):
        time.sleep(self.wire_s)
        self.sends += 1
        if type(req).__name__ == "ProtoOANewOrderReq":
            self.new_order_sent_at = time.monotonic()
        if isinstance(req, ProtoOASymbolsListReq):
            # Demo light list: NO usable lotSize (card 0c3fb6b0).
            return SimpleNamespace(
                symbol=[SimpleNamespace(symbolName=n, symbolId=s,
                                        lotSize=0, digits=5)
                        for n, s in SYMBOL_PAIRS.items()])
        if isinstance(req, ProtoOASymbolByIdReq):
            wanted = {int(i) for i in req.symbolId}
            return SimpleNamespace(
                symbol=[SimpleNamespace(symbolId=s, lotSize=100_000,
                                        symbolName=n, digits=5)
                        for n, s in SYMBOL_PAIRS.items() if s in wanted])
        return None  # NewOrderReq: no sync ack; execution event drives it


def _extract_identity(message):
    return message  # raw payload identity (payloads carry .symbol)


def run(mode: str, wire_s: float) -> dict:
    """Return latency metrics.

    first_signal_s: construction → NewOrderReq on the wire (restart to
    first order signal; includes any wiring-time prefetch). Equal total
    round-trips in both modes when the signal arrives instantly — the
    honest end-to-end number.
    dispatch_s: send_order() entry → NewOrderReq on the wire (the
    critical synchronous order path; this is what prefetch removes the
    catalog round-trips from).
    """
    session = LatencySession(wire_s)
    begin = time.monotonic()
    api = SessionOrderApi(session, _ACCOUNT_ID)
    if mode == "warm":
        assert api.prefetch_symbol_catalog() is True
    catalog_sends_before = session.sends
    dispatch_begin = time.monotonic()
    result = api.send_order("EURUSD", "buy", "market", 0.01,
                            sl=1.08, tp=1.09, timeout=0.5)
    assert result["status"] == "submitted"
    assert result["order_id"].startswith("bk-")
    assert session.new_order_sent_at is not None
    return {
        "first_signal_s": session.new_order_sent_at - begin,
        "dispatch_s": session.new_order_sent_at - dispatch_begin,
        "inline_catalog_sends": session.sends - catalog_sends_before,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wire-ms", type=float, default=150.0)
    ap.add_argument("--reps", type=int, default=5)
    args = ap.parse_args()
    wire_s = args.wire_ms / 1000.0
    boa.Protobuf.extract = staticmethod(_extract_identity)
    rows = {}
    for mode in ("lazy", "warm"):
        samples = [run(mode, wire_s) for _ in range(args.reps)]
        fs = min(s["first_signal_s"] for s in samples)
        dp = min(s["dispatch_s"] for s in samples)
        inline = max(s["inline_catalog_sends"] for s in samples)
        rows[mode] = (fs, dp)
        print(f"{mode:>4}: best-of-{args.reps} "
              f"restart-to-first-signal = {fs*1000:.1f} ms; "
              f"order-dispatch = {dp*1000:.1f} ms; inline catalog sends "
              f"during first order: {inline} (wire {args.wire_ms:.0f} ms/send)")
    delta = rows["lazy"][1] - rows["warm"][1]
    print(f"dispatch delta lazy-warm = {delta*1000:.1f} ms "
          f"(catalog round-trips removed from the synchronous order path)")
    print("expected delta ≈ 2 wire round-trips (SymbolsList + SymbolById) "
          f"= {2 * args.wire_ms:.0f} ms")


if __name__ == "__main__":
    main()
