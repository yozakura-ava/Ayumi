"""Scoped tests for the cTrader collector (card 52ade59e).

Fully offline: the DB layer is exercised through fake connections and the
shared-feed attach path through stub feed/listeners. No live cTrader or
PostgreSQL access.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from adapters.ctrader.collector import (
    CollectorStore,
    GapDetector,
    M1Aggregator,
    MarketDataCollector,
    OpsAlerter,
    RollupAggregator,
    SequentialBackfillQueue,
)

UTC = timezone.utc


class FakeCursor:
    def __init__(self, log, results):
        self.log = log
        self.results = results
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        head = sql.split()[0]
        self.log.append((head, params))
        for needle, rows in self.results.items():
            if needle in sql:
                self._result = rows
                return

    def fetchone(self):
        rows = self._result
        self._result = None
        if not rows:
            return None
        return rows[0]

    def fetchall(self):
        rows = self._result
        self._result = None
        return list(rows or [])

    def executemany(self, sql, rows):
        self.log.append(("executemany:" + sql.split()[2], rows))


class FakeConn:
    def __init__(self, log=None, results=None):
        self.log = log if log is not None else []
        self.results = results or {}
        self.closed = 0
        self.commits = 0

    def cursor(self):
        return FakeCursor(self.log, self.results)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


@pytest.fixture
def alerter(tmp_path):
    return OpsAlerter(path=tmp_path / "ops" / "alerts.jsonl")


@pytest.fixture
def store(alerter):
    conn = FakeConn(results={"instruments": [(5,)]})
    return CollectorStore(connect=lambda: conn, alerter=alerter), conn


# -- resolve_dsn / credentials --


def test_resolve_dsn_prefers_env(monkeypatch):
    monkeypatch.setenv("AYUMI_DATABASE_URL", "postgresql://x")
    from adapters.ctrader.collector import resolve_dsn

    assert resolve_dsn() == "postgresql://x"


def test_resolve_dsn_from_credential_file(monkeypatch, tmp_path):
    from adapters.ctrader import collector as col

    cred = tmp_path / "creds.txt"
    cred.write_text("ayumi_admin: s3cret" + chr(10) + "other: x" + chr(10), encoding="utf-8")
    monkeypatch.delenv("AYUMI_DATABASE_URL", raising=False)
    monkeypatch.setattr(col, "CREDENTIAL_FILE", str(cred))
    dsn = col.resolve_dsn()
    assert "user=ayumi_admin" in dsn
    assert "s3cret" in dsn  # functional; module never logs it

# -- tick pipeline --


class Tick:
    def __init__(self, symbol, bid, ask, ts):
        self.symbol = symbol
        self.bid = bid
        self.ask = ask
        self.timestamp = ts


def test_ticks_batch_to_ticks_raw(store):
    st, conn = store
    c = MarketDataCollector(st)
    t0 = datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)
    c.on_tick(Tick("EURUSD", 1.1, 1.10002, t0))
    c.on_tick(Tick("EURUSD", 1.10001, 1.10003, t0 + timedelta(seconds=1)))
    c.flush_ticks()
    writes = [e for e in conn.log if e[0].startswith("executemany:ticks_raw")]
    assert writes, "ticks must land in ticks_raw"
    rows = writes[0][1]
    assert len(rows) == 2
    assert rows[0][6] == "live"  # source column


def test_m1_bar_closes_on_minute_boundary(store):
    st, conn = store
    c = MarketDataCollector(st)
    t0 = datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)
    c.on_tick(Tick("EURUSD", 1.10, 1.1002, t0))
    c.on_tick(Tick("EURUSD", 1.11, 1.1102, t0 + timedelta(seconds=59)))
    c.on_tick(Tick("EURUSD", 1.12, 1.1202, t0 + timedelta(minutes=1, seconds=1)))
    bars = [e for e in conn.log if e[0].startswith("executemany:bars")]
    assert bars, "closed M1 bar must upsert"
    row = bars[-1][1][-1]
    assert row[1] == "M1"
    assert row[2] == t0.replace(second=0, microsecond=0)


# -- rollup --


def test_rollup_closes_m5_on_bucket_boundary(store):
    st, conn = store
    c = MarketDataCollector(st)
    base = datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)
    for i in range(5):
        c.on_m1_closed({
            "symbol": "EURUSD", "timeframe": "M1",
            "ts": base + timedelta(minutes=i),
            "o": 1.0, "h": 1.2, "l": 0.9, "c": 1.1, "volume": 3.0,
        })
    bars = [e for e in conn.log if e[0].startswith("executemany:bars")]
    tfs = {row[1][0][1] for row in bars}
    assert "M5" in tfs
    m5 = [r for r in bars if r[1][0][1] == "M5"][0][1][0]
    assert m5[2] == base
    assert m5[7] == 15.0  # volume sums 5 x 3


def test_rollup_h1_alignment():
    roll = RollupAggregator()
    closed = []
    base = datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)
    for i in range(60):
        closed += roll.add_m1({
            "symbol": "X", "ts": base + timedelta(minutes=i),
            "o": 1, "h": 1, "l": 1, "c": 1, "volume": 1,
        })
    assert any(b["timeframe"] == "H1" and b["ts"] == base for b in closed)


# -- gap detection + sequential backfill --


def test_gap_detection_enqueues_backfill(store):
    st, conn = store
    conn.results["SELECT max"] = [(datetime(2026, 11, 11, 11, 0, 0, tzinfo=UTC),)]
    q = SequentialBackfillQueue(st)
    g = GapDetector(st, q)
    ts = datetime(2026, 11, 11, 13, 0, 0, tzinfo=UTC)
    assert g.on_bar_close("EURUSD", "H1", ts) is True
    item = q._q.get_nowait()
    assert item[0] == "EURUSD"
    assert item[2] == datetime(2026, 11, 11, 11, 0, 0, tzinfo=UTC)


def test_no_gap_on_continuous_bars(store):
    st, conn = store
    conn.results["SELECT max"] = [(datetime(2026, 11, 11, 12, 59, 0, tzinfo=UTC),)]
    q = SequentialBackfillQueue(st)
    g = GapDetector(st, q)
    assert g.on_bar_close(
        "EURUSD", "M1", datetime(2026, 11, 11, 13, 0, 0, tzinfo=UTC)
    ) is False


def test_backfill_records_actual_depth_in_backfill_log(store):
    st, conn = store
    t_start = datetime(2026, 11, 1, tzinfo=UTC)
    t_end = datetime(2026, 11, 11, tzinfo=UTC)
    fetched = [
        {"ts": datetime(2026, 11, 5, 3, tzinfo=UTC), "bid": 1.0, "ask": 1.1},
        {"ts": datetime(2026, 11, 9, 4, tzinfo=UTC), "bid": 1.0, "ask": 1.1},
    ]
    q = SequentialBackfillQueue(st, history_fetch=lambda s, a, b: fetched)
    q._pull("EURUSD", "M1", t_start, t_end, "probe")
    entries = [e for e in conn.log if e[0].startswith("executemany:backfill_log")]
    assert entries, "backfill_log must record the pull"
    row = entries[0][1][0]
    assert row[2] == datetime(2026, 11, 5, 3, tzinfo=UTC)  # actual start, not requested start
    assert row[3] == datetime(2026, 11, 9, 4, tzinfo=UTC)  # actual end, not requested end
    counts = json.loads(row[6])
    assert counts["returned_ticks"] == 2
    assert "tick_coverage_start" in counts


def test_backfill_without_fetch_is_marked_pending(store):
    st, conn = store
    q = SequentialBackfillQueue(st, history_fetch=None)
    q._pull(
        "EURUSD", "M1",
        datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 2, tzinfo=UTC),
        "probe",
    )
    entries = [e for e in conn.log if e[0].startswith("executemany:backfill_log")]
    assert entries[0][1][0][4] == "pending-no-shared-fetch"


# -- single-connection constraint --


def test_collector_never_opens_a_connection_for_data():
    import adapters.ctrader.collector as col

    src = open(col.__file__, encoding="utf-8").read()
    # no OpenApi client construction anywhere in the module. The ONLY
    # sanctioned "OpenApi" mention is the borrow documentation naming the
    # ENGINE-OWNED feed class (card 8254eefb AC2 docstring, Rin-approved) —
    # scrub it like the original 'OpenApi connection' phrase. (This test
    # failed on bf550c22 BEFORE f96d9981 because the 8254eefb docstring
    # added the OpenApiSpotFeed mention without updating this scrub.)
    scrubbed = src.replace("OpenApi connection", "")
    # r1 F-LOW-2 hardening: the old bare-token scrub would also mask a
    # future code-level use of the feed class. Sanctioned mentions are
    # docstring PROSE only — any line that imports or constructs
    # OpenApiSpotFeed must fail this guard.
    for line in scrubbed.splitlines():
        if "OpenApiSpotFeed" not in line:
            assert "OpenApi" not in line
        else:
            assert "import" not in line, f"OpenApiSpotFeed import leaked: {line!r}"
            assert "OpenApiSpotFeed(" not in line, \
                f"OpenApiSpotFeed construction leaked: {line!r}"
    assert "protoOA" not in src
    # the only permitted historical transport is the injected callable
    assert "history_fetch" in src


def test_attach_registers_only_listeners(alerter):
    st = CollectorStore(
        connect=lambda: FakeConn(results={"instruments": [(5,)]}),
        alerter=alerter,
    )
    c = MarketDataCollector(st)
    registered = {}

    class Feed:
        def add_tick_listener(self, cb):
            registered["tick"] = cb

        def add_bar_listener(self, cb):
            registered["bar"] = cb

    c.attach(Feed())
    assert set(registered) == {"tick", "bar"}


# -- heartbeat / alerts --


def test_stall_threshold_is_five_minutes():
    from adapters.ctrader.collector import STALL_ALERT_SECONDS

    assert STALL_ALERT_SECONDS == 300


def test_heartbeat_upserts_health(store):
    st, conn = store
    old = datetime.now(UTC) - timedelta(minutes=10)
    st.heartbeat(old, None, "stalled")
    writes = [
        e for e in conn.log
        if e[0].startswith("executemany:collection_health")
    ]
    assert writes
    assert writes[0][1][0][3] == "stalled"


def test_write_failure_alerts(store, alerter):
    st, conn = store

    class BoomConn(FakeConn):
        def cursor(self):
            raise RuntimeError("down")

    st._local.conn = BoomConn()
    st.write_ticks([(1, datetime.now(UTC), 1, 1, None, 0, "live")])
    assert st.write_errors >= 1
    text = alerter.path.read_text(encoding="utf-8")
    assert "write_failure" in text


def test_m1_aggregator_direct():
    agg = M1Aggregator()
    t0 = datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)
    assert agg.add_tick("X", 1.0, 1.1, t0) is None
    closed = agg.add_tick("X", 2.0, 2.1, t0 + timedelta(minutes=1, seconds=5))
    assert closed is not None
    assert closed["ts"] == t0
    # the 12:00 bar closes with only its own ticks; the 12:01:05 tick
    # belongs to the 12:01 bucket per standard M1 OHLC semantics
    assert closed["h"] == 1.05 and closed["l"] == 1.05
    assert agg.add_tick("X", 2.0, 2.1, t0 + timedelta(minutes=1, seconds=6)) is None
    nxt = agg._buckets[("X", t0 + timedelta(minutes=1))]
    assert nxt["h"] == 2.05 and nxt["l"] == 2.05