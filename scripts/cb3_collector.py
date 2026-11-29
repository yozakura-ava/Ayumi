#!/usr/bin/env python3
"""CB3 collector — automatic gap_ledger drain (card 871b72b8).

The CB3 re-point: CB2 retired the in-engine boot-maintenance drain
(market_duckdb_writer skips it LOUDLY — 'collector re-point is CB3') and
nightly cTrader demo maintenance stalls kept leaving gap_ledger rows that
needed a MANUAL drain window. This process carries the AYUMI_COLLECTOR
semantics: it drains pending/partial gap_ledger rows from broker history
through the engine's single-writer write path, so bar history self-heals.

DESIGN (single-session + single-writer invariants, both absolute):

* Broker access is IPC ONLY: every history pull goes through the
  ctrader_broker IPC socket (``BrokerClient.fetch-trendbars``, the CB3-lite
  wire contract proven by drain_trendbars). This script NEVER opens a
  cTrader session of its own and never touches the broker process.

* Store access honors the single-writer contract: the store's flock is
  probed NON-DESTRUCTIVELY first (O_RDWR, no truncation — a holder's pid
  file survives); while the LiveWriter holds the lock the collector does
  NOTHING to the store (transient exit 3 / backoff-and-retry in daemon
  mode). All writes go through ``MarketDuckDbWriter.upsert_backfill_bars``
  — native ``source='backfill'`` + ``quality_flags={"backfill": true}``
  tagging (monitor-window hygiene per the backfill skill: tag-at-write is
  satisfied by the write path itself; this script never writes untagged).

* EXACTLY-ONCE: upserts are idempotent on (symbol, timeframe,
  timestamp_utc) — a re-drained window with no fresh data produces zero
  store delta. Ledger row_key discipline: status transitions use
  ``set_gap_status(from_statuses=('pending','partial'))`` via
  ``GapLedgerDrainer`` (Rin L3 semantics — covered ranges are superseded,
  never re-backfilled; terminal rows never re-enter; a partial depth-cap
  row re-enters on a later cycle). The collector CONSUMES gap_ledger — it
  never invents writes and never records new ledger rows.

* TRIGGER DESIGN (AC1/AC2): the collector runs as a supervised daemon that
  starts at boot AFTER the engine (systemd ordering) — the boot-maintenance
  re-point — and keeps polling, so a post-stall watcher/down transition's
  ledgered gaps drain automatically within ``--interval-s`` (default 300)
  of the single-writer lock freeing. ``--once`` runs a single cycle for
  orchestrator windows and tests.

EXIT CODES (transient-style discipline, mirrors drain_trendbars):
  0  cycle complete (report printed; empty fetches are honest 'pending',
     never errors, never fabricated)
  2  CLI usage error (argparse)
  3  TRANSIENT — single-writer lock held, OR broker unavailable, OR
     broker session down mid-drain (E_NOT_CONNECTED). Committed writes
     stay; resume-safe by design (idempotent upsert + ledger transitions).
  1  unexpected internal error / misconfiguration (incl. refusing to run
     without AYUMI_COLLECTOR=1 — the env contract that names this process
     as the collector).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "src" / "forex_bot"))
sys.path.insert(0, str(_REPO_ROOT))

from ctrader_broker import protocol  # noqa: E402
from ctrader_broker.client import BrokerClient  # noqa: E402
from ctrader_broker.config import default_socket_path  # noqa: E402
from ctrader_broker.errors import (  # noqa: E402
    BrokerProtocolError,
    BrokerUnavailableError,
)
from adapters.ctrader.collector import GapLedgerDrainer  # noqa: E402
from scripts.drain_trendbars import (  # noqa: E402  (reuse, no fork)
    _probe_writer_lock,
    _store_lock_path,
)
from storage.market_duckdb_writer import MarketDuckDbWriter  # noqa: E402

logger = logging.getLogger("ayumi.cb3.collector")

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 2
EXIT_TRANSIENT = 3

DEFAULT_INTERVAL_S = 300
MAX_BACKOFF_S = 900  # post-stall drain window: interval backoff caps here

NON_TERMINAL = ("pending", "partial")


class CollectorTransient(Exception):
    """Lock held / broker unavailable / session down — resume-safe retry."""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cb3_collector",
        description=(
            "CB3 collector daemon: automatic gap_ledger drain via broker IPC "
            "(fetch-trendbars) through the engine single-writer write path. "
            "Consumes gap_ledger; never invents writes; never opens a "
            "cTrader session (single-session rule)."
        ),
    )
    p.add_argument("--db", required=True, type=Path, help="DuckDB market store")
    p.add_argument("--once", action="store_true",
                   help="run one drain cycle and exit (orchestrator/test mode)")
    p.add_argument("--interval-s", type=int, default=DEFAULT_INTERVAL_S,
                   help=f"daemon poll interval seconds (default {DEFAULT_INTERVAL_S})")
    p.add_argument("--broker-socket", type=Path, default=None,
                   help="broker IPC socket (default: canonical root/data socket)")
    p.add_argument("--call-timeout-s", type=float, default=30.0,
                   help="per-RPC budget in seconds (default 30)")
    p.add_argument("--page-limit", type=int,
                   default=protocol.MAX_TRENDBARS_PER_PAGE,
                   help="bars per fetch-trendbars page "
                        f"(default/max {protocol.MAX_TRENDBARS_PER_PAGE})")
    p.add_argument("--max-cycles", type=int, default=None,
                   help="daemon: stop after N cycles (test hook; default unlimited)")
    return p


def ipc_window_fetch(client: BrokerClient, page_limit: int):
    """Adapt the broker IPC surface to the GapLedgerDrainer fetch seam.

    ``client`` is a BrokerClient over the ctrader_broker IPC socket — the
    ONLY broker access this collector has. Paged fetch-trendbars per the
    CB3-lite wire contract; bars served exactly as the broker has them
    (empty windows stay empty — never fabricated client-side).
    """

    def fetch(symbol, timeframe, start_ts, end_ts):
        result = client.fetch_trendbars(
            symbol, timeframe, int(start_ts), int(end_ts), page_limit=page_limit,
        )
        return list(result.get("bars") or [])

    return fetch


def drain_cycle(db_path: Path, broker_socket: Path | None, call_timeout_s: float,
                page_limit: int, cycle: int = 0) -> tuple[int, dict]:
    """One drain cycle. Returns (exit_code, report).

    Exit codes: 0 drained/no-op complete, 3 transient (lock/broker),
    1 internal (any non-transient broker/protocol error or store error).
    """
    lock_path = _store_lock_path(db_path)
    free, holder = _probe_writer_lock(lock_path)
    if not free:
        pid_repr = str(holder) if holder is not None else "unreadable"
        report = {"cycle": cycle, "phase": "skipped", "reason": "locked",
                  "lock_path": str(lock_path), "holder_pid": pid_repr}
        logger.info(
            "cycle %d: single-writer lock held (holder pid=%s) — no store "
            "access this cycle (LiveWriter owns the store; retry after it "
            "frees)", cycle, pid_repr,
        )
        return EXIT_TRANSIENT, report

    try:
        writer = MarketDuckDbWriter(db_path)
    except RuntimeError as exc:
        # Lost the race between probe and construct — same transient lane.
        report = {"cycle": cycle, "phase": "skipped", "reason": "locked",
                  "detail": str(exc)}
        logger.info("cycle %d: lock acquired by another writer mid-cycle: %s",
                    cycle, exc)
        return EXIT_TRANSIENT, report

    try:
        rows = writer.gap_rows(statuses=NON_TERMINAL)
        report: dict = {
            "cycle": cycle,
            "phase": "drain",
            "pending_rows": len(rows),
            "drain": None,
        }
        if not rows:
            logger.info("cycle %d: gap_ledger has no pending/partial rows — no-op",
                        cycle)
            report["phase"] = "noop"
            return EXIT_OK, report

        client = BrokerClient(
            broker_socket if broker_socket is not None else default_socket_path(),
            timeout_s=call_timeout_s,
        )
        try:
            # Pre-drain liveness probe (transient lane): a dead socket or a
            # down session must exit 3 BEFORE any fetch, mirroring
            # drain_trendbars' resume-safe discipline. A session that drops
            # MID-drain cannot escape the drainer's per-row isolation —
            # those rows surface as fetch-error:* and stay honestly
            # 'pending' (committed writes stay; next cycle retries).
            try:
                client.ping()
            except BrokerUnavailableError as exc:
                logger.warning(
                    "cycle %d: broker unavailable (%s) — exiting transient "
                    "before any fetch; nothing written", cycle, exc,
                )
                report.update({"phase": "transient", "reason": "broker-unavailable"})
                return EXIT_TRANSIENT, report
            except BrokerProtocolError as exc:
                if getattr(exc, "error_code", "") != protocol.E_NOT_CONNECTED:
                    raise
                logger.warning(
                    "cycle %d: broker session down (%s) — exiting transient "
                    "before any fetch; nothing written", cycle, exc,
                )
                report.update({"phase": "transient", "reason": "session-down"})
                return EXIT_TRANSIENT, report
            drainer = GapLedgerDrainer(
                writer, fetch_bars=ipc_window_fetch(client, page_limit),
            )
            try:
                report["drain"] = drainer.drain_pending()
            except BrokerUnavailableError as exc:
                logger.warning(
                    "cycle %d: broker unavailable (%s) — exiting transient; "
                    "committed writes stay (idempotent, resume-safe)",
                    cycle, exc,
                )
                report.update({"phase": "transient", "reason": "broker-unavailable"})
                return EXIT_TRANSIENT, report
            except BrokerProtocolError as exc:
                if getattr(exc, "error_code", "") != protocol.E_NOT_CONNECTED:
                    # Paging-contract violations and every other wire error
                    # ARE internal — loud, exit 1 (mirror drain_trendbars).
                    raise
                logger.warning(
                    "cycle %d: broker session down mid-drain (%s) — exiting "
                    "transient; committed writes stay (resume-safe)", cycle, exc,
                )
                report.update({"phase": "transient", "reason": "session-down"})
                return EXIT_TRANSIENT, report
        finally:
            close = getattr(client, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:  # noqa: BLE001 — IPC close is best-effort
                    pass

        drain = report["drain"] or {}
        logger.info(
            "cycle %d: examined=%d superseded=%d resolved=%d partial=%d pending=%d",
            cycle, drain.get("examined", 0), drain.get("superseded", 0),
            drain.get("resolved", 0), drain.get("partial", 0),
            drain.get("pending", 0),
        )
        return EXIT_OK, report
    finally:
        writer.close()


def run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(
        list(argv) if argv is not None else sys.argv[1:]
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    # AYUMI_COLLECTOR env contract: this process IS the collector. Running
    # without the marker would silently recreate the 'no process carries
    # AYUMI_COLLECTOR=1' T0 finding — refuse loudly instead.
    if os.environ.get("AYUMI_COLLECTOR") != "1":
        print(
            "CB3 COLLECTOR refusing to run: AYUMI_COLLECTOR=1 is not set in "
            "the environment — the env marker is the process contract that "
            "names this process as the gap_ledger collector (systemd unit "
            "sets it); export it explicitly for manual/test runs",
            file=sys.stderr,
        )
        return EXIT_INTERNAL

    if not args.db.exists():
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return EXIT_INTERNAL
    if args.interval_s < 1:
        print("error: --interval-s must be >= 1", file=sys.stderr)
        return EXIT_INTERNAL

    interval = args.interval_s
    backoff = interval
    cycles_done = 0
    last_exit = EXIT_OK
    while True:
        cycles_done += 1
        try:
            exit_code, report = drain_cycle(
                args.db, args.broker_socket, args.call_timeout_s,
                args.page_limit, cycle=cycles_done,
            )
            print(json.dumps(report, sort_keys=True, default=str), flush=True)
        except CollectorTransient as exc:  # defensive; drain_cycle returns 3s
            logger.warning("cycle %d transient: %s", cycles_done, exc)
            exit_code, report = EXIT_TRANSIENT, {}
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            # Internal errors stay LOUD but never kill the daemon: the
            # supervisor keeps the collector alive so the next cycle can
            # still drain (a crash-loop here would strand the ledger).
            logger.exception("cycle %d internal error: %s", cycles_done, exc)
            exit_code = EXIT_INTERNAL
            report = {"cycle": cycles_done, "phase": "error",
                      "detail": f"{type(exc).__name__}: {exc}"}
            print(json.dumps(report, sort_keys=True), flush=True)
        last_exit = exit_code

        if args.once:
            return exit_code

        # Transient → back off (lock held / broker down); success → normal
        # interval. Backoff caps at MAX_BACKOFF_S so the post-stall drain
        # window stays bounded (AC1).
        sleep_s = backoff if exit_code == EXIT_TRANSIENT else interval
        if exit_code == EXIT_TRANSIENT:
            backoff = min(backoff * 2, MAX_BACKOFF_S)
        else:
            backoff = interval
        time.sleep(sleep_s)

        if args.max_cycles is not None and cycles_done >= args.max_cycles:
            return last_exit


def main(argv: list[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    sys.exit(main())
