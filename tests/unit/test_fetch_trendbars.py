"""CB3-lite (card 4347c1e3) — bridge ``fetch-trendbars`` RPC + drain runner.

Stub-feed ONLY (card fence): every test here runs against an in-process
stub broker / stub feed fixture / tmp DuckDB store. NEVER the live broker,
NEVER the live store, NEVER a second cTrader session (RULE #1).

Covered surfaces (milestone M1 — RPC):
  * protocol: ``fetch-trendbars`` is a legal METHODS entry; parse_request
    accepts it; MAX_TRENDBARS_PER_PAGE is pinned.
  * client: ``BrokerClient.fetch_trendbars`` auto-paging against the FROZEN
    wire contract (protocol.py docstring) — happy path, multi-page merge,
    error-envelope mapping, paging-contract violations, per-call timeout.

Covered surfaces (M2 — drain runner): idempotent two-pass zero-delta,
fresh-gap pass-2 refill, exit-3 lock discipline, no-partial-writes.
Covered surfaces (M4 — lifecycle rider): sink-disabled noop-degrade + LOUD
zero-events log; sink-enabled events match the frozen schema below.
Covered surfaces (M5 — broker dispatcher, re-spec round): the broker-side
method table routes ``fetch-trendbars`` per the FROZEN contract — shape
errors E_BAD_REQUEST, session/unwired E_NOT_CONNECTED, disjoint ascending
paging with honest-empty gaps (stub trendbars_fn seam, in-process fakes).

============================================================================
FROZEN LIFECYCLE-RIDER SCHEMA v1 (card 4347c1e3 — frozen 2026-11-20 BEFORE
implementation; schema churn is a separate review, never an in-scope edit.
Mirrored in docs/runbooks/cb3-lite-drain-resume.md § rider schema.)
----------------------------------------------------------------------------
One JSON object per line (JSONL, UTF-8, append):
    {"v": 1, "event": "drain_lifecycle", "ts": "<ISO-8601 UTC Z>",
     "stage": "start" | "pass_complete" | "complete" | "error",
     "pass": <int|null>, "bars_written": <int|null>,
     "store_rows": <int|null>, "detail": "<str>"}
Rules:
  * EXACTLY these keys, no extras, no omissions (nulls allowed where the
    stage has no value).
  * stage enum is exactly the four values above.
  * The rider is EMIT-ONLY: any emit failure degrades to noop + LOUD log;
    it NEVER blocks, aborts, or gates the drain result.
  * When zero events were emitted at drain end (sink disabled OR degraded),
    a LOUD critical log line "zero lifecycle events seen" MUST fire.
============================================================================
"""

from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime, timezone

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)
from pathlib import Path
from types import SimpleNamespace
from typing import Callable
from unittest.mock import MagicMock

import pytest
from adapters.ctrader.protocols import SessionState
from ctrader_broker import protocol
from ctrader_broker.client import BrokerClient
from ctrader_broker.config import BrokerConfig
from ctrader_broker.errors import (
    BrokerBadRequestError,
    BrokerNotConnectedError,
    BrokerProtocolError,
    BrokerUnavailableError,
)
from ctrader_broker.session_owner import BrokerSessionOwner


# ── Stub broker (stateful; one request per connection, like the real client) ─


class StubBroker:
    """In-process unix-socket broker stub answering via a handler fn.

    ``handler(method, params) -> dict`` returns the RESULT payload; raise
    ``BrokerProtocolError``-shaped errors by returning ``{"__error__": (code,
    message)}`` — the stub encodes the envelope accordingly. Never touches
    the live broker; no cTrader imports anywhere.
    """

    def __init__(self, sock_path: Path, handler: Callable[[str, dict], dict]) -> None:
        self.seen: list[tuple[str, dict]] = []
        self._handler = handler
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(sock_path))
        self._srv.listen(4)
        self._srv.settimeout(0.25)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if b"\n" not in buf:
                    continue
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                method = str(req.get("method"))
                params = req.get("params") or {}
                self.seen.append((method, params))
                result = self._handler(method, params)
                if isinstance(result, dict) and "__error__" in result:
                    code, message = result["__error__"]
                    frame = {"v": 1, "id": req.get("id", "c1"), "ok": False,
                             "error": {"code": code, "message": message}}
                else:
                    frame = {"v": 1, "id": req.get("id", "c1"), "ok": True,
                             "result": result}
                try:
                    conn.sendall((json.dumps(frame) + "\n").encode("utf-8"))
                except OSError:
                    pass  # client gave up (timeout) — normal, not a stub bug

    def close(self) -> None:
        self._stop.set()
        self._srv.close()
        self._thread.join(timeout=2)


def page_result(bars: list[dict], *, has_more: bool, next_start_ts: int | None,
                as_of: str = "2026-11-20T21:00:00Z") -> dict:
    return {
        "symbol": "EURUSD", "timeframe": "M5",
        "start_ts": bars[0]["ts"] if bars else 0,
        "end_ts": bars[-1]["ts"] if bars else 0,
        "bars": bars, "count": len(bars),
        "has_more": has_more, "next_start_ts": next_start_ts,
        "as_of": as_of,
    }


def bar(ts: int, close: float = 1.0) -> dict:
    return {"ts": ts, "open": close, "high": close + 0.1,
            "low": close - 0.1, "close": close, "volume": 0.0}


# ── Protocol surface ─────────────────────────────────────────────────────────


def test_fetch_trendbars_in_protocol_methods() -> None:
    assert "fetch-trendbars" in protocol.METHODS
    method, params, _req_id = protocol.parse_request(
        protocol.encode_request("fetch-trendbars", {"symbol": "EURUSD"})
    )
    assert method == "fetch-trendbars"
    assert params == {"symbol": "EURUSD"}


def test_page_cap_pinned() -> None:
    # The 64 KB frame cap must never be trippable by one page.
    assert protocol.MAX_TRENDBARS_PER_PAGE == 500  # LOW-1 r2: exact pin — the freeze lives here, not in prose


# ── Client: happy path + paging ──────────────────────────────────────────────


def test_client_fetch_trendbars_single_page(tmp_path) -> None:
    bars = [bar(100), bar(300), bar(500)]  # ascending — the contract is enforced
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: page_result(bars, has_more=False, next_start_ts=None),
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        res = client.fetch_trendbars("EURUSD", "M5", 0, 9999)
    finally:
        stub.close()
    assert stub.seen == [(
        "fetch-trendbars",
        {"symbol": "EURUSD", "timeframe": "M5", "start_ts": 0,
         "end_ts": 9999, "limit": protocol.MAX_TRENDBARS_PER_PAGE},
    )]
    assert res["count"] == 3
    assert res["pages"] == 1
    assert [b["ts"] for b in res["bars"]] == [100, 300, 500]


def test_client_fetch_trendbars_autopages_and_merges(tmp_path) -> None:
    # 5 bars served 2 per page across a cursor walk → 3 pages, merged.
    all_bars = [bar(100 * i, 1.0 + i / 10) for i in range(5)]

    def handler(method: str, params: dict) -> dict:
        assert method == "fetch-trendbars"
        start, end, limit = params["start_ts"], params["end_ts"], params["limit"]
        window = [b for b in all_bars if start <= b["ts"] <= end][:limit]
        nxt = window[-1]["ts"] + 1 if len(window) == limit and window[-1]["ts"] < end else None
        return page_result(window, has_more=nxt is not None, next_start_ts=nxt)

    stub = StubBroker(tmp_path / "b.sock", handler)
    try:
        client = BrokerClient(tmp_path / "b.sock")
        res = client.fetch_trendbars("eurusd", "m5", 0, 10_000, page_limit=2)
    finally:
        stub.close()
    assert res["pages"] == 3
    assert res["count"] == 5
    assert [b["ts"] for b in res["bars"]] == [0, 100, 200, 300, 400]
    # Cursor walked strictly forward.
    starts = [p["start_ts"] for (_m, p) in stub.seen]
    assert starts == sorted(set(starts)) and len(starts) == 3


# ── Client: error mapping + contract violations ──────────────────────────────


def test_client_error_envelope_e_bad_request(tmp_path) -> None:
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: {"__error__": ("E_BAD_REQUEST", "end_ts < start_ts")},
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError) as excinfo:
            client.fetch_trendbars("EURUSD", "M5", 100, 0)
    finally:
        stub.close()
    assert excinfo.value.error_code == "E_BAD_REQUEST"


def test_client_error_envelope_e_not_connected(tmp_path) -> None:
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: {"__error__": ("E_NOT_CONNECTED", "session down")},
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError) as excinfo:
            client.fetch_trendbars("EURUSD", "M5", 0, 100)
    finally:
        stub.close()
    assert excinfo.value.error_code == "E_NOT_CONNECTED"


def test_client_absent_socket_is_unavailable(tmp_path) -> None:
    client = BrokerClient(tmp_path / "missing.sock")
    with pytest.raises(BrokerUnavailableError):
        client.fetch_trendbars("EURUSD", "M5", 0, 100)


def test_client_timeout_narrows_budget_and_restores(tmp_path) -> None:
    def slow(method: str, params: dict) -> dict:
        time.sleep(1.0)
        return page_result([], has_more=False, next_start_ts=None)

    stub = StubBroker(tmp_path / "b.sock", slow)
    try:
        client = BrokerClient(tmp_path / "b.sock")  # default 2s budget
        with pytest.raises(BrokerUnavailableError):
            client.fetch_trendbars("EURUSD", "M5", 0, 100, timeout_s=0.2)
        # Per-call budget must not leak into the client default.
        assert client._timeout == protocol.DEFAULT_CLIENT_TIMEOUT_S
    finally:
        stub.close()


def test_client_has_more_without_next_start_ts_violation(tmp_path) -> None:
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: page_result([bar(5)], has_more=True, next_start_ts=None),
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="paging contract"):
            client.fetch_trendbars("EURUSD", "M5", 0, 100)
    finally:
        stub.close()


def test_client_has_more_false_with_next_start_ts_violation(tmp_path) -> None:
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: page_result([bar(5)], has_more=False, next_start_ts=6),
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="paging contract"):
            client.fetch_trendbars("EURUSD", "M5", 0, 100)
    finally:
        stub.close()


def test_client_non_ascending_across_pages_violation(tmp_path) -> None:
    def handler(method: str, params: dict) -> dict:
        if params["start_ts"] == 0:
            return page_result([bar(1), bar(2)], has_more=True, next_start_ts=1)
        return page_result([bar(2), bar(3)], has_more=False, next_start_ts=None)

    stub = StubBroker(tmp_path / "b.sock", handler)
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="non-ascending"):
            client.fetch_trendbars("EURUSD", "M5", 0, 100)
    finally:
        stub.close()


def test_client_out_of_window_bar_violation(tmp_path) -> None:
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: page_result([bar(999)], has_more=False, next_start_ts=None),
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="outside requested window"):
            client.fetch_trendbars("EURUSD", "M5", 0, 100)
    finally:
        stub.close()


def test_client_missing_bars_list_violation(tmp_path) -> None:
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: {"symbol": "EURUSD", "has_more": False, "next_start_ts": None},
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="missing bars list"):
            client.fetch_trendbars("EURUSD", "M5", 0, 100)
    finally:
        stub.close()


def test_client_max_pages_guard(tmp_path) -> None:
    def endless(method: str, params: dict) -> dict:
        ts = params["start_ts"]
        return page_result([bar(ts)], has_more=True, next_start_ts=ts + 1)

    stub = StubBroker(tmp_path / "b.sock", endless)
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="max_pages"):
            client.fetch_trendbars("EURUSD", "M5", 0, 10_000, max_pages=4)
    finally:
        stub.close()


# ── M2: drain runner (scripts/drain_trendbars.py — stub feed, tmp store) ─────


import drain_trendbars  # noqa: E402 — pytest.ini pythonpath includes scripts/
import fcntl  # noqa: E402
import os  # noqa: E402
from storage.market_duckdb_writer import MarketDuckDbWriter  # noqa: E402


def make_feed_handler(bars_cell: list, *, page_limit_default: int = 5):
    """Deterministic stub feed: serves ``bars_cell[0]`` over fetch-trendbars
    with real pagination. Honors the drain's BACKWARD tail-anchored paging
    contract: each page returns the NEWEST ``limit`` bars of the requested
    window (client steps cursor_end back below the oldest served ts).
    Mutate ``bars_cell[0]`` to simulate a fresh gap appearing between passes
    (the writer-stop edge case)."""

    def handler(method: str, params: dict) -> dict:
        assert method == "fetch-trendbars"
        start, end, limit = (
            params["start_ts"], params["end_ts"], params["limit"],
        )
        window = sorted(
            (b for b in bars_cell[0] if start <= b["ts"] <= end),
            key=lambda b: b["ts"],
        )
        page = window[-limit:] if limit > 0 else []  # tail-anchored: newest last
        nxt = (window[-1]["ts"] + 1
               if len(window) > len(page) and window[0]["ts"] >= start else None)
        return page_result(page, has_more=nxt is not None, next_start_ts=nxt)

    return handler


def drain_args(db: Path, sock: Path, start: int, end: int,
               *, symbol: str = "BTCUSD", timeframe: str = "M5",
               rider_sink: str | None = None) -> list[str]:
    argv = [
        "--db", str(db), "--symbol", symbol, "--timeframe", timeframe,
        "--start-ts", str(start), "--end-ts", str(end),
        "--broker-socket", str(sock), "--passes", "2",
        "--page-limit", "5",  # exercise real pagination deterministically
    ]
    if rider_sink is not None:
        argv += ["--rider-sink", rider_sink]
    return argv


def test_drain_two_pass_zero_delta(tmp_path, capsys) -> None:
    start, end = 1_000_000, 1_000_000 + 11 * 300  # 12 contiguous M5 slots
    bars_cell = [[bar(start + i * 300, 1.0 + i / 100) for i in range(12)]]
    stub = StubBroker(tmp_path / "b.sock", make_feed_handler(bars_cell))
    db = tmp_path / "store.duckdb"
    try:
        assert drain_trendbars.run_drain(drain_args(db, tmp_path / "b.sock", start, end)) == 0
    finally:
        stub.close()
    rep1 = json.loads(capsys.readouterr().out)
    win = rep1["windows"]["BTCUSD:M5"]
    # Zero-delta on the SECOND pass: identical projection hashes, row counts.
    assert win["zero_delta_pass2"] is True
    assert win["passes"]["1"]["projection_sha256"] == win["passes"]["2"]["projection_sha256"]
    assert win["passes"]["2"]["store_rows"] == 12
    # Second FULL run: zero-delta again — byte-identical store projection.
    with MarketDuckDbWriter(db) as w:
        before = drain_trendbars.store_projection(w, "BTCUSD", "M5", start, end)
    stub2 = StubBroker(tmp_path / "b2.sock", make_feed_handler(bars_cell))
    try:
        assert drain_trendbars.run_drain(drain_args(db, tmp_path / "b2.sock", start, end)) == 0
    finally:
        stub2.close()
    rep2 = json.loads(capsys.readouterr().out)
    with MarketDuckDbWriter(db) as w:
        after = drain_trendbars.store_projection(w, "BTCUSD", "M5", start, end)
    assert before == after  # zero-delta across runs — the idempotency AC
    assert rep2["windows"]["BTCUSD:M5"]["zero_delta_pass2"] is True


def test_drain_fills_fresh_gap_in_pass2(tmp_path, capsys) -> None:
    # Writer-stop edge case: a fresh gap appears BETWEEN passes; pass 2
    # drains it BY DESIGN — never an error, reported honestly.
    start, end = 0, 3_500
    bars_cell = [[bar(start + i * 300, 1.0) for i in range(6)]]  # 6 bars
    requests = {"n": 0}

    def handler(method: str, params: dict) -> dict:
        requests["n"] += 1
        if requests["n"] > 2:  # pass 1 consumed exactly 2 pages (5+1 bars)
            bars_cell[0] = [bar(start + i * 300, 1.0) for i in range(12)]
        return make_feed_handler(bars_cell)(method, params)

    stub = StubBroker(tmp_path / "b.sock", handler)
    db = tmp_path / "store.duckdb"
    try:
        assert drain_trendbars.run_drain(drain_args(db, tmp_path / "b.sock", start, end)) == 0
    finally:
        stub.close()
    rep = json.loads(capsys.readouterr().out)
    win = rep["windows"]["BTCUSD:M5"]
    assert win["passes"]["1"]["store_rows"] == 6
    # written counts UPSERTS EXECUTED (6 re-covered + 6 fresh), not net-new
    # rows — net-new shows in store_rows and the projection hash.
    assert win["passes"]["2"]["rpc_bars"] == 12
    assert win["passes"]["2"]["written"] == 12
    assert win["passes"]["2"]["store_rows"] == 12
    assert win["zero_delta_pass2"] is False  # honestly reported, not an error


def test_exit3_when_lock_held_no_partial_writes(tmp_path, capsys) -> None:
    db = tmp_path / "locked.duckdb"
    lock_path = drain_trendbars._store_lock_path(db)
    release = threading.Event()

    def holder() -> None:
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())  # fleet pid convention
        release.wait(10)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    time.sleep(0.2)
    try:
        rc = drain_trendbars.run_drain(drain_args(db, tmp_path / "unused.sock", 0, 100))
    finally:
        release.set()
        thread.join(timeout=2)
    assert rc == 3
    err = capsys.readouterr().err
    assert "DRAIN LOCKED" in err
    assert f"holder pid={os.getpid()}" in err
    # No partial store writes: the DuckDB file itself was never created.
    assert not db.exists()


def test_exit3_broker_unavailable_mid_drain(tmp_path, capsys) -> None:
    db = tmp_path / "store.duckdb"
    rc = drain_trendbars.run_drain(drain_args(db, tmp_path / "missing.sock", 0, 100))
    assert rc == 3
    with MarketDuckDbWriter(db) as w:
        assert drain_trendbars.store_projection(w, "BTCUSD", "M5", 0, 100) == []


def test_exit3_broker_session_down_mid_drain(tmp_path, capsys) -> None:
    # Wire E_NOT_CONNECTED (bridge up, cTrader session down mid-drain) is
    # TRANSIENT per protocol.py's frozen classification — the drain exits
    # 3 (supervisor restarts with backoff), NOT 1 ("internal error").
    # This is the deploy window's stated risk (r1 review MEDIUM-1b).
    def handler(method: str, params: dict) -> dict:
        return {"__error__": (protocol.E_NOT_CONNECTED, "session down, retry later")}

    stub = StubBroker(tmp_path / "b.sock", handler)
    db = tmp_path / "store.duckdb"
    sink = tmp_path / "ops" / "lifecycle.jsonl"
    try:
        rc = drain_trendbars.run_drain(
            drain_args(db, tmp_path / "b.sock", 0, 100, rider_sink=str(sink)))
    finally:
        stub.close()
    assert rc == 3
    # No fabricated rows: the failed fetch wrote nothing.
    with MarketDuckDbWriter(db) as w:
        assert drain_trendbars.store_projection(w, "BTCUSD", "M5", 0, 100) == []
    # Rider carried the error stage under the frozen schema before exiting.
    lines = [json.loads(l) for l in sink.read_text().splitlines()]
    assert [e["stage"] for e in lines] == ["start", "error"]
    assert set(lines[-1].keys()) == set(drain_trendbars.RIDER_KEYS)


def test_drain_usage_error_is_argparse_exit2(tmp_path) -> None:
    with pytest.raises(SystemExit) as excinfo:
        drain_trendbars.run_drain(["--db", str(tmp_path / "x.duckdb")])
    assert excinfo.value.code == 2


# ── M4: lifecycle rider (emit-only, frozen schema v1, noop-degrade) ──────────


from datetime import datetime, timezone  # noqa: E402


def test_rider_enabled_events_match_frozen_schema(tmp_path, capsys) -> None:
    start, end = 0, 1_500
    bars_cell = [[bar(start + i * 300, 1.0) for i in range(6)]]
    stub = StubBroker(tmp_path / "b.sock", make_feed_handler(bars_cell))
    db = tmp_path / "store.duckdb"
    sink = tmp_path / "ops" / "lifecycle.jsonl"
    try:
        rc = drain_trendbars.run_drain(
            drain_args(db, tmp_path / "b.sock", start, end,
                       rider_sink=str(sink)))
    finally:
        stub.close()
    assert rc == 0
    lines = [json.loads(l) for l in sink.read_text().splitlines()]
    # start, pass_complete ×2, complete — in order.
    assert [e["stage"] for e in lines] == [
        "start", "pass_complete", "pass_complete", "complete",
    ]
    for e in lines:
        # FROZEN schema v1: EXACTLY these keys, no extras, no omissions.
        assert set(e.keys()) == set(drain_trendbars.RIDER_KEYS)
        assert e["v"] == 1 and e["event"] == "drain_lifecycle"
        assert e["stage"] in drain_trendbars.RIDER_STAGES
        assert e["ts"].endswith("Z")
        datetime.fromisoformat(e["ts"].replace("Z", "+00:00"))  # parseable
    assert lines[1]["pass"] == 1 and lines[2]["pass"] == 2
    # bars_written = UPSERTS EXECUTED (idempotent re-pulls count); net-new
    # rows show as store_rows delta — zero-delta is the identical sha256.
    assert lines[2]["bars_written"] == 6
    assert lines[2]["store_rows"] == 6


def test_rider_disabled_loud_zero_events_log(tmp_path, capsys, caplog) -> None:
    start, end = 0, 2_000
    bars_cell = [[bar(start, 1.0), bar(start + 300, 1.1)]]
    stub = StubBroker(tmp_path / "b.sock", make_feed_handler(bars_cell))
    db = tmp_path / "store.duckdb"
    try:
        rc = drain_trendbars.run_drain(
            drain_args(db, tmp_path / "b.sock", start, end))  # default: disabled
    finally:
        stub.close()
    assert rc == 0  # drain COMPLETES
    assert "zero lifecycle events seen" in caplog.text
    assert "sink disabled" in caplog.text


def test_rider_emit_failure_degrades_and_drain_completes(tmp_path, capsys,
                                                         caplog) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("x")  # a FILE where the sink's parent dir should be
    sink = blocker / "sub" / "events.jsonl"
    start, end = 0, 2_000
    bars_cell = [[bar(start, 1.0), bar(start + 300, 1.1)]]
    stub = StubBroker(tmp_path / "b.sock", make_feed_handler(bars_cell))
    db = tmp_path / "store.duckdb"
    try:
        rc = drain_trendbars.run_drain(
            drain_args(db, tmp_path / "b.sock", start, end,
                       rider_sink=str(sink)))
    finally:
        stub.close()
    # Emit path is unwritable — the drain must STILL complete, never gate.
    assert rc == 0
    assert "LIFECYCLE RIDER degraded" in caplog.text
    assert "zero lifecycle events seen" in caplog.text
    rep = json.loads(capsys.readouterr().out)
    assert rep["windows"]["BTCUSD:M5"]["passes"]["1"]["store_rows"] == 2


def test_rider_schema_doc_pinned_in_runbook() -> None:
    """The frozen schema doc and the code must agree — neither churns alone."""
    repo_root = Path(__file__).resolve().parents[2]
    runbook = (repo_root / "docs" / "runbooks" / "cb3-lite-drain-resume.md")
    text = runbook.read_text(encoding="utf-8")
    for stage in drain_trendbars.RIDER_STAGES:
        assert f'"{stage}"' in text
    for key in drain_trendbars.RIDER_KEYS:
        assert f'"{key}"' in text
    assert "zero lifecycle events seen" in text
    assert "FROZEN schema v1" in text


# ── M5: broker-side dispatcher wiring (session_owner.build_dispatcher) ──────
# Re-spec round (card 4347c1e3): session_owner.py joined allowed_files. These
# tests pin the SERVER side of the frozen contract with an in-process fake
# session + stub trendbars_fn seam (RULE #1: never a live broker/session).


class FakeSession:
    """Programmable cTraderSession stand-in (trimmed from test_account_method)."""

    def __init__(self) -> None:
        self._state = SessionState.DISCONNECTED

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def is_operational(self) -> bool:
        return self._state in (SessionState.CONNECTED, SessionState.SUBSCRIBED)

    def connect(self) -> bool:
        self._state = SessionState.CONNECTED
        return True

    def disconnect(self) -> None:
        self._state = SessionState.DISCONNECTED


def make_owner(
    tmp_path: Path,
    session: FakeSession,
    *,
    trendbars_fn=None,
) -> BrokerSessionOwner:
    config = BrokerConfig(
        root=tmp_path,
        token_check_interval_s=3600.0,
        watch_interval_s=0.05,
        reconnect_base_s=0.05,
        reconnect_cap_s=0.2,
    )
    store = MagicMock()
    store.get.return_value = SimpleNamespace(
        client_id="c", client_secret="s",
        access_token="t", refresh_token="r",
        account_id=ACCT_SLOT_A, trader_login=ACCT_SLOT_A, expires_at=None,
    )
    lifecycle = MagicMock()
    lifecycle.expires_at = datetime.now(timezone.utc)
    lifecycle.ensure_valid.return_value = "t"
    return BrokerSessionOwner(
        config,
        session_factory=lambda: session,
        credential_store=store,
        token_lifecycle=lifecycle,
        trendbars_fn=trendbars_fn,
        halt_cb=None,
    )


def drive(owner: BrokerSessionOwner, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        owner.fire_due()
        if owner.stop_requested:
            return
        time.sleep(0.01)


class TrendbarsStub:
    """Wire-shape stub for the session_owner ``trendbars_fn`` seam.

    Returns the first ``limit`` configured rows AS SERVED (no window
    filtering — the HANDLER owns the window invariant); records every call.
    """

    def __init__(self, rows: list[dict]) -> None:
        self.rows = list(rows)
        self.calls: list[dict] = []

    def __call__(self, session, symbol, timeframe, start_ts, end_ts, *, limit):
        self.calls.append({
            "symbol": symbol, "timeframe": timeframe,
            "start_ts": start_ts, "end_ts": end_ts, "limit": limit,
        })
        return [dict(r) for r in self.rows[:limit]]


def _req(**over) -> dict:
    """One valid fetch-trendbars request shape; kwargs override fields."""
    params: dict = {"symbol": "EURUSD", "timeframe": "M5",
                    "start_ts": 0, "end_ts": 10_000, "limit": 2}
    params.update(over)
    return params


def test_dispatcher_routes_fetch_trendbars_contract_payload(tmp_path) -> None:
    rows = [bar(1000, 1.0), bar(2000, 1.1), bar(3000, 1.2), bar(4000, 1.3)]
    stub = TrendbarsStub(rows)
    owner = make_owner(tmp_path, FakeSession(), trendbars_fn=stub)
    owner.start()
    drive(owner, 0.4)
    payload = owner.build_dispatcher()("fetch-trendbars", _req(limit=2))
    # EXACT key set — no fabricated fields beyond the frozen contract.
    assert set(payload.keys()) == {
        "symbol", "timeframe", "start_ts", "end_ts",
        "bars", "count", "has_more", "next_start_ts", "as_of",
    }
    assert payload["symbol"] == "EURUSD" and payload["timeframe"] == "M5"
    assert payload["count"] == 2
    assert [b["ts"] for b in payload["bars"]] == [1000, 2000]
    assert payload["has_more"] is True
    # next_start_ts = first UNSERVED bar's ts — the client's next cursor.
    assert payload["next_start_ts"] == 3000
    as_of = datetime.fromisoformat(payload["as_of"])  # real ISO-8601 UTC
    assert as_of.tzinfo is not None
    json.dumps(payload)  # wire-safe: every value JSON-serializable
    # Seam contract: the fn is asked for limit+1 rows (has_more detection).
    assert stub.calls[0]["limit"] == 3
    assert stub.calls[0]["symbol"] == "EURUSD"


def test_dispatcher_fetch_trendbars_paging_roundtrip_disjoint(tmp_path) -> None:
    """Two sequential pages over one window: disjoint, ascending, terminates."""
    stub = TrendbarsStub([bar(1000), bar(2000), bar(3000)])
    owner = make_owner(tmp_path, FakeSession(), trendbars_fn=stub)
    owner.start()
    drive(owner, 0.4)
    d = owner.build_dispatcher()
    p1 = d("fetch-trendbars", _req(limit=2))
    assert p1["has_more"] is True
    assert p1["next_start_ts"] == 3000
    assert [b["ts"] for b in p1["bars"]] == [1000, 2000]
    # The client replays next_start_ts as the next page's start_ts.
    p2 = d("fetch-trendbars", _req(start_ts=3000, limit=2))
    assert p2["has_more"] is False
    assert p2["next_start_ts"] is None
    assert [b["ts"] for b in p2["bars"]] == [3000]
    ts1 = [b["ts"] for b in p1["bars"]]
    ts2 = [b["ts"] for b in p2["bars"]]
    assert ts1 + ts2 == sorted(ts1 + ts2)  # ascending across pages
    assert set(ts1).isdisjoint(ts2)  # pages DISJOINT


def test_dispatcher_fetch_trendbars_exhausts_window_no_more(tmp_path) -> None:
    stub = TrendbarsStub([bar(1000), bar(2000)])
    owner = make_owner(tmp_path, FakeSession(), trendbars_fn=stub)
    owner.start()
    drive(owner, 0.4)
    payload = owner.build_dispatcher()("fetch-trendbars", _req(limit=2))
    assert payload["count"] == 2
    assert payload["has_more"] is False
    assert payload["next_start_ts"] is None  # FROZEN: null when exhausted


def test_dispatcher_fetch_trendbars_fail_closed_session_down(tmp_path) -> None:
    # Never started: session DISCONNECTED → connected=False → E_NOT_CONNECTED.
    owner = make_owner(tmp_path, FakeSession(), trendbars_fn=TrendbarsStub([]))
    with pytest.raises(BrokerNotConnectedError):
        owner.build_dispatcher()("fetch-trendbars", _req())


def test_dispatcher_fetch_trendbars_unwired_transient(tmp_path) -> None:
    # Connected session but no trendbars source wired → transient config
    # error under the same E_NOT_CONNECTED class (positions_fn precedent).
    owner = make_owner(tmp_path, FakeSession(), trendbars_fn=None)
    owner.start()
    drive(owner, 0.4)
    with pytest.raises(BrokerNotConnectedError):
        owner.build_dispatcher()("fetch-trendbars", _req())


def test_dispatcher_fetch_trendbars_bad_request_shapes(tmp_path) -> None:
    owner = make_owner(tmp_path, FakeSession(), trendbars_fn=TrendbarsStub([]))
    owner.start()
    drive(owner, 0.4)
    d = owner.build_dispatcher()
    bad_shapes = [
        _req(symbol=""), _req(symbol="   "),
        _req(timeframe=""), _req(timeframe="M7"), _req(timeframe=None),
        _req(start_ts=1.5), _req(start_ts="0"), _req(end_ts=True),
        _req(start_ts=5000, end_ts=1000),
        _req(limit=0), _req(limit=501), _req(limit="2"),
    ]
    for params in bad_shapes:
        with pytest.raises(BrokerBadRequestError):
            d("fetch-trendbars", params)


def test_dispatcher_fetch_trendbars_gaps_honestly_empty(tmp_path) -> None:
    """Out-of-window rows from the source are dropped — never fabricated in."""
    stub = TrendbarsStub([bar(-500), bar(1000), bar(2000), bar(99_000)])
    owner = make_owner(tmp_path, FakeSession(), trendbars_fn=stub)
    owner.start()
    drive(owner, 0.4)
    payload = owner.build_dispatcher()("fetch-trendbars", _req(limit=10))
    assert [b["ts"] for b in payload["bars"]] == [1000, 2000]
    assert payload["count"] == 2
    assert payload["has_more"] is False
    assert payload["next_start_ts"] is None
