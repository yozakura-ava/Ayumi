#!/usr/bin/env python3
"""CB3-lite drain runner (card 4347c1e3) — bridge fetch-trendbars → DuckDB store.

Pulls historical trendbars for explicit windows through the broker IPC
surface (``fetch-trendbars``, CB3-lite wire contract) and writes them via
the engine's single-writer path (``MarketDuckDbWriter``). Built for the
combined bridge-restart window (deploy is OWNER+TRIAGE-GATED and
orchestrator-owned — this script NEVER restarts or touches the bridge, and
never opens a cTrader session of its own: RULE #1).

IDEMPOTENT TWO-PASS DESIGN (card edge case): the runner drains the SAME
window twice by default (``--passes 2``). Pass 1 fills the historical gap;
pass 2 re-drains the window and by design catches the fresh writer-stop
gap (bars that only became available between passes). Because writes go
through ``upsert_backfill_bars`` (idempotent on (symbol, timeframe, ts)),
a re-drained window with no fresh data produces ZERO store delta — the
per-pass projection sha256 in the report makes that visible on-card.

EXIT CODES (transient-style discipline; a systemd supervisor unit restarts
with backoff on 3 — see docs/runbooks/cb3-lite-drain-resume.md):
  0  drain complete (both passes ran; coverage honestly reported; empty
     slots the broker cannot serve are NOT errors — never fabricated)
  2  CLI usage error (argparse)
  3  TRANSIENT — single-writer lock held by a live writer, OR broker
     unavailable mid-drain, OR broker session down mid-drain (wire
     E_NOT_CONNECTED — protocol.py freezes that code as transient;
     precedent: market_duckdb_writer.run_live_ acquisition outage exit-3;
     resume-safe by design, no partial state)
  1  unexpected internal error (loud, non-transient) — includes
     paging-contract violations and non-E_NOT_CONNECTED protocol errors
     (re-raised)

Lock discipline: the store's flock is probed NON-DESTRUCTIVELY first
(O_RDWR without truncation, so a holder's pid file survives); if held,
the holder PID (fleet convention: written into the lock file) is printed
to stderr and the runner exits 3 having written NOTHING. All writes go
through MarketDuckDbWriter (the engine's single-writer class) or nothing.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "forex_bot"))

from ctrader_broker import protocol  # noqa: E402
from ctrader_broker.client import BrokerClient  # noqa: E402
from ctrader_broker.config import default_socket_path  # noqa: E402
from ctrader_broker.errors import (  # noqa: E402
    BrokerProtocolError,
    BrokerUnavailableError,
)
from storage.market_duckdb_writer import MarketDuckDbWriter  # noqa: E402

logger = logging.getLogger("ayumi.drain.trendbars")

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_TRANSIENT = 3

# ── Paging contract (card 14cd9f40) ───────────────────────────────────────
# ROOT CAUSE (measured against the live broker 2026-11-25, corpus drain
# card d3076ead — data/research/corpus-expansion-2026-11-26/):
# the production trendbars source (ProtoOAGetTrendbarsReq, count-capped)
# is TAIL-ANCHORED — each fetch-trendbars request serves the NEWEST
# <=limit bars of the requested window. The frozen client convenience
# BrokerClient.fetch_trendbars() walks its cursor FORWARD (next_start_ts),
# so for a wide window the first page already consumes the whole per-call
# page budget on the newest bars and the OLDER range is silently never
# served — exactly the defect the 2026-11-26 corpus drain v1 hit and
# corrected by paging BACKWARD (see drain_multisymbol.py docstring and
# reports/drain_summary.json). This runner therefore performs its own
# anchor-corrected backward walk over raw single-page requests (same wire
# method, same request shape, EXISTING IPC session only — RULE #1) and
# asserts contiguity of the merged bars, so a paging regression fails
# LOUDLY instead of silently draining a tail-only slice.
#
# Bounded live probe (2026-11-28, card 14cd9f40 AC1): one read-only
# fetch-trendbars request, limit=10 over a 30-bar window, through the
# EXISTING IPC session — served 2026-11-28T18:00Z..19:00Z (the newest 10
# bars of the window), confirming the tail-anchored contract on the
# current bridge build. Probe transcript: data/bqes2/<card>/probe_tail_anchor.json
TIMEFRAME_SECONDS = {
    "M1": 60, "M5": 300, "M15": 900, "M30": 1800,
    "H1": 3600, "H4": 14400, "D1": 86400, "W1": 604800,
}
DEFAULT_PAGE_PACING_S = 0.15   # wire-pacing between raw page calls

# ── Lifecycle-event rider (M4, card 4347c1e3) ─────────────────────────────
# FROZEN schema v1 (frozen 2026-11-20 pre-implementation; mirrored verbatim
# in docs/runbooks/cb3-lite-drain-resume.md and the scoped test header).
# EMIT-ONLY / non-blocking / degrade-to-noop / LOUD zero-events log at
# completion. A rider defect NEVER gates the drain result.
RIDER_STAGES = ("start", "pass_complete", "complete", "error")
RIDER_KEYS = ("v", "event", "ts", "stage", "pass", "bars_written",
              "store_rows", "detail")


class LifecycleRider:
    """Emit-only JSONL lifecycle sink; any failure degrades to noop (LOUD)."""

    def __init__(self, sink: Path | None, enabled: bool) -> None:
        self._sink = sink
        self.enabled = enabled
        self.emitted = 0
        self.degraded = False

    def emit(self, stage: str, *, pass_no: int | None = None,
             bars_written: int | None = None, store_rows: int | None = None,
             detail: str = "") -> bool:
        """Append one schema-v1 event. Returns True iff written.

        NEVER raises: an emit failure logs LOUD, marks the rider degraded,
        and the drain carries on — the rider cannot block, abort, or gate
        the drain result (card edge case, regression class).
        """
        if not self.enabled or self._sink is None:
            return False
        assert stage in RIDER_STAGES
        event = {
            "v": 1,
            "event": "drain_lifecycle",
            "ts": datetime.now(timezone.utc).isoformat(
                timespec="seconds").replace("+00:00", "Z"),
            "stage": stage,
            "pass": pass_no,
            "bars_written": bars_written,
            "store_rows": store_rows,
            "detail": str(detail),
        }
        try:
            self._sink.parent.mkdir(parents=True, exist_ok=True)
            with open(self._sink, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, separators=(",", ":")) + "\n")
            self.emitted += 1
            return True
        except OSError as exc:
            self.degraded = True
            logger.error(
                "LIFECYCLE RIDER degraded (emit failed: %s) — continuing "
                "noop; drain result unaffected", exc,
            )
            return False

    def zero_events_alarm(self) -> None:
        """LOUD completion-time alarm when zero events were emitted."""
        if self.emitted == 0:
            reason = "sink disabled" if not self.enabled else (
                "sink degraded (all emits failed)" if self.degraded
                else "no events emitted")
            logger.critical(
                "LIFECYCLE RIDER: zero lifecycle events seen (%s) — drain "
                "result unaffected (rider is emit-only, never gates)", reason,
            )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="drain_trendbars",
        description=(
            "CB3-lite idempotent two-pass drain: broker fetch-trendbars RPC "
            "-> MarketDuckDbWriter. Deploy-window tool; never touches the "
            "bridge process or opens a cTrader session (RULE #1)."
        ),
    )
    p.add_argument("--db", required=True, type=Path, help="DuckDB market store")
    p.add_argument("--symbol", required=True, action="append", dest="symbols",
                   help="symbol to drain (repeatable)")
    p.add_argument("--timeframe", required=True, action="append", dest="timeframes",
                   help="timeframe to drain, e.g. M5 (repeatable)")
    p.add_argument("--start-ts", required=True, type=int,
                   help="window start, epoch seconds UTC (inclusive)")
    p.add_argument("--end-ts", required=True, type=int,
                   help="window end, epoch seconds UTC (inclusive)")
    p.add_argument("--broker-socket", type=Path, default=None,
                   help="broker IPC socket (default: canonical root/data socket)")
    p.add_argument("--call-timeout-s", type=float, default=30.0,
                   help="per-RPC budget in seconds (default 30)")
    p.add_argument("--page-limit", type=int,
                   default=protocol.MAX_TRENDBARS_PER_PAGE,
                   help="bars per fetch-trendbars page "
                        f"(default/max {protocol.MAX_TRENDBARS_PER_PAGE})")
    p.add_argument("--page-pacing-s", type=float, default=DEFAULT_PAGE_PACING_S,
                   help="pause between raw backward-paging calls in seconds "
                        f"(default {DEFAULT_PAGE_PACING_S}; 0 disables)")
    p.add_argument("--passes", type=int, choices=(1, 2), default=2,
                   help="drain passes (default 2 — idempotent two-pass design)")
    p.add_argument("--rider-sink", default="disabled",
                   help="lifecycle-event rider JSONL sink path, or 'disabled' "
                        "(default; emit-only, never gates the drain)")
    return p


def _store_lock_path(db_path: Path) -> Path:
    """Mirror MarketDuckDbWriter's lock file location (db.with_suffix)."""
    return db_path.with_suffix(".lock")


def _probe_writer_lock(lock_path: Path) -> tuple[bool, int | None]:
    """Non-destructive single-writer lock probe.

    Returns (free, holder_pid). Opens O_RDWR (NEVER "w" — truncation would
    destroy a holder's pid file), tries LOCK_EX|LOCK_NB; on success the
    probe lock is released immediately (the real writer re-acquires).
    """
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder: int | None = None
        try:
            raw = os.pread(fd, 64, 0).decode("utf-8", "replace").strip()
            holder = int(raw) if raw else None
        except (OSError, ValueError):
            holder = None
        return False, holder
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True, None
    finally:
        os.close(fd)


def store_projection(writer: MarketDuckDbWriter, symbol: str, timeframe: str,
                     start_ts: int, end_ts: int) -> list[list]:
    """Deterministic full projection of a store slice (idempotency evidence).

    Rows are (symbol, timeframe, ts, open, high, low, close, volume, source)
    sorted by ts — byte-identical projections across passes are the
    zero-delta proof (sha256'd into the runner report).
    """
    symbol = symbol.strip().upper()
    conn = writer._conn
    with writer._lock:
        rows = conn.execute(
            "SELECT symbol, timeframe, timestamp_utc, open, high, low, close, "
            "volume, source FROM bars WHERE symbol = ? AND timeframe = ? "
            "AND timestamp_utc BETWEEN ? AND ? ORDER BY timestamp_utc",
            [symbol, timeframe, int(start_ts), int(end_ts)],
        ).fetchall()
    return [[str(r[0]), str(r[1]), int(r[2]), float(r[3]), float(r[4]),
             float(r[5]), float(r[6]), float(r[7]), str(r[8])] for r in rows]


def projection_sha256(rows: list[list]) -> str:
    payload = json.dumps(rows, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def contiguous_gaps(bars: list[dict], timeframe: str) -> list[tuple[int, int]]:
    """Return missing/overlapping ranges inside ascending same-tf bars.

    Contiguity contract: consecutive period-start timestamps must be exactly
    one timeframe apart. Anything else (gap OR overlap/duplicate) is listed
    as a (start, end_inclusive) defect range. Unknown timeframes are
    skipped (assertion is best-effort for unmapped tf strings).
    """
    tf_sec = TIMEFRAME_SECONDS.get(str(timeframe).strip().upper())
    if tf_sec is None:
        return []
    defects: list[tuple[int, int]] = []
    for prev, nxt in zip(bars, bars[1:]):
        delta = int(nxt["ts"]) - int(prev["ts"])
        if delta != tf_sec:
            if delta > tf_sec:
                defects.append((int(prev["ts"]) + tf_sec, int(nxt["ts"]) - tf_sec))
            else:
                defects.append((int(nxt["ts"]), int(prev["ts"]) + tf_sec - 1))
    return defects


def assert_contiguous(bars: list[dict], timeframe: str) -> None:
    """Fail LOUDLY if drained bars are not tf-contiguous (card 14cd9f40).

    Gaps/outages INSIDE served data must never be silently accepted into
    the store: raise BrokerProtocolError (internal, exit 1) naming every
    missing range. Known server-absent slots are handled upstream — the
    backward walk records the honestly-empty head range in the report
    instead of feeding gaps through here.
    """
    defects = contiguous_gaps(bars, timeframe)
    if defects:
        pretty = ", ".join(
            f"[{a}..{b}] ({datetime.fromtimestamp(a, tz=timezone.utc).isoformat()}.."
            f"{datetime.fromtimestamp(b, tz=timezone.utc).isoformat()})"
            for a, b in defects[:8]
        )
        raise BrokerProtocolError(
            f"drained {timeframe} window not contiguous: "
            f"{len(defects)} defect range(s): {pretty} — refusing to write "
            "(paging-contract violation; never silently accept gaps)"
        )


def backward_paged_fetch(client: BrokerClient, symbol: str, timeframe: str,
                         start_ts: int, end_ts: int, *,
                         page_limit: int = protocol.MAX_TRENDBARS_PER_PAGE,
                         pacing_s: float = DEFAULT_PAGE_PACING_S,
                         max_calls: int | None = None) -> dict:
    """Anchor-corrected BACKWARD walk over raw fetch-trendbars pages.

    Each raw single-page request is [start_ts, cursor_end]; the
    tail-anchored broker serves the NEWEST <=page_limit bars of that
    window, and cursor_end steps back to just below the oldest served ts.
    Pages are therefore disjoint and ascending once merged, and the walk
    terminates at the broker's honest history floor (an empty page — the
    remaining head range is returned as ``unserved_head``, never
    fabricated).

    Returns the fetch_trendbars-shaped dict downstream code already
    consumes: {"symbol", "timeframe", "start_ts", "end_ts", "bars"
    (ascending), "count", "pages", "unserved_head": [lo, hi] | None}.
    Raises BrokerProtocolError on page_limit violations, call-budget
    exhaustion, or contiguity defects (all loud, internal-class).
    """
    sym = str(symbol).strip().upper()
    tf = str(timeframe).strip().upper()
    if page_limit < 1 or page_limit > protocol.MAX_TRENDBARS_PER_PAGE:
        raise BrokerProtocolError(
            f"page_limit must be 1..{protocol.MAX_TRENDBARS_PER_PAGE}, got {page_limit}"
        )
    if end_ts < start_ts:
        raise BrokerProtocolError(f"end_ts {end_ts} < start_ts {start_ts}")
    if max_calls is None:
        tf_sec = TIMEFRAME_SECONDS.get(tf)
        if tf_sec:
            est_pages = (end_ts - start_ts + 1) // tf_sec + 1
            max_calls = max(8, est_pages * 2)  # 2x headroom over the estimate
        else:
            max_calls = 256
    bars: list[dict] = []
    pages = 0
    cursor_end = int(end_ts)
    while cursor_end >= start_ts:
        if pages >= max_calls:
            raise BrokerProtocolError(
                f"backward paging call budget exhausted: max_calls={max_calls} "
                f"for {sym} {tf} [{start_ts},{end_ts}] — split the window; "
                "this is the drain's per-pass budget, NOT a wire violation"
            )
        page = client.request("fetch-trendbars", {
            "symbol": sym, "timeframe": tf,
            "start_ts": int(start_ts), "end_ts": int(cursor_end),
            "limit": page_limit})
        pages += 1
        if pacing_s:
            time.sleep(pacing_s)
        page_bars = page.get("bars", [])
        if not page_bars:
            break  # honestly empty remaining range at the broker
        bars.extend(page_bars)
        nxt = int(page_bars[0]["ts"]) - 1
        if nxt < start_ts:
            break
        cursor_end = nxt
    bars.sort(key=lambda b: int(b["ts"]))
    assert_contiguous(bars, tf)
    tf_sec = TIMEFRAME_SECONDS.get(tf)
    unserved_head = None
    if tf_sec:
        head_hi = (int(bars[0]["ts"]) - tf_sec) if bars else int(end_ts)
        if head_hi >= start_ts:
            unserved_head = [int(start_ts), head_hi]
    return {"symbol": sym, "timeframe": tf,
            "start_ts": int(start_ts), "end_ts": int(end_ts),
            "bars": bars, "count": len(bars), "pages": pages,
            "unserved_head": unserved_head}


def run_drain(argv: list[str] | None = None) -> int:
    """CLI entry; returns the process exit code (see module docstring)."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    symbols = [s.strip().upper() for s in args.symbols if s.strip()]
    timeframes = [t.strip().upper() for t in args.timeframes if t.strip()]
    if not symbols or not timeframes:
        logger.critical("at least one --symbol and one --timeframe are required")
        return EXIT_INTERNAL
    if args.end_ts < args.start_ts:
        logger.critical("end_ts %d < start_ts %d — refusing", args.end_ts, args.start_ts)
        return EXIT_INTERNAL

    lock_path = _store_lock_path(args.db)
    free, holder = _probe_writer_lock(lock_path)
    if not free:
        # NO store writes have happened at this point — exit-3 discipline.
        pid_repr = str(holder) if holder is not None else "unreadable"
        print(
            f"DRAIN LOCKED: another writer holds {lock_path} "
            f"(holder pid={pid_repr}) — single-writer contract; exiting "
            "transient (3), no writes performed",
            file=sys.stderr,
        )
        return EXIT_TRANSIENT

    client = BrokerClient(
        args.broker_socket if args.broker_socket is not None else default_socket_path(),
        timeout_s=args.call_timeout_s,
    )

    report: dict = {
        "db": str(args.db),
        "window": {"start_ts": args.start_ts, "end_ts": args.end_ts},
        "symbols": symbols, "timeframes": timeframes,
        "passes": args.passes,
        "windows": {},
    }
    try:
        writer = MarketDuckDbWriter(args.db)
    except RuntimeError as exc:
        # Lost the race between probe and construct — same exit-3 discipline.
        print(f"DRAIN LOCKED: {exc} — exiting transient (3), no writes performed",
              file=sys.stderr)
        return EXIT_TRANSIENT

    exit_code = EXIT_OK
    rider = LifecycleRider(
        Path(args.rider_sink) if args.rider_sink not in ("disabled", "", "none") else None,
        enabled=args.rider_sink not in ("disabled", "", "none"),
    )
    try:
        rider.emit(
            "start",
            detail=f"window=[{args.start_ts},{args.end_ts}] "
                   f"symbols={','.join(symbols)} tfs={','.join(timeframes)}",
        )
        for symbol in symbols:
            for timeframe in timeframes:
                key = f"{symbol}:{timeframe}"
                win: dict = {"passes": {}}
                for pass_no in range(1, args.passes + 1):
                    try:
                        result = backward_paged_fetch(
                            client, symbol, timeframe,
                            args.start_ts, args.end_ts,
                            page_limit=args.page_limit,
                            pacing_s=args.page_pacing_s,
                        )
                    except BrokerUnavailableError as exc:
                        # Transient-style: supervisor restarts with backoff;
                        # upsert writes already committed stay (resume-safe).
                        rider.emit("error", pass_no=pass_no, detail=str(exc))
                        rider.zero_events_alarm()
                        logger.critical(
                            "pass %d broker unavailable for %s (%s) — exiting "
                            "transient (3); writes so far are committed and "
                            "resume-safe", pass_no, key, exc,
                        )
                        return EXIT_TRANSIENT
                    except BrokerProtocolError as exc:
                        if getattr(exc, "error_code", "") != protocol.E_NOT_CONNECTED:
                            # Paging-contract violations and every other wire
                            # error ARE internal — re-raise (loud, exit 1).
                            raise
                        # Bridge up, cTrader session down mid-drain — the
                        # deploy window's stated risk. protocol.py freezes
                        # E_NOT_CONNECTED as TRANSIENT: same discipline as
                        # BrokerUnavailableError (supervisor restarts with
                        # backoff; committed writes stay, resume-safe).
                        rider.emit("error", pass_no=pass_no, detail=str(exc))
                        rider.zero_events_alarm()
                        logger.critical(
                            "pass %d broker session down for %s (%s) — exiting "
                            "transient (3); writes so far are committed and "
                            "resume-safe", pass_no, key, exc,
                        )
                        return EXIT_TRANSIENT
                    written = writer.upsert_backfill_bars(symbol, timeframe, result["bars"])
                    proj = store_projection(writer, symbol, timeframe,
                                            args.start_ts, args.end_ts)
                    win["passes"][str(pass_no)] = {
                        "rpc_bars": result["count"],
                        "rpc_pages": result["pages"],
                        "unserved_head": result["unserved_head"],
                        "written": written,
                        "store_rows": len(proj),
                        "projection_sha256": projection_sha256(proj),
                    }
                    rider.emit("pass_complete", pass_no=pass_no,
                               bars_written=written, store_rows=len(proj),
                               detail=key)
                    logger.info(
                        "pass %d %s: rpc_bars=%d pages=%d written=%d store_rows=%d",
                        pass_no, key, result["count"], result["pages"],
                        written, len(proj),
                    )
                p1, p2 = win["passes"]["1"], win["passes"].get("2")
                win["zero_delta_pass2"] = (
                    p2 is not None and p1["projection_sha256"] == p2["projection_sha256"]
                )
                report["windows"][key] = win
        rider.emit("complete",
                   detail="zero_delta_pass2=" + json.dumps(
                       {k: v["zero_delta_pass2"] for k, v in report["windows"].items()}))
    finally:
        writer.close()
    # Rider completion-time alarm: zero events (disabled OR degraded) is
    # LOUD — the drain result itself is never gated by the rider.
    rider.zero_events_alarm()

    print(json.dumps(report, indent=2, sort_keys=True))
    return exit_code


def main(argv: list[str] | None = None) -> int:
    return run_drain(argv)


if __name__ == "__main__":
    sys.exit(main())
