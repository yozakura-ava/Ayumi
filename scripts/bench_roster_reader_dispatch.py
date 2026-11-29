#!/usr/bin/env python3
"""Card 24e030b9 contention-window micro-benchmark (roster reader/dispatch).

Names and measures the roster-side contention window at bar closes:

  * Contended resource: the SINGLE IPC reader thread in the roster process
    (``BrokerFeedClient._read_loop`` → ``_handle_frame``). That one thread
    both (a) delivers event frames to ``BrokerSpotFeed._on_event`` (inline,
    pre-card) and (b) correlates send-order replies into per-request
    ``reply_q`` queues.
  * Contending paths: bar-close order bursts — the roster dispatches N
    trade intents; the broker returns N fill/reject events whose verdict
    callbacks do real engine work; concurrently the NEXT send-order's
    reply frame queues behind those event frames on the same socket.
  * Measured stall: end-to-end wall latency of a probe ``send-order`` sent
    while K fill events (each running a ``cb_ms`` verdict callback) arrive
    ahead of its reply. Server ordering is deterministic: on probe arrival
    it writes K event frames, then sleeps, then writes the reply — so the
    reply frame sits behind the event burst in the reader queue.

Modes (A/B, same harness):
  default  — card 24e030b9 mitigated path: verdicts apply on the ordered
             ``broker-order-events`` worker; the reader thread only enqueues.
  inline   — ``AYUMI_INLINE_ORDER_EVENTS=1`` pre-card behavior: verdict
             callbacks run inline on the reader thread (the named window).

Stdlib + in-repo modules only. No live broker, no cTrader session: the
fake server on a private AF_UNIX socket answers subscribe-feed/send-order
and emits fill events in the exact IPC shapes the real broker uses.

Usage:
  python3 scripts/bench_roster_reader_dispatch.py [--events 20] [--cb-ms 20]
      [--probe-delay-ms 30] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
for _p in (str(_REPO / "src"), str(_REPO / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ctrader_broker import BrokerFeedClient, protocol  # noqa: E402

from forex_bot.adapters.ctrader.broker_feed_adapter import BrokerSpotFeed  # noqa: E402


class FakeBrokerServer:
    """Minimal broker IPC surface: subscribe-feed, send-order, flood+probe."""

    def __init__(self, sock_path: Path) -> None:
        self._path = str(sock_path)
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self._path)
        self._srv.listen(1)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._order_counter = 0
        self.probe_number = 0            # 1-based send-order number treated as probe
        self.probe_flood_ids: list[str] = []
        self.probe_delay_s = 0.03
        self.probe_seen = threading.Event()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _send(self, sock: socket.socket, payload: bytes) -> None:
        sock.sendall(payload + b"\n")

    def _loop(self) -> None:
        try:
            conn, _ = self._srv.accept()
        except OSError:
            return
        conn.settimeout(0.2)
        buf = bytearray()
        while not self._stop.is_set():
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                idx = buf.find(b"\n")
                if idx == -1:
                    break
                frame = bytes(buf[:idx])
                del buf[: idx + 1]
                self._handle(conn, frame)
        try:
            conn.close()
        except OSError:
            pass

    def _handle(self, conn: socket.socket, frame: bytes) -> None:
        try:
            req = json.loads(frame.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        method = str(req.get("method", ""))
        req_id = str(req.get("id", ""))
        if method == "subscribe-feed":
            self._send(conn, protocol.encode_response_ok(
                {"client_id": 7, "channels": ["tick", "order"]}, req_id=req_id))
            return
        if method == "send-order":
            self._order_counter += 1
            oid = f"ORD-{self._order_counter}"
            if self._order_counter == self.probe_number:
                # Deterministic contention: K event frames, then the delay,
                # then the probe reply — the reply lands behind the burst.
                for flood_oid in self.probe_flood_ids:
                    self._send(conn, protocol.encode_event("order", {
                        "order_id": flood_oid, "kind": "filled",
                        "position_id": 1, "filled_price": 1.0965,
                    }))
                self.probe_seen.set()
                time.sleep(self.probe_delay_s)
            self._send(conn, protocol.encode_response_ok(
                {"order_id": oid, "accepted": True, "status": "submitted"},
                req_id=req_id))


def run_mode(*, inline: bool, events: int, cb_ms: float, probe_delay_ms: float) -> dict:
    """One measured run. Returns the probe send-order wall latency (ms)."""
    env_key = "AYUMI_INLINE_ORDER_EVENTS"
    if inline:
        os.environ[env_key] = "1"
    else:
        os.environ.pop(env_key, None)

    with tempfile.TemporaryDirectory(prefix="bench-24e030b9-") as td:
        sock_path = Path(td) / "broker.sock"
        server = FakeBrokerServer(sock_path)
        server.start()
        feed = BrokerSpotFeed(
            ["EURUSD"], lot_size=100_000, socket_path=sock_path,
            client_factory=lambda **kw: BrokerFeedClient(
                socket_path=sock_path, timeout_s=10.0,
                **{k: v for k, v in kw.items() if k != "socket_path"},
            ),
        )
        assert feed.start(), "fake broker feed failed to start"

        def verdict_cb(order, data):  # noqa: ARG001 — signature is the surface
            time.sleep(cb_ms / 1000.0)

        feed.register_callback("on_order_filled", verdict_cb)

        # K synthetic pending entries (same dict shape new_order installs
        # after a send-order ack): the flood fills each fire one slow
        # verdict callback. Installed via feed._lock + feed._pending so the
        # reader-thread contention path is exercised WITHOUT occupying the
        # 4-worker _order_submitter pool (a bench artifact, not the
        # production window being measured).
        from forex_bot.adapters.ctrader.models import (
            Order,
            OrderType,
            TradeDirection,
        )
        flood_ids = []
        with feed._lock:
            for i in range(events):
                oid = f"BENCH-{i}"
                order = Order(
                    order_id=oid, symbol="EURUSD", direction=TradeDirection.LONG,
                    order_type=OrderType.MARKET, volume=1.0,
                )
                feed._pending[oid] = (order, threading.Event())
                flood_ids.append(oid)

        # The probe: the ONLY real send-order this bench sends (number 1),
        # sent DIRECTLY on the IPC client
        # from this thread (production send-order dispatch rides its own
        # worker pool; here we bypass that pool so the ONLY thing the probe
        # waits on is the reader thread's reply correlation — the named
        # window). On probe arrival the server writes K event frames, then
        # the delay, then the reply — the reply lands behind the burst.
        server.probe_number = 1
        server.probe_flood_ids = flood_ids
        server.probe_delay_s = probe_delay_ms / 1000.0
        client = feed._client
        assert client is not None
        probe_params = {
            "action": "open", "symbol": "EURUSD", "side": "buy",
            "type": "market", "volume_lots": 1.0,
            "comment": "bench-probe", "sl": 1.08, "tp": 1.12,
        }
        t0 = time.monotonic()
        probe_reply = client.send_order(probe_params, timeout_s=10.0)
        latency_ms = (time.monotonic() - t0) * 1000.0
        assert probe_reply.get("order_id"), "probe send-order never resolved"

        feed.drain_order_events(timeout_s=10.0)
        feed.stop()
        feed.close()
        server.stop()

    return {
        "mode": "inline" if inline else "dispatched",
        "events": events,
        "cb_ms": cb_ms,
        "probe_delay_ms": probe_delay_ms,
        "probe_latency_ms": round(latency_ms, 1),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--events", type=int, default=20)
    ap.add_argument("--cb-ms", type=float, default=20.0)
    ap.add_argument("--probe-delay-ms", type=float, default=30.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    inline = run_mode(inline=True, events=args.events, cb_ms=args.cb_ms,
                      probe_delay_ms=args.probe_delay_ms)
    dispatched = run_mode(inline=False, events=args.events, cb_ms=args.cb_ms,
                          probe_delay_ms=args.probe_delay_ms)
    out = {
        "card": "24e030b9-092e-4fdd-b8aa-7aa2f88caf77",
        "contended_resource": (
            "roster-side BrokerFeedClient._read_loop thread: event-fanout vs "
            "send-order reply correlation on one socket"
        ),
        "inline_pre_card": inline,
        "dispatched_card_24e030b9": dispatched,
        "window_shrink_ratio": round(
            dispatched["probe_latency_ms"] / max(inline["probe_latency_ms"], 0.001), 3
        ),
        "limitation": (
            "micro-benchmark uses synthetic cb_ms callback work, not live "
            "engine load; live stall measurement requires production traffic"
        ),
    }
    if args.json:
        print(json.dumps(out, indent=2))  # noqa: T201
    else:
        print(  # noqa: T201
            f"inline (pre-card):  probe {inline['probe_latency_ms']}ms "
            f"({inline['events']} events × {inline['cb_ms']}ms callbacks)\n"
            f"dispatched (card):  probe {dispatched['probe_latency_ms']}ms\n"
            f"window shrink ratio: {out['window_shrink_ratio']}×"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
